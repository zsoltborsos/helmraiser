import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from helmraiser.ledger.db import Ledger
from helmraiser.loop import scout_triage
from helmraiser.loop.scout_state import ScoutError
from helmraiser.task.loader import parse_task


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


def test_owner_history_orders_and_limits_decided_scout_drafts(ledger, tmp_path, monkeypatch):
    from helmraiser.ledger import db

    clock = 1.0
    monkeypatch.setattr(db, "time", type("Clock", (), {"time": staticmethod(lambda: clock)}))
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
