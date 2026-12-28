import asyncio
import json
import sqlite3
import stat
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from helmraiser.ledger.db import Ledger
from helmraiser.ledger.rundir import RunDir
from helmraiser.loop import scout_triage
from helmraiser.loop.budget import PAUSE_SECONDS
from helmraiser.loop.scout import drop_draft, report_draft
from helmraiser.loop.scout_state import ScoutError
from helmraiser.pi.directives import TRIAGE_DIRECTIVE
from helmraiser.pi.protocol import OnEvent, PiEvent, PiRequest, PiSessionResult, Usage
from helmraiser.task.loader import parse_task
from tests.mocks.scripted_pi_adapter import PiScript, ScriptedPiAdapter


@pytest.fixture
def ledger(tmp_path):
    with Ledger(tmp_path / "data" / "helmraiser.db") as db:
        yield db


def seed_scout(ledger: Ledger, project: Path, scout_id: str = "scout-id", **fields: Any) -> str:
    ledger.create_scout(
        {
            "id": scout_id,
            "project": str(project),
            "model": "p/scout",
            "report_path": "/report.md",
            **fields,
        }
    )
    return scout_id


def seed_draft(
    ledger: Ledger,
    project: Path,
    scout_id: str | None,
    slug: str = "draft-id",
    *,
    status: str = "draft",
    metadata: str = "",
    candidate: dict[str, Any] | None = None,
) -> str:
    path = project / "drafts" / f"{slug}.md"
    snapshot = (
        f"---\nid: {slug}\ntitle: Task {slug}\nproject: {project}\nstatus: {status}\n"
        f"{metadata}---\nSnapshot body\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(snapshot, encoding="utf-8")
    task_id = ledger.upsert_task(parse_task(snapshot, path, {}), snapshot)
    if scout_id is not None:
        ledger.create_scout_draft(task_id, scout_id, candidate or {})
    return task_id


def seed_session(ledger: Ledger, project: Path, scout_id: str, session_id: str) -> None:
    ledger.create_triage_session(
        {"id": session_id, "scout_id": scout_id, "project": str(project), "model": "p/review"}
    )


def verdict(task_id: str, **fields: Any) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "decision": "report",
        "reason": "Worth knowing.",
        "stale_files": ["src/changed.py"],
        "decided_at": 10.0,
        **fields,
    }


USAGE = {"cost_usd": 0.25, "tokens_in": 150, "tokens_out": 42}


def test_triage_directive_requires_current_user_impact():
    directive = " ".join(TRIAGE_DIRECTIVE.split())
    assert (
        "Before choosing `queue`, establish who hits the problem in ordinary use of the "
        "project as it is configured today and what they would notice." in directive
    )
    assert "the behaviour the test claims to protect" in directive
    assert "Correct product behaviour today does not rule out `queue`" in directive
    assert "who would be harmed if the unprotected behaviour broke" in directive
    for example in (
        "in a narrow timing window",
        "through inputs nothing produces",
        "in code nothing calls",
        "behind a feature that is switched off",
    ):
        assert example in directive
    assert (
        "Choose `report` if it may matter later and `drop` if it is not worth doing." in directive
    )


def test_triage_directive_applies_direction_and_missing_test_rules():
    directive = " ".join(TRIAGE_DIRECTIVE.split())
    assert "When `project_notes` has a Direction section, judge each draft against it" in directive
    assert (
        "Queue a draft that serves none of its goals only if it fixes something a user meets in "
        "normal use, a document that would mislead someone, or a test that proves nothing"
        in directive
    )
    assert (
        'Choose `report` or `drop` for work the Direction calls "not now" or "good enough"'
        in directive
    )
    assert (
        "Choose `report` for a missing test unless it protects safety, privacy or loss of data"
        in directive
    )
    assert "An eligible missing test must still meet the other `queue` rules" in directive
    assert (
        "labelled `False picture:` actually asks for a missing test, judge it as a "
        "missing test and say so in the reason" in directive
    )
    assert (
        "An edit that changes only tests does not touch any of those areas, "
        "whatever behaviour the test protects" in directive
    )
    assert (
        "\n\nThe Direction rules and the rules for tests that prove nothing or are missing\n"
        "override patterns in `recent_owner_decisions`" in TRIAGE_DIRECTIVE
    )


def test_finish_triage_commits_usage_and_decisions(ledger, tmp_path):
    scout_id = seed_scout(ledger, tmp_path)
    task_id = seed_draft(ledger, tmp_path, scout_id)
    seed_session(ledger, tmp_path, scout_id, "session")
    ledger.finish_triage_session(
        "session", outcome="succeeded", error=None, decisions=[verdict(task_id)], **USAGE
    )
    row = ledger.get_triage_session("session")
    assert row["outcome"] == "succeeded"
    assert row["ended_at"] >= row["started_at"]
    assert {key: row[key] for key in USAGE} == USAGE
    assert ledger.triage_decisions() == [
        {
            **verdict(task_id),
            "session_id": "session",
            "scout_id": scout_id,
            "project": str(tmp_path),
            "model": "p/review",
        }
    ]


@pytest.mark.parametrize("prior_decision", [False, True])
def test_bad_second_decision_rolls_back_session_and_first_upsert(ledger, tmp_path, prior_decision):
    scout_id = seed_scout(ledger, tmp_path)
    task_id = seed_draft(ledger, tmp_path, scout_id)
    if prior_decision:
        seed_session(ledger, tmp_path, scout_id, "prior")
        ledger.record_triage_decisions("prior", [verdict(task_id, decision="drop")])
    before = ledger.triage_decisions()
    seed_session(ledger, tmp_path, scout_id, "session")
    running = ledger.get_triage_session("session")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        ledger.finish_triage_session(
            "session",
            outcome="succeeded",
            error=None,
            decisions=[verdict(task_id), verdict("missing-task")],
            **USAGE,
        )
    assert ledger.get_triage_session("session") == running
    assert ledger.triage_decisions() == before
    ledger.finish_triage_session("session", outcome="failed", error="write failed", **USAGE)
    assert ledger.get_triage_session("session")["outcome"] == "failed"


def test_failed_session_refuses_decision_batch(ledger, tmp_path):
    scout_id = seed_scout(ledger, tmp_path)
    seed_session(ledger, tmp_path, scout_id, "session")
    running = ledger.get_triage_session("session")
    with pytest.raises(ValueError, match="require a succeeded session"):
        ledger.finish_triage_session(
            "session", outcome="failed", error="failed", decisions=[], **USAGE
        )
    assert ledger.get_triage_session("session") == running


def payload(prompt: str) -> dict:
    return json.loads(prompt.split("\n", 1)[1])


def test_prompt_uses_live_pending_drafts_and_exact_staleness(ledger, tmp_path, monkeypatch):
    repo = tmp_path / "project"
    scout = seed_scout(ledger, repo)
    other = seed_scout(ledger, repo, "other-scout")
    ids = [seed_draft(ledger, repo, scout, slug) for slug in ("changed", "clean", "unknown")]
    seed_draft(ledger, repo, None, "manual", metadata="source: scout\n")
    seed_draft(ledger, repo, other, "other-scout-draft")
    seed_draft(ledger, repo, scout, "decided", status="reported")
    seed_draft(ledger, tmp_path / "other-project", scout, "elsewhere")
    live = "Revised premise with UTF-8: café\n"
    for task_id in ids:
        Path(ledger.get_task(task_id)["source_path"]).write_text(live, encoding="utf-8")
    notes_path = repo / ".helmraiser" / "notes.md"
    notes_path.parent.mkdir()
    notes_path.write_text("Owner constraint\n")
    expected = dict(zip(ids, [["src/changed.py"], [], None], strict=True))
    calls = []

    def staleness(db, task_id):
        assert db is ledger
        calls.append(task_id)
        return expected[task_id]

    monkeypatch.setattr(scout_triage, "draft_staleness", staleness)
    pending = scout_triage._pending_drafts(ledger, str(repo), scout)
    prompt, captured = scout_triage._build_prompt(ledger, str(repo), repo, pending)
    assert calls == ids
    assert captured == expected
    assert payload(prompt)["drafts"] == [
        {"id": task_id, "text": live, "stale_files": expected[task_id]} for task_id in ids
    ]
    assert payload(prompt)["project_notes"] == "Owner constraint\n"
    assert [item["decision"] for item in payload(prompt)["recent_owner_decisions"]] == ["report"]


@pytest.mark.parametrize(
    "source", ["missing", "directory", "symlink", "symlink-parent", "outside", "invalid-utf8"]
)
def test_prompt_refuses_unreadable_or_unsafe_draft_source(ledger, tmp_path, source):
    repo = tmp_path / "repo"
    scout = seed_scout(ledger, repo)
    task_id = seed_draft(ledger, repo, scout)
    draft = ledger.get_task(task_id)
    path = Path(draft["source_path"])
    path.unlink()
    if source == "directory":
        path.mkdir()
    elif source == "invalid-utf8":
        path.write_bytes(b"\xff")
    elif source == "symlink-parent":
        path.parent.rmdir()
        actual = repo / "actual"
        actual.mkdir()
        (actual / path.name).write_text("draft")
        path.parent.symlink_to(actual, target_is_directory=True)
    elif source in ("symlink", "outside"):
        outside = tmp_path / "outside.md"
        outside.write_text("must not be read")
        if source == "symlink":
            path.symlink_to(outside)
        else:
            draft["source_path"] = str(repo / ".." / outside.name)
    with pytest.raises((ScoutError, UnicodeError)):
        scout_triage._build_prompt(ledger, str(repo), repo, [draft])


def test_prompt_history_excludes_ids_already_selected_for_judging(ledger, tmp_path, monkeypatch):
    scout = seed_scout(ledger, tmp_path)
    task_id = seed_draft(ledger, tmp_path, scout)
    remaining = seed_draft(ledger, tmp_path, scout, "remaining")
    pending = scout_triage._pending_drafts(ledger, str(tmp_path), scout)

    def decide_after_reading_input(db, draft_id):
        if draft_id == task_id:
            report_draft(db, draft_id, "Owner report during prompt assembly")
        return None

    monkeypatch.setattr(scout_triage, "draft_staleness", decide_after_reading_input)
    prompt, captured = scout_triage._build_prompt(ledger, str(tmp_path), tmp_path, pending)
    parsed = payload(prompt)
    assert ledger.get_task(task_id)["status"] == "reported"
    assert [draft["id"] for draft in parsed["drafts"]] == [remaining]
    assert captured == {remaining: None}
    assert parsed["recent_owner_decisions"] == []
    assert "Owner report during prompt assembly" not in prompt


@pytest.mark.parametrize(
    ("status", "metadata", "expected"),
    [
        ("draft", "reported_at: 70\nreport_reason: Prior report\n", None),
        (
            "reported",
            'reported_at: "1970-01-01T00:01:10Z"\nreport_reason: Worth tracking\n',
            {
                "decision": "report",
                "drop_class": None,
                "reason": "Worth tracking",
                "decided_at": 70.0,
            },
        ),
        (
            "dropped",
            'reported_at: "1970-01-01T00:01:10Z"\nreport_reason: Worth tracking\n'
            'dropped_at: "1970-02-01T00:00:00Z"\ndrop_reason: Timed out\n'
            "drop_class: unwanted\nclosed_by: helmraiser\n",
            {
                "decision": "report",
                "drop_class": None,
                "reason": "Worth tracking",
                "decided_at": 70.0,
            },
        ),
        (
            "dropped",
            "reported_at: 1970-01-02\nreport_reason: Worth tracking\nclosed_by: helmraiser\n",
            {
                "decision": "report",
                "drop_class": None,
                "reason": "Worth tracking",
                "decided_at": 86_400.0,
            },
        ),
        (
            "dropped",
            "dropped_at: invalid\ndrop_reason: Premise fixed\ndrop_class: wrong\n",
            {
                "decision": "drop",
                "drop_class": "wrong",
                "reason": "Premise fixed",
                "decided_at": 100.0,
            },
        ),
        ("queued", "queued_by: helmraiser\n", None),
        ("landed", "queued_by: helmraiser\n", None),
        (
            "dropped",
            "dropped_at: 60\ndrop_reason: 123\n",
            {"decision": "drop", "drop_class": None, "reason": None, "decided_at": 60.0},
        ),
        (
            "dropped",
            "queued_by: helmraiser\ndropped_at: 60\ndrop_reason: 123\n",
            {"decision": "drop", "drop_class": None, "reason": None, "decided_at": 60.0},
        ),
        (
            "landed",
            "",
            {"decision": "queue", "drop_class": None, "reason": None, "decided_at": 50.0},
        ),
    ],
)
def test_owner_decision(status, metadata, expected):
    task = {
        "status": status,
        "snapshot": f"---\nid: draft-id\n{metadata}---\nSnapshot body\n",
        "updated_at": 100.0,
        "queued_at": 50.0,
    }
    assert scout_triage.owner_decision(task) == expected


def test_owner_history_orders_and_limits_decided_scout_drafts(ledger, tmp_path, monkeypatch):
    from helmraiser.ledger import db

    clock = 1.0
    monkeypatch.setattr(db, "time", SimpleNamespace(time=lambda: clock))
    repo = tmp_path / "repo"
    scout = seed_scout(ledger, repo)
    older = []
    for number in range(21):
        clock = 1.0 + number
        older.append(seed_draft(ledger, repo, scout, f"old-{number:02}", status="queued"))

    clock = 60.0
    dropped = seed_draft(
        ledger,
        repo,
        scout,
        "dropped",
        status="dropped",
        metadata="dropped_at: invalid\ndrop_reason: Premise fixed\ndrop_class: wrong\n",
    )
    missing_at = seed_draft(ledger, repo, scout, "missing-at", status="reported")
    clock = 50.0
    queued = seed_draft(ledger, repo, scout, "queued", status="queued")
    clock = 100.0
    ledger.set_task_status(queued, "landed")
    reported = seed_draft(
        ledger,
        repo,
        scout,
        "reported",
        status="reported",
        metadata='reported_at: "1970-01-01T00:01:10Z"\nreport_reason: Worth tracking\n',
    )
    Path(ledger.get_task(reported)["source_path"]).write_text("Edited since owner decision")
    seed_draft(ledger, repo, scout, "pending")
    seed_draft(
        ledger, repo, scout, "automatic", status="queued", metadata="queued_by: helmraiser\n"
    )
    seed_draft(ledger, repo, None, "manual-report", status="reported")
    other = tmp_path / "other"
    other_scout = seed_scout(ledger, other, "other-scout")
    seed_draft(ledger, other, other_scout, "other-report", status="reported")
    seed_session(ledger, repo, scout, "prior")
    ledger.record_triage_decisions("prior", [verdict(reported, decision="queue")])

    history = scout_triage._owner_history(ledger, str(repo))
    assert [item["id"] for item in history] == [
        reported,
        *sorted([dropped, missing_at]),
        queued,
        *older[-16:][::-1],
    ]
    assert history[0] == {
        "id": reported,
        "title": "Task reported",
        "decision": "report",
        "reason": "Worth tracking",
        "prior_triage": {"decision": "queue", "reason": "Worth knowing."},
    }
    by_id = {item["id"]: item for item in history}
    assert by_id[dropped] == {
        "id": dropped,
        "title": "Task dropped",
        "decision": "drop",
        "reason": "Premise fixed",
        "drop_class": "wrong",
    }
    assert by_id[missing_at] == {"id": missing_at, "title": "Task missing-at", "decision": "report"}
    assert by_id[queued] == {"id": queued, "title": "Task queued", "decision": "queue"}


def test_parse_complete_verdict_preserves_prompt_staleness():
    stale = {"project/a": ["changed.py"], "project/b": [], "project/c": None}
    rows = scout_triage._parse_decisions(
        '[{"id":"project/c","decision":"drop","reason":"  Already fixed  "},'
        '{"id":"project/a","decision":"report","reason":"Not now"},'
        '{"id":"project/b","decision":"queue","reason":"Worth a run"}]',
        stale,
    )
    assert len({row["decided_at"] for row in rows}) == 1
    assert [(r["task_id"], r["decision"], r["reason"]) for r in rows] == [
        ("project/c", "drop", "Already fixed"),
        ("project/a", "report", "Not now"),
        ("project/b", "queue", "Worth a run"),
    ]
    assert all(row["stale_files"] is stale[row["task_id"]] for row in rows)


_GOOD = '{"id":"a","decision":"queue","reason":"Worth a run"}'


@pytest.mark.parametrize(
    "reply",
    [
        "not JSON",
        "```json\n[]\n```",
        "null",
        "{}",
        "[]",
        f"[{_GOOD}] trailing",
        f"[{_GOOD}]",
        f"[{_GOOD},{_GOOD}]",
        f"[{_GOOD},null]",
        f'[{_GOOD},{{"id":"c","decision":"queue","reason":"No"}}]',
        f'[{_GOOD},{{"id":2,"decision":"queue","reason":"No"}}]',
        f'[{_GOOD},{{"id":"b","decision":"queue","reason":"No","extra":1}}]',
        f'[{_GOOD},{{"id":"b","decision":"queue"}}]',
        f'[{_GOOD},{{"id":"b","decision":"queue","decision":"drop","reason":"No"}}]',
        f'[{_GOOD},{{"id":"b","decision":"skip","reason":"No"}}]',
        f'[{_GOOD},{{"id":"b","decision":"drop","reason":null}}]',
        f'[{_GOOD},{{"id":"b","decision":"drop","reason":"  "}}]',
    ],
)
def test_rejects_entire_malformed_verdict(reply):
    with pytest.raises(ScoutError, match="triage verdict"):
        scout_triage._parse_decisions(reply, {"a": None, "b": []})


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, timeout=10
    ).stdout.strip()


@pytest.fixture
def review_config():
    return {"profiles": {"review": "review-provider/judge:high"}, "budget": {"max_minutes": 8}}


@pytest.fixture
def pending_scout(tmp_project, ledger):
    scout = seed_scout(ledger, tmp_project, head_commit=git(tmp_project, "rev-parse", "HEAD"))
    task_id = seed_draft(ledger, tmp_project, scout, candidate={"files": ["README.md"]})
    ledger.finish_scout(
        scout,
        outcome="succeeded",
        cost_usd=0.12,
        tokens_in=20,
        tokens_out=10,
        drafts_written=[task_id],
    )
    return scout, task_id


class SessionWritingAdapter(ScriptedPiAdapter):
    def __init__(self, ledger: Ledger, script: PiScript, interrupt: BaseException | None = None):
        super().__init__({"triage": script})
        self.ledger = ledger
        self.interrupt = interrupt
        self.request: PiRequest | None = None

    async def run(self, req: PiRequest, on_event: OnEvent, run_id: str) -> PiSessionResult:
        self.request = req
        row = self.ledger.get_triage_session(run_id)
        assert row is not None and row["outcome"] == "running"
        assert row["model"] == req.model.render()
        assert req.system_prompt_path is not None
        assert req.system_prompt_path.parent == req.run_dir
        assert req.system_prompt_path.read_text() == TRIAGE_DIRECTIVE
        assert stat.S_IMODE(req.run_dir.stat().st_mode) == 0o700
        req.session_dir.mkdir()
        (req.session_dir / "session.jsonl").write_text("session data")
        if self.interrupt is not None:
            raise self.interrupt
        return await super().run(req, on_event, run_id)


def judge_reply(task_id: str, *, decision: str = "queue") -> str:
    return json.dumps([{"id": task_id, "decision": decision, "reason": "Private verdict."}])


def turn_usage(tokens_in: int, tokens_out: int, cost: float) -> PiEvent:
    return PiEvent(
        "message_end",
        {
            "message": {
                "role": "assistant",
                "usage": {
                    "input": tokens_in,
                    "output": tokens_out,
                    "cacheRead": 3,
                    "cacheWrite": 1,
                    "cost": {"total": cost},
                },
            }
        },
    )


def assert_archived(ledger: Ledger, scout: str, session_id: str) -> None:
    archive = RunDir(scout, ledger.db_path.parent).path / "triage" / session_id
    assert stat.S_IMODE(archive.stat().st_mode) == 0o700
    assert list(archive.iterdir()) == [archive / "sessions"]
    assert (archive / "sessions" / "session.jsonl").read_text() == "session data"


def session_count(ledger: Ledger) -> int:
    return ledger._get_conn().execute("SELECT COUNT(*) FROM triage_sessions").fetchone()[0]


def test_runs_one_review_and_records_usage_separately(
    ledger, tmp_project, pending_scout, review_config
):
    scout, task_id = pending_scout
    scout_before = ledger.get_scout(scout)
    task_before = ledger.get_task(task_id)
    linkage_before = ledger.get_scout_draft(task_id)
    adapter = SessionWritingAdapter(
        ledger,
        PiScript(
            final_text=judge_reply(task_id), usage=Usage(**USAGE), events=[turn_usage(2, 3, 0.125)]
        ),
    )
    data_dir = ledger.db_path.parent
    report = RunDir(scout, data_dir).path / "scout.md"
    report.parent.mkdir(parents=True)
    report.write_text("Original scout report")

    result = scout_triage.triage_scout(ledger, review_config, data_dir, scout, adapter=adapter)
    assert result.outcome == "succeeded"
    assert result.cost_usd == USAGE["cost_usd"]
    assert result.counts == {"queue": 1, "report": 0, "drop": 0}
    assert result.session_id is not None
    assert session_count(ledger) == 1
    assert adapter.run_ids == [result.session_id]
    (request,) = adapter.calls
    assert request.stage == "triage"
    assert request.session_id == f"{result.session_id}-triage"
    assert request.cwd == tmp_project
    assert request.model.render() == "review-provider/judge:high"
    assert request.tools == ("read", "grep", "find", "ls")
    assert request.context_files is False
    assert request.extra_args == ("--no-skills",)
    assert request.timeout_s == 480
    assert not request.run_dir.exists()
    assert_archived(ledger, scout, result.session_id)
    row = ledger.get_triage_session(result.session_id)
    assert row["outcome"] == "succeeded"
    assert row["ended_at"] >= row["started_at"]
    assert {key: row[key] for key in USAGE} == USAGE
    (decision,) = ledger.triage_decisions()
    assert decision["task_id"] == task_id
    assert decision["reason"] == "Private verdict."
    assert decision["stale_files"] == []
    assert ledger.get_scout(scout) == scout_before
    assert ledger.get_task(task_id) == task_before
    assert ledger.get_scout_draft(task_id) == linkage_before
    assert report.read_text() == "Original scout report"


@pytest.mark.parametrize("keep_pending", [True, False])
def test_rechecks_pending_drafts_after_provider_lookup(
    ledger,
    tmp_project,
    pending_scout,
    review_config,
    monkeypatch,
    keep_pending,
):
    scout, decided = pending_scout
    pending = seed_draft(ledger, tmp_project, scout, "another") if keep_pending else decided
    seed_session(ledger, tmp_project, scout, "prior")
    ledger.record_triage_decisions("prior", [verdict(decided, decision="drop")])
    (previous,) = ledger.triage_decisions()
    adapter = ScriptedPiAdapter({"triage": PiScript(final_text=judge_reply(pending))})
    reason = "Owner reported the draft during the usage lookup."

    def usage_lookup(*args):
        with Ledger(ledger.db_path) as owner:
            report_draft(owner, decided, reason)
        return {}

    monkeypatch.setattr(scout_triage.spend, "live_for", usage_lookup)
    if not keep_pending:
        with pytest.raises(ScoutError, match="no pending drafts"):
            scout_triage.triage_scout(
                ledger, review_config, ledger.db_path.parent, scout, adapter=adapter
            )
        assert adapter.calls == []
        assert session_count(ledger) == 1  # Only the prior session.
        assert ledger.triage_decisions() == [previous]
        return

    result = scout_triage.triage_scout(
        ledger, review_config, ledger.db_path.parent, scout, adapter=adapter
    )
    assert result.outcome == "succeeded"
    (request,) = adapter.calls
    parsed = payload(request.prompt)
    assert [row["id"] for row in parsed["drafts"]] == [pending]
    assert reason not in parsed["drafts"][0]["text"]
    assert [(row["id"], row["reason"]) for row in parsed["recent_owner_decisions"]] == [
        (decided, reason)
    ]
    decisions = {row["task_id"]: row for row in ledger.triage_decisions()}
    assert decisions[decided] == previous
    assert decisions[pending]["session_id"] == result.session_id


@pytest.mark.parametrize("action", ["report", "drop"])
def test_owner_decides_later_draft_during_first_staleness_check(
    ledger, tmp_project, pending_scout, review_config, monkeypatch, action
):
    scout, first = pending_scout
    second = seed_draft(ledger, tmp_project, scout, "second")
    seed_session(ledger, tmp_project, scout, "prior")
    ledger.record_triage_decisions("prior", [verdict(second)])
    (previous,) = ledger.triage_decisions()
    reason = "Owner decision while checking the first draft."

    def check_staleness(db, task_id):
        if task_id == first:
            with Ledger(db.db_path) as owner:
                if action == "report":
                    report_draft(owner, second, reason)
                else:
                    drop_draft(owner, owner.get_task(second), reason)
        return ["changed.py"]

    monkeypatch.setattr(scout_triage, "draft_staleness", check_staleness)
    adapter = ScriptedPiAdapter({"triage": PiScript(final_text=judge_reply(first))})
    result = scout_triage.triage_scout(
        ledger, review_config, ledger.db_path.parent, scout, adapter=adapter
    )
    (request,) = adapter.calls
    assert [row["id"] for row in payload(request.prompt)["drafts"]] == [first]
    assert reason in Path(ledger.get_task(second)["source_path"]).read_text()
    assert reason not in request.prompt
    assert result.outcome == "succeeded"
    decisions = {row["task_id"]: row for row in ledger.triage_decisions()}
    assert decisions[second] == previous
    assert decisions[first]["stale_files"] == ["changed.py"]
    assert decisions[first]["session_id"] == result.session_id


def test_last_draft_decided_during_prompt_assembly_does_not_call_pi(
    ledger, pending_scout, review_config, monkeypatch
):
    scout, _ = pending_scout

    def check_staleness(db, task_id):
        report_draft(db, task_id, "No drafts left.")
        return []

    monkeypatch.setattr(scout_triage, "draft_staleness", check_staleness)
    adapter = ScriptedPiAdapter()
    result = scout_triage.triage_scout(
        ledger, review_config, ledger.db_path.parent, scout, adapter=adapter
    )
    assert adapter.calls == []
    assert result.outcome == "failed"
    assert ledger.get_triage_session(result.session_id)["error"] == "scout has no pending drafts"
    assert ledger.triage_decisions() == []


def test_interrupt_after_assistant_turns_records_reported_usage(
    ledger, pending_scout, review_config
):
    scout, task_id = pending_scout

    def interrupt(_cwd):
        raise KeyboardInterrupt

    first = turn_usage(7, 3, 0.125)
    second = turn_usage(8, 5, 0.25)
    tool = PiEvent("message_end", {"message": {**first.raw["message"], "role": "toolResult"}})
    adapter = SessionWritingAdapter(
        ledger,
        PiScript(
            final_text=judge_reply(task_id),
            action=interrupt,
            events=[first, PiEvent("turn_end", first.raw), tool, second],
        ),
    )
    result = scout_triage.triage_scout(
        ledger, review_config, ledger.db_path.parent, scout, adapter=adapter
    )
    assert result.outcome == "failed"
    assert result.cost_usd == 0.375
    assert result.session_id is not None
    row = ledger.get_triage_session(result.session_id)
    assert (row["outcome"], row["error"]) == ("failed", "interrupted")
    assert (row["cost_usd"], row["tokens_in"], row["tokens_out"]) == (0.375, 23, 8)
    assert ledger.triage_decisions() == []
    assert_archived(ledger, scout, result.session_id)


def test_linked_checkout_uses_primary_review_profile_but_recorded_project(
    ledger,
    tmp_project,
    tmp_path,
    review_config,
):
    linked = tmp_path / "linked checkout"
    git(tmp_project, "worktree", "add", "--detach", str(linked), "HEAD")
    for repo, model in ((tmp_project, "primary/reviewer:low"), (linked, "linked/reviewer:high")):
        project_file = repo / ".helmraiser" / "project.toml"
        project_file.parent.mkdir()
        project_file.write_text(f'[models]\nreview = "{model}"\n')
    scout = seed_scout(ledger, linked, head_commit=git(linked, "rev-parse", "HEAD"))
    task_id = seed_draft(ledger, linked, scout, candidate={"files": ["README.md"]})
    seed_draft(ledger, tmp_project, scout, "wrong-project")
    (linked / "README.md").write_text("Changed in the linked checkout")
    git(linked, "commit", "-am", "Change README")
    adapter = SessionWritingAdapter(ledger, PiScript(final_text=judge_reply(task_id)))
    result = scout_triage.triage_scout(
        ledger, review_config, ledger.db_path.parent, scout, adapter=adapter
    )
    assert result.outcome == "succeeded"
    (request,) = adapter.calls
    assert request.cwd == tmp_project
    assert request.model.render() == "primary/reviewer:low"
    (draft,) = payload(request.prompt)["drafts"]
    assert draft["id"] == task_id
    assert draft["stale_files"] == ["README.md"]
    (decision,) = ledger.triage_decisions(project=str(linked))
    assert decision["task_id"] == task_id
    assert decision["stale_files"] == draft["stale_files"]
    assert ledger.triage_decisions(project=str(tmp_project)) == []


def test_held_review_provider_skips_without_using_quota(
    ledger, pending_scout, review_config, monkeypatch
):
    scout, _ = pending_scout
    adapter = ScriptedPiAdapter()
    ledger.hold_provider("review-provider", time.time() + 3600, "private detail")

    def no_usage(*args):
        pytest.fail("usage should not be checked while the provider is held")

    monkeypatch.setattr(scout_triage.spend, "live_for", no_usage)
    result = scout_triage.triage_scout(
        ledger, review_config, ledger.db_path.parent, scout, adapter=adapter
    )
    assert result == scout_triage.TriageResult(
        None, "skipped", skip_reason="review provider review-provider is held"
    )
    assert adapter.calls == []
    assert session_count(ledger) == 0


@pytest.mark.parametrize("expired", [False, True])
def test_rechecks_review_provider_hold_after_usage_lookup(
    ledger, pending_scout, review_config, monkeypatch, expired
):
    scout, task_id = pending_scout
    adapter = ScriptedPiAdapter({"triage": PiScript(final_text=judge_reply(task_id))})
    clock = time.time()
    monkeypatch.setattr(scout_triage, "time", SimpleNamespace(time=lambda: clock))

    def usage_lookup(db, config, now):
        nonlocal clock
        with Ledger(db.db_path) as worker:
            worker.hold_provider("review-provider", now + 10, "quota error")
        clock = now + (11 if expired else 1)
        return {}

    monkeypatch.setattr(scout_triage.spend, "live_for", usage_lookup)
    result = scout_triage.triage_scout(
        ledger, review_config, ledger.db_path.parent, scout, adapter=adapter
    )
    if expired:
        assert result.outcome == "succeeded"
        assert len(adapter.calls) == session_count(ledger) == 1
    else:
        assert result == scout_triage.TriageResult(
            None, "skipped", skip_reason="review provider review-provider is held"
        )
        assert adapter.calls == []
        assert session_count(ledger) == 0


@pytest.mark.parametrize(
    "fraction, expected", [(0.7, "skipped"), (0.701, "skipped"), (0.699, "succeeded")]
)
def test_review_subscription_stop_at_checks_later_window(
    ledger,
    pending_scout,
    review_config,
    monkeypatch,
    fraction,
    expected,
):
    scout, task_id = pending_scout
    adapter = ScriptedPiAdapter({"triage": PiScript(final_text=judge_reply(task_id))})
    review_config["subscriptions"] = {
        "review-provider": {"live": "test", "stop_at": 0.7, "projection_usd": 100}
    }
    ledger.set_caps_switch("off")
    monkeypatch.setattr(
        scout_triage.spend,
        "live_for",
        lambda *_: {
            "review-provider": {"5h": {"fraction": 0.1}, "week": {"fraction": fraction}},
        },
    )
    result = scout_triage.triage_scout(
        ledger, review_config, ledger.db_path.parent, scout, adapter=adapter
    )
    assert result.outcome == expected
    if expected == "skipped":
        assert "week" in result.skip_reason
        assert result.session_id is None
        assert adapter.calls == []
        assert session_count(ledger) == 0
    else:
        assert len(adapter.calls) == session_count(ledger) == 1


@pytest.mark.parametrize(
    "refusal, message",
    [
        ("unknown", "unknown scout ID"),
        ("empty", "no pending drafts"),
        ("missing-model", "models not configured: review"),
        ("unusable-checkout", "primary checkout"),
        ("upgrade-pending", "ledger upgrade to version 14 pending"),
    ],
)
def test_refuses_without_allocating_session(
    ledger, pending_scout, review_config, monkeypatch, refusal, message
):
    scout, task_id = pending_scout
    adapter = ScriptedPiAdapter()
    if refusal == "unknown":
        scout = scout[:4]  # No prefix matching.
    elif refusal == "empty":
        ledger.set_task_status(task_id, "dropped")
    elif refusal == "missing-model":
        review_config["profiles"] = {"judge": "p/judge", "scout": "p/scout"}
    elif refusal == "unusable-checkout":
        scout = seed_scout(ledger, ledger.db_path.parent, "no-git")
        seed_draft(ledger, ledger.db_path.parent, scout, "draft-no-git")
    else:
        monkeypatch.setattr(ledger, "schema_version", 13)
        monkeypatch.setattr(
            ledger, "upgrade_pending", "ledger upgrade to version 14 pending: 1 run still running"
        )
    with pytest.raises(ScoutError, match=message):
        scout_triage.triage_scout(
            ledger, review_config, ledger.db_path.parent, scout, adapter=adapter
        )
    assert adapter.calls == []
    assert session_count(ledger) == 0


@pytest.mark.parametrize(
    "failure, error, used",
    [
        ("quota", "provider is over quota", True),
        ("malformed", "not valid JSON", True),
        ("adapter", "adapter error", False),
        ("archive", "copy error", True),
        ("interrupt", "interrupted", False),
        ("cancel", "interrupted", False),
    ],
)
def test_failed_sessions_keep_available_usage_without_replacing_prior_decisions(
    ledger,
    tmp_project,
    pending_scout,
    review_config,
    monkeypatch,
    failure,
    error,
    used,
):
    scout, task_id = pending_scout
    seed_session(ledger, tmp_project, scout, "prior")
    ledger.record_triage_decisions("prior", [verdict(task_id, decision="drop")])
    prior = ledger.triage_decisions()
    scout_before = ledger.get_scout(scout)
    task_before = ledger.get_task(task_id)
    script = PiScript(final_text=judge_reply(task_id), usage=Usage(**USAGE))
    interrupt = None
    if failure == "quota":
        script.ok, script.error_kind, script.error_message = False, "quota", error
    elif failure == "malformed":
        script.final_text = "private invalid JSON"
    elif failure == "adapter":
        script.side_effect = RuntimeError(error)
    elif failure == "archive":

        def no_copy(*args):
            raise OSError(error)

        monkeypatch.setattr(scout_triage.shutil, "copytree", no_copy)
    elif failure == "interrupt":
        interrupt = KeyboardInterrupt()
    elif failure == "cancel":
        interrupt = asyncio.CancelledError()
    adapter = SessionWritingAdapter(ledger, script, interrupt)
    now = time.time()
    result = scout_triage.triage_scout(
        ledger, review_config, ledger.db_path.parent, scout, adapter=adapter
    )
    assert result.outcome == "failed"
    assert result.counts == {"queue": 0, "report": 0, "drop": 0}
    assert result.cost_usd == (USAGE["cost_usd"] if used else 0)
    assert result.session_id is not None
    row = ledger.get_triage_session(result.session_id)
    assert row["outcome"] == "failed"
    assert error in row["error"]
    assert {key: row[key] for key in USAGE} == (USAGE if used else dict.fromkeys(USAGE, 0))
    assert ledger.triage_decisions() == prior
    assert ledger.get_scout(scout) == scout_before
    assert ledger.get_task(task_id) == task_before
    assert adapter.request is not None and not adapter.request.run_dir.exists()
    if failure != "archive":
        assert_archived(ledger, scout, result.session_id)
    holds = ledger.provider_holds(now)
    if failure == "quota":
        assert holds.keys() == {"review-provider"}
        assert holds["review-provider"]["detail"] == error
        assert (
            now + PAUSE_SECONDS <= holds["review-provider"]["until"] <= time.time() + PAUSE_SECONDS
        )
    else:
        assert holds == {}


def test_draft_input_error_is_recorded_after_session_creation(ledger, pending_scout, review_config):
    scout, task_id = pending_scout
    Path(ledger.get_task(task_id)["source_path"]).unlink()
    adapter = ScriptedPiAdapter()
    result = scout_triage.triage_scout(
        ledger, review_config, ledger.db_path.parent, scout, adapter=adapter
    )
    assert result.outcome == "failed"
    assert result.session_id is not None
    assert "draft source" in ledger.get_triage_session(result.session_id)["error"]
    assert adapter.calls == []
    assert ledger.triage_decisions() == []


def test_creation_error_without_row_propagates(ledger, pending_scout, review_config, monkeypatch):
    scout, _ = pending_scout
    adapter = ScriptedPiAdapter()

    def no_insert(row):
        raise OSError("cannot create session")

    monkeypatch.setattr(ledger, "create_triage_session", no_insert)
    with pytest.raises(OSError, match="cannot create session"):
        scout_triage.triage_scout(
            ledger, review_config, ledger.db_path.parent, scout, adapter=adapter
        )
    assert session_count(ledger) == 0
    assert adapter.calls == []


@pytest.mark.parametrize("committed", [False, True])
def test_interrupt_during_settlement_respects_commit(
    ledger, pending_scout, review_config, monkeypatch, committed
):
    scout, task_id = pending_scout
    adapter = ScriptedPiAdapter(
        {"triage": PiScript(final_text=judge_reply(task_id), usage=Usage(**USAGE))}
    )
    finish = ledger.finish_triage_session
    upsert = ledger._upsert_triage_decisions

    def interrupt_finish(session_id, **kwargs):
        finish(session_id, **kwargs)
        if kwargs["outcome"] == "succeeded":
            raise KeyboardInterrupt

    def interrupt_upsert(conn, rows):
        upsert(conn, rows)
        raise KeyboardInterrupt

    if committed:
        monkeypatch.setattr(ledger, "finish_triage_session", interrupt_finish)
    else:
        monkeypatch.setattr(ledger, "_upsert_triage_decisions", interrupt_upsert)
    result = scout_triage.triage_scout(
        ledger, review_config, ledger.db_path.parent, scout, adapter=adapter
    )
    row = ledger.get_triage_session(result.session_id)
    assert result.outcome == row["outcome"] == ("succeeded" if committed else "failed")
    assert result.counts["queue"] == int(committed)
    assert {key: row[key] for key in USAGE} == USAGE
    assert row["error"] == (None if committed else "interrupted")
    assert len(ledger.triage_decisions()) == int(committed)
