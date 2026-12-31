import json
import os
import subprocess
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from helmraiser.ledger.db import Ledger
from helmraiser.ledger.rundir import RunDir
from helmraiser.loop import progress, structure_note
from helmraiser.loop.progress import ProgressProjectError, _goal, build_progress, render_progress
from helmraiser.loop.verify import VerifyResult
from helmraiser.task.loader import parse_task
from helmraiser.utils.markdown import serialize_frontmatter
from tests.loop.test_scout_triage import verdict

NOW = 1_750_000_000.0
CUTOFF = NOW - 86400
OLD = CUTOFF - 1
PR_URL = "https://example.test/project/pull/1"


def _seed_task(
    ledger: Ledger,
    project: Path,
    slug: str,
    *,
    title: str | None = None,
    source: str = "manual",
    body: str = "## Goal\n\nMake progress.",
    created_at: float = OLD,
    queued_at: float | None = None,
    status: str = "draft",
    **frontmatter: Any,
) -> str:
    task_id = f"-{project.name}/{slug}"
    snapshot = serialize_frontmatter({"source": source, **frontmatter}, body)
    with ledger._write() as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, id, project, title, priority, status, policy, "
            "isolation, source_path, snapshot, created_at, updated_at, queued_at) "
            "VALUES (?, ?, ?, ?, 1, ?, 'review', 'none', ?, ?, ?, ?, ?)",
            (
                task_id,
                slug,
                str(project),
                title or slug,
                status,
                str(project / slug),
                snapshot,
                created_at,
                NOW,
                queued_at,
            ),
        )
    return task_id


def _seed_scout_result_path(
    ledger: Ledger, project: Path, scout_id: str, *, started_at: float, ended_at: float | None
) -> Path:
    ledger.create_scout(
        {
            "id": scout_id,
            "project": str(project),
            "model": "test/scout",
            "started_at": started_at,
            "ended_at": ended_at,
            "outcome": "succeeded" if ended_at is not None else "running",
            "report_path": "unused",
        }
    )
    rundir = RunDir(scout_id, ledger.db_path.parent).path
    rundir.mkdir(mode=0o700, parents=True)
    return rundir / "auto-queue.json"


def _record_scout_decisions(
    ledger: Ledger, project: Path, scout_id: str, decisions: dict[str, str], *, at: float
) -> None:
    session_id = f"{scout_id}-triage-{at}"
    ledger.create_triage_session(
        {
            "id": session_id,
            "scout_id": scout_id,
            "project": str(project),
            "model": "test/triage",
            "outcome": "succeeded",
            "started_at": at,
        }
    )
    ledger.record_triage_decisions(
        session_id,
        [
            verdict(task_id, decision=decision, decided_at=at)
            for task_id, decision in decisions.items()
        ],
    )


def _seed_run(ledger: Ledger, project: Path, slug: str, task_id: str, **fields: Any) -> str:
    return ledger.create_run(
        {
            "run_id": slug,
            "task_id": task_id,
            "project": str(project),
            "status": "landed",
            "started_at": OLD,
            "ended_at": OLD,
            "policy": "review",
            "isolation": "none",
            "model_implement": "test/implement",
            "model_review": "test/review",
            "pi_version": "test",
            **fields,
        }
    )


def _append_event_at(ledger: Ledger, run_id: str, ts: float, kind: str, **payload: Any) -> None:
    event = ledger.append_event(run_id, "helmraiser", kind, payload)
    with ledger._write() as conn:
        conn.execute("UPDATE run_events SET ts = ? WHERE id = ?", (ts, event))


def test_progress_window_and_runs(ledger: Ledger, tmp_project: Path, tmp_path: Path) -> None:
    body = f"## Goal\n\nA reason wrapped across\nlines. {'x' * 400}\n\nNot this paragraph."
    scout = _seed_task(
        ledger,
        tmp_project,
        "scouted",
        source="scout-findings",
        body=body,
        verify={"red_on_base": True, "red_output": "MUTANT SURVIVED: not a list"},
        evidence=[{"red_on_base": True, "red_output": "MUTANT SURVIVED: not verify"}],
    )
    manual = _seed_task(
        ledger,
        tmp_project,
        "by-hand",
        body="## Verify\n\nNo goal here.",
        verify=[
            {"name": "first gate", "red_on_base": True, "red_output": "MUTANT SURVIVED: zoo <b>"},
            {"red_on_base": True, "red_output": "MUTANT SURVIVED: alpha"},
            {"red_on_base": True, "red_output": "MUTANT SURVIVED:  zoo <b> \t"},
            {"red_on_base": True, "red_output": "ordinary failure"},
            {"red_on_base": True, "red_output": "prefix MUTANT SURVIVED: mid-string"},
            {"red_on_base": "true", "red_output": "MUTANT SURVIVED: string flag"},
            {"red_on_base": 1, "red_output": "MUTANT SURVIVED: numeric flag"},
            {"red_on_base": False, "red_output": "MUTANT SURVIVED: not red on base"},
            {"red_on_base": True, "red_output": ["MUTANT SURVIVED: not a string"]},
            {"red_on_base": True, "red_output": "MUTANT SURVIVED:   "},
            "not a step",
        ],
    )
    _seed_run(ledger, tmp_project, "local", manual, ended_at=CUTOFF)
    _seed_run(ledger, tmp_project, "pr", scout, delivery="pr", pr_url=PR_URL, cost_usd=1.234567)
    _append_event_at(ledger, "local", OLD, "run_start")
    _append_event_at(
        ledger,
        "pr",
        OLD,
        "run_start",
        estimate={"cost_usd": 3.0, "size": "S", "source": "scout"},
    )
    _append_event_at(ledger, "pr", CUTOFF, "land", result="merged")
    _append_event_at(ledger, "pr", NOW, "land", result="merged")
    _append_event_at(ledger, "pr", OLD, "review_feedback")
    _append_event_at(ledger, "pr", NOW, "review_feedback")
    _append_event_at(ledger, "pr", NOW, "review_verdict")
    _seed_run(ledger, tmp_project, "outside", manual)
    _append_event_at(ledger, "outside", NOW - 1, "landed_outside")
    _seed_run(ledger, tmp_project, "old", manual)
    _seed_run(ledger, tmp_project, "future", manual, ended_at=NOW + 1)
    _seed_run(ledger, tmp_project, "open-pr", scout, delivery="pr", pr_url=PR_URL, ended_at=NOW)
    _append_event_at(ledger, "open-pr", NOW, "delivered")
    _seed_run(ledger, tmp_project, "reworked-pr", scout, delivery="pr", pr_url=PR_URL)
    _append_event_at(ledger, "reworked-pr", NOW, "land", result="merged")
    _append_event_at(ledger, "reworked-pr", NOW, "rework_requested")
    _seed_run(ledger, tmp_project, "failed-land", scout, delivery="pr", pr_url=PR_URL)
    _append_event_at(ledger, "failed-land", NOW, "land", result="merged")
    _append_event_at(ledger, "failed-land", NOW - 1, "land", result="failed")
    _seed_run(ledger, tmp_project, "awaiting", scout, status="awaiting_approval", ended_at=None)
    ledger.record_approval("awaiting", "plan", "approved")
    ledger.record_approval("awaiting", "merge", "pending")
    other_project = tmp_path / "other"
    other = _seed_task(ledger, other_project, "elsewhere")
    _seed_run(ledger, other_project, "other-project", other, ended_at=NOW)

    subdir = tmp_project / "subdir"
    subdir.mkdir()
    data = build_progress(ledger, subdir, now=NOW)

    assert data["project"] == str(tmp_project)
    assert data["window"] == {
        "since": "24h",
        "from": datetime.fromtimestamp(CUTOFF, UTC).isoformat(),
        "to": datetime.fromtimestamp(NOW, UTC).isoformat(),
    }
    assert data["triage"] is None
    assert data["headline"]["runs_landed"] == 3
    assert data["headline"]["runs_in_flight"] == 1
    assert [row["run_id"] for row in data["landed"]] == ["pr", "outside", "local"]
    assert data["landed"][0] == {
        "run_id": "pr",
        "task_id": scout,
        "landed_at": datetime.fromtimestamp(NOW, UTC).isoformat(),
        "title": "scouted",
        "source": "scout",
        "why": "A reason wrapped across lines.…",
        "cost_usd": 1.2346,
        "estimate_usd": 3.0,
        "review_rounds": 2,
        "pr_url": PR_URL,
        "files_changed": None,
        "insertions": None,
        "deletions": None,
        "proved": [],
        "structure": {"unavailable": "run commit range is missing"},
        "structure_note": None,
    }
    assert data["landed"][1]["landed_at"] == datetime.fromtimestamp(NOW - 1, UTC).isoformat()
    assert data["landed"][-1]["landed_at"] == datetime.fromtimestamp(CUTOFF, UTC).isoformat()
    assert data["landed"][-1]["source"] == "manual"
    assert data["landed"][-1]["why"] == ""
    assert data["landed"][-1]["proved"] == ["zoo <b>", "alpha"]
    assert data["landed"][-1]["estimate_usd"] is None
    text = render_progress(data)
    assert "(pr) — $1.2346 (estimated $3.00), review rounds: 2" in text
    assert "(local) — $0.0000, review rounds: 0" in text
    assert (
        text.splitlines().count(
            '  Tests that now fail when their behaviour breaks: "zoo <b>"; "alpha"'
        )
        == 2
    )  # Both manual runs used this task.
    assert data["in_flight"] == [
        {
            "run_id": "awaiting",
            "title": "scouted",
            "source": "scout",
            "status": "awaiting_approval",
            "pending": "merge",
        }
    ]


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        ([], ""),
        (["dry run"], 'Test that now fails when its behaviour breaks: "dry run"'),
        (
            ["dry run", "error path"],
            'Tests that now fail when their behaviour breaks: "dry run"; "error path"',
        ),
    ],
)
def test_proved_line_quotes_each_test_name(names: list[str], expected: str) -> None:
    assert progress.proved_line({"proved": names}) == expected


def test_progress_prefers_the_runs_own_proof_declaration(ledger: Ledger, tmp_project: Path) -> None:
    def declaration(name: str) -> dict[str, Any]:
        return {"verify": [{"red_on_base": True, "red_output": f"MUTANT SURVIVED: {name}"}]}

    task = _seed_task(
        ledger, tmp_project, "work", queued_at=CUTOFF, **declaration("later task edit")
    )
    run = _seed_run(
        ledger,
        tmp_project,
        "63a828b5-b075-4579-9808-8edff65c5caf",
        task,
        started_at=CUTOFF,
        ended_at=NOW,
        cost_usd=0.25,
    )
    snapshot = RunDir(run, ledger.db_path.parent).task_md

    def proved() -> list[str]:
        [landing] = build_progress(ledger, tmp_project, now=NOW)["landed"]
        return landing["proved"]

    assert proved() == ["later task edit"]  # Older runs may not have a snapshot.
    snapshot.parent.mkdir(parents=True)
    # The later edit removed the scout source. Only proof follows the original
    # declaration when neither version was queued automatically.
    original_task = {"source": "scout tests", **declaration("original test")}
    snapshot.write_text(serialize_frontmatter(original_task, ""), encoding="utf-8")
    data = build_progress(ledger, tmp_project, now=NOW)
    [landing] = data["landed"]
    assert landing["proved"] == ["original test"]
    assert landing["source"] == "manual"
    assert data["headline"]["cost_by_source_usd"] == {"manual": 0.25, "scout": 0.0, "auto": 0.0}
    assert data["headline"]["drafts_queued_by_hand"] == 0
    assert data["headline"]["drafts_queued_automatically"] == 0

    original = snapshot.rename(snapshot.with_name("other.md"))
    snapshot.symlink_to(original)
    assert proved() == []
    snapshot.unlink()
    snapshot.write_text("---\nverify: [unterminated\n---\n", encoding="utf-8")
    assert proved() == []
    snapshot.write_bytes(b"\xff")
    assert proved() == []
    snapshot.unlink()
    snapshot.mkdir()
    assert proved() == []


def test_progress_automatic_scout_source_and_counts(ledger: Ledger, tmp_project: Path) -> None:
    automatic = _seed_task(
        ledger,
        tmp_project,
        "automatic",
        source="scout tests",
        queued_by="helmraiser",
        created_at=CUTOFF,
        queued_at=CUTOFF,
        reported_at=datetime.fromtimestamp(NOW, UTC).isoformat(),
    )
    hand_queued = _seed_task(
        ledger, tmp_project, "hand-queued", source="scout", created_at=CUTOFF, queued_at=NOW
    )
    manual = _seed_task(ledger, tmp_project, "manual", queued_by="helmraiser", queued_at=NOW)
    for slug, task, cost in (
        ("auto-run", automatic, 0.3),
        ("scout-run", hand_queued, 0.2),
        ("manual-run", manual, 0.1),
    ):
        _seed_run(ledger, tmp_project, slug, task, ended_at=NOW, cost_usd=cost)
    pending = _seed_task(
        ledger, tmp_project, "automatic-pending", source="scout", queued_by="helmraiser"
    )
    _seed_run(ledger, tmp_project, "auto-pending", pending, status="running", ended_at=None)

    data = build_progress(ledger, tmp_project, now=NOW)

    assert [(row["source"], row["cost_usd"]) for row in data["landed"]] == [
        ("auto", 0.3),
        ("manual", 0.1),
        ("scout", 0.2),
    ]
    assert [(row["run_id"], row["source"]) for row in data["in_flight"]] == [
        ("auto-pending", "auto")
    ]
    headline = data["headline"]
    assert headline["cost_by_source_usd"] == {"manual": 0.1, "scout": 0.2, "auto": 0.3}
    assert headline["drafts_proposed"] == 2
    assert headline["drafts_queued_by_hand"] == 1
    assert headline["drafts_queued_automatically"] == 1
    assert headline["drafts_reported"] == 1
    assert [row["task_id"] for row in data["drafts"]["reported"]] == [automatic]
    text = render_progress(data)
    for fragment in (
        "[auto] automatic (auto-run)",
        "[scout] hand-queued (scout-run)",
        "[manual] manual (manual-run)",
        "[auto] automatic-pending (auto-pending)",
        "1 queued by hand, 1 queued automatically",
        "Run spend: manual $0.1000, scout $0.2000, auto $0.3000",
    ):
        assert fragment in text


@pytest.mark.parametrize("clear_queue", [False, True])
def test_progress_keeps_automatic_attribution_after_manual_requeue(
    ledger: Ledger, tmp_project: Path, monkeypatch: pytest.MonkeyPatch, clear_queue: bool
) -> None:
    queue_time = CUTOFF + 10
    monkeypatch.setattr("helmraiser.ledger.db.time.time", lambda: queue_time)
    frontmatter = {
        "id": "repair-test",
        "title": "Repair test",
        "project": str(tmp_project),
        "source": "scout tests",
        "status": "queued",
    }

    def save_task(document: str) -> str:
        return ledger.upsert_task(
            parse_task(document, tmp_project / "repair-test.md", {}), document
        )

    def save_run_snapshot(run_id: str, document: str) -> None:
        path = RunDir(run_id, ledger.db_path.parent).task_md
        path.parent.mkdir(parents=True)
        path.write_text(document, encoding="utf-8")

    automatic = serialize_frontmatter({**frontmatter, "queued_by": "helmraiser"}, "")
    task_id = save_task(automatic)
    first_queue = queue_time
    failed = _seed_run(
        ledger,
        tmp_project,
        "d1cf8c9d-29f8-41dd-9d54-051d403dd718",
        task_id,
        status="failed",
        started_at=queue_time + 1,
        ended_at=queue_time + 2,
        cost_usd=0.3,
    )
    save_run_snapshot(failed, automatic)
    assert ledger.set_task_status(task_id, "failed", run_id=failed)
    queued_by_hand = serialize_frontmatter(frontmatter, "")
    queue_time += 60
    if clear_queue:
        save_task(serialize_frontmatter({**frontmatter, "status": "draft"}, ""))
    assert save_task(queued_by_hand) == task_id
    task = ledger.get_task(task_id)
    assert task is not None and task["queued_at"] == (queue_time if clear_queue else first_queue)
    retry = _seed_run(
        ledger,
        tmp_project,
        "63a828b5-b075-4579-9808-8edff65c5caf",
        task_id,
        started_at=queue_time + 1,
        ended_at=queue_time + 2,
        cost_usd=0.2,
    )
    save_run_snapshot(retry, queued_by_hand)

    for trend_only in (False, True):
        data = build_progress(ledger, tmp_project, now=NOW, live=False, trend_only=trend_only)
        assert [(row["run_id"], row["source"]) for row in data["landed"]] == [(retry, "scout")]
        headline = data["headline"]
        assert headline["cost_by_source_usd"] == {"manual": 0.0, "scout": 0.2, "auto": 0.3}
        assert headline["drafts_queued_by_hand"] == int(clear_queue)
        assert headline["drafts_queued_automatically"] == int(not clear_queue)


def test_progress_trend_has_no_structure(
    ledger: Ledger, tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _seed_task(ledger, tmp_project, "work")
    _seed_run(ledger, tmp_project, "local", task, ended_at=NOW - 1)
    monkeypatch.setattr(
        progress, "_structure_for_range", lambda *a: pytest.fail("compared a trend row")
    )
    monkeypatch.setattr(
        progress, "_proved_tests", lambda *a: pytest.fail("collected proof for a trend row")
    )
    real_events = ledger.events
    queries = []

    def events(run_id, *, types):
        queries.append(types)
        return real_events(run_id, types=types)

    monkeypatch.setattr(ledger, "events", events)
    trend = build_progress(ledger, tmp_project, now=NOW, live=False, trend_only=True)
    assert set(trend) == {"headline", "landed"}
    assert trend["landed"] == [{"run_id": "local", "title": "work", "source": "manual"}]
    assert queries == [("land", "rework_requested", "landed_outside")]


def test_progress_uses_latest_successful_structure_note(ledger, tmp_project):
    from tests.loop.test_architecture import PART, _commit_map, _put

    base = _commit_map(tmp_project, PART, {"src/pkg/a.py": "pass\n"})
    _put(tmp_project, "pyproject.toml", '[project]\ndependencies = ["tiny-dep"]\n')
    head = _commit_at(tmp_project, "Add a dependency", NOW - 10)
    task = _seed_task(ledger, tmp_project, "work")
    for run_id, landed_at in [("noted", NOW - 1), ("same-range", NOW - 2)]:
        _seed_run(
            ledger,
            tmp_project,
            run_id,
            task,
            base_commit=base,
            head_commit=head,
            ended_at=landed_at,
        )
    picture = {
        "boxes": [
            {
                "id": "1",
                "name": "Writer",
                "detail": "Gets instructions",
                "at": [0, 0],
                "new": False,
            },
            {"id": "2", "name": "Page", "detail": "Published", "at": [1, 0], "new": False},
        ],
        "arrows": [],
    }
    note = {
        "title": "Pages use a helper now",
        "text": "The writer did it alone. Now it has a helper.",
        "before": picture,
        "after": picture,
    }
    _append_event_at(ledger, "noted", NOW + 100, "structure_note", outcome="succeeded", note=note)
    _append_event_at(
        ledger, "noted", NOW + 200, "structure_note", outcome="failed", error="Not saved"
    )
    rows = build_progress(ledger, tmp_project, now=NOW, live=False)["landed"]
    assert [(row["run_id"], row["structure_note"]) for row in rows] == [
        ("noted", note),
        ("same-range", None),
    ]
    assert rows[0]["structure"] == rows[1]["structure"]
    text = render_progress(build_progress(ledger, tmp_project, now=NOW))
    assert f"  {note['title']}\n  {note['text']}\n  New dependency: tiny-dep" in text
    assert text.count("New dependency: tiny-dep") == 2
    assert "<svg" not in text and "Gets instructions" not in text and "Not saved" not in text


@pytest.mark.parametrize("since", ["24h", "7d"])
def test_progress_hides_notes_from_before_latest_rework(ledger, tmp_project, since):
    from helmraiser.loop.progress_html import render_progress_html
    from tests.loop.test_structure_note import SAMPLE, _note_run

    run = _note_run(ledger, tmp_project, "dependency")
    with ledger._write() as conn:
        conn.execute("UPDATE runs SET delivery = 'pr' WHERE run_id = ?", (run,))
    for _ in range(2):
        _append_event_at(ledger, run, NOW - 1, "structure_note", outcome="succeeded", note=SAMPLE)
        _append_event_at(ledger, run, NOW - 1, "rework_requested")
    _append_event_at(ledger, run, NOW - 1, "land", result="merged")

    without = build_progress(ledger, tmp_project, since=since, now=NOW, live=False)
    [landing] = without["landed"]
    assert landing["run_id"] == run and landing["structure_note"] is None
    assert landing["structure"]["dependencies_added"] == ["some-dep"]
    html = render_progress_html(without)
    assert "some-dep" in html and SAMPLE["title"] not in html

    current = {**SAMPLE, "title": "The note for this landing"}
    _append_event_at(ledger, run, NOW - 1, "structure_note", outcome="succeeded", note=current)
    _append_event_at(ledger, run, NOW - 1, "structure_note", outcome="failed", error="Not saved")
    with_note = build_progress(ledger, tmp_project, since=since, now=NOW, live=False)
    assert with_note["landed"] == [{**landing, "structure_note": current}]
    html = render_progress_html(with_note)
    assert current["title"] in html and SAMPLE["title"] not in html


def test_historical_progress_partitions_midnight(
    ledger: Ledger, tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    midnight = datetime(2026, 12, 21, tzinfo=UTC)
    start = midnight - timedelta(days=1)
    end = midnight + timedelta(days=1)
    scout = _seed_task(
        ledger,
        tmp_project,
        "scouted",
        source="scout-findings",
        queued_at=start.timestamp(),
        reported_at=midnight.isoformat(),
    )
    _seed_run(ledger, tmp_project, "start", scout, ended_at=start.timestamp(), cost_usd=1.0)
    _seed_run(ledger, tmp_project, "midnight", scout, ended_at=midnight.timestamp(), cost_usd=2.0)
    _seed_run(
        ledger,
        tmp_project,
        "running",
        scout,
        status="implementing",
        started_at=start.timestamp(),
        ended_at=None,
        cost_usd=0.5,
    )

    def no_approval_lookup(*args: object) -> None:
        pytest.fail("historical progress must not query pending approvals")

    monkeypatch.setattr(ledger, "pending_approval", no_approval_lookup)
    for lower, upper, run, spend, queued, reported in (
        (start, midnight, "start", 1.5, 1, 0),
        (midnight, end, "midnight", 2.0, 0, 1),
    ):
        data = build_progress(ledger, tmp_project, now=upper.timestamp(), live=False)
        assert data["window"] == {
            "since": "24h",
            "from": lower.isoformat(),
            "to": upper.isoformat(),
        }
        assert [(row["run_id"], row["landed_at"]) for row in data["landed"]] == [
            (run, lower.isoformat())
        ]
        assert "in_flight" not in data
        headline = data["headline"]
        assert "runs_in_flight" not in headline
        assert headline["cost_by_source_usd"] == {"manual": 0.0, "scout": spend, "auto": 0.0}
        assert headline["drafts_queued_by_hand"] == queued
        assert headline["drafts_queued_automatically"] == 0
        assert headline["drafts_reported"] == reported


@pytest.mark.parametrize(
    ("goal", "expected"),
    [
        ("x" * 400, "x" * 400),
        ("x" * 400 + " more", "x" * 400 + "…"),
        ("x" * 399 + " more", "x" * 399 + "…"),
        ("Keep this " + "x" * 400, "Keep this…"),
        ("x" * 401, "…"),
    ],
)
def test_goal_truncates_at_word_boundary(goal: str, expected: str) -> None:
    assert _goal(f"## Goal\n\n{goal}") == expected


def test_progress_draft_transitions_and_triage(
    ledger: Ledger, tmp_project: Path, tmp_path: Path
) -> None:
    at_now = datetime.fromtimestamp(NOW, UTC).isoformat()
    offset = timezone(timedelta(hours=3))
    at_cutoff = datetime.fromtimestamp(CUTOFF, offset).isoformat()
    promoted = _seed_task(
        ledger,
        tmp_project,
        "promoted",
        source="scout abc",
        status="landed",
        queued_at=NOW,
        reported_at=at_cutoff,
        report_reason="Worth holding",
    )
    reported = _seed_task(
        ledger,
        tmp_project,
        "reported",
        source="scout abc",
        status="reported",
        created_at=CUTOFF,
        reported_at=at_now,
        report_reason="Owner decision needed",
    )
    duplicate = _seed_task(
        ledger,
        tmp_project,
        "duplicate",
        source="scout",
        queued_by="helmraiser",
        status="dropped",
        created_at=NOW,
        dropped_at=datetime.fromtimestamp(NOW, UTC),
        drop_reason="Already moved",
        drop_class="duplicate",
    )
    no_class = _seed_task(
        ledger,
        tmp_project,
        "no-class",
        source="scout",
        status="dropped",
        dropped_at=at_cutoff,
        drop_reason="Not needed",
    )
    auto_closed = _seed_task(
        ledger,
        tmp_project,
        "auto-closed",
        source="scout",
        queued_by="helmraiser",
        status="dropped",
        dropped_at=datetime.fromtimestamp(NOW - 1, UTC).isoformat(),
        drop_reason="Closed by triage",
        drop_class="unwanted",
        closed_by="helmraiser",
    )
    _seed_task(ledger, tmp_project, "bad-date", source="scout", dropped_at="not a date")
    _seed_task(ledger, tmp_project, "not-scout", created_at=NOW, queued_at=NOW, reported_at=at_now)
    _seed_task(
        ledger,
        tmp_project,
        "future",
        source="scout",
        created_at=NOW + 1,
        queued_at=NOW + 1,
        dropped_at=datetime.fromtimestamp(NOW + 1, UTC).isoformat(),
    )
    _seed_task(
        ledger,
        tmp_project,
        "old-report",
        source="scout",
        queued_at=OLD,
        reported_at=datetime.fromtimestamp(OLD, UTC).isoformat(),
    )
    other_project = tmp_path / "other"
    _seed_task(
        ledger, other_project, "elsewhere", source="scout", created_at=NOW, reported_at=at_now
    )

    for i, (project, timestamp, cost) in enumerate(
        [
            (tmp_project, CUTOFF, 0.1),
            (tmp_project, NOW, 0.2),
            (tmp_project, OLD, 5),
            (tmp_project, NOW + 1, 6),
            (other_project, NOW, 7),
        ]
    ):
        scout_id = ledger.create_scout(
            {
                "id": f"scout-{i}",
                "project": str(project),
                "model": "test/scout",
                "report_path": "unused",
            }
        )
        ledger.create_triage_session(
            {
                "id": f"triage-{i}",
                "scout_id": scout_id,
                "project": str(project),
                "model": "test/triage",
                "started_at": timestamp,
                "cost_usd": cost,
            }
        )

    data = build_progress(ledger, tmp_project, now=NOW)

    assert data["headline"] == {
        "drafts_proposed": 2,
        "drafts_queued_by_hand": 1,
        "drafts_queued_automatically": 0,
        "drafts_reported": 2,
        "drafts_dropped": 2,
        "drafts_auto_closed": 1,
        "runs_landed": 0,
        "runs_in_flight": 0,
        "cost_by_source_usd": {"manual": 0.0, "scout": 0.0, "auto": 0.0},
        "triage_sessions": 2,
        "triage_cost_usd": 0.3,
    }
    assert data["triage"] == {
        "decided": 0,
        "agreed": 0,
        "agreement_rate": None,
        "gate_held": 0,
        "queue_on_wrong": 0,
    }
    assert "Triage agreement to date: 0/0 (n/a)" in render_progress(data)
    assert data["drafts"] == {
        "reported": [
            {
                "task_id": reported,
                "title": "reported",
                "reason": "Owner decision needed",
                "promote_command": f"helmraiser drafts promote {reported}",
            },
            {
                "task_id": promoted,
                "title": "promoted",
                "reason": "Worth holding",
                "promote_command": f"helmraiser drafts promote {promoted}",
            },
        ],
        "dropped": [
            {
                "task_id": duplicate,
                "title": "duplicate",
                "class": "duplicate",
                "reason": "Already moved",
                "auto_closed": False,
            },
            {
                "task_id": auto_closed,
                "title": "auto-closed",
                "class": "unwanted",
                "reason": "Closed by triage",
                "auto_closed": True,
            },
            {
                "task_id": no_class,
                "title": "no-class",
                "class": None,
                "reason": "Not needed",
                "auto_closed": False,
            },
        ],
        "left_for_a_person": [],
        "waiting_for_a_turn": [],
    }


@pytest.mark.parametrize("triaged", [False, True])
def test_progress_partitions_automatic_queue_refusals(
    ledger: Ledger,
    tmp_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    triaged: bool,
) -> None:
    def draft(slug: str, **fields: Any) -> str:
        return _seed_task(ledger, tmp_project, slug, source="scout tests", **fields)

    def scout(
        scout_id: str, end: float | None, *, start: float = OLD, project: Path = tmp_project
    ) -> Path:
        return _seed_scout_result_path(ledger, project, scout_id, started_at=start, ended_at=end)

    def result(task_id: str, reason: str = "Other refusal") -> dict[str, Any]:
        return {"task_id": task_id, "queued": False, "reason": reason}

    z = draft("z", title="Current title")
    a = draft("a")
    older = draft("older")
    busy = draft("busy")
    interrupted = draft("interrupted")
    retriaged = draft("retriaged")
    no_verdict = draft("no-verdict")
    boundary = draft("boundary")
    permanent = {
        draft(slug): {"title": slug, "reason": why}
        for slug, why in (
            ("no-direction", "project notes have no readable Direction heading"),
            ("disabled", "project is not enabled for automatic queueing"),
            ("out-of-focus", "project is not a focus project"),
            ("settings", "could not read automatic queue settings"),
            ("history", "could not read run task snapshot for weekly limits"),
            ("triage-off", "triage is off"),
        )
    }
    dropped = draft("dropped", status="dropped")
    hand_queued = draft("hand-queued", status="queued", queued_at=NOW - 1)
    queued = draft("queued-item")  # Keep it a draft to test the flag separately from status.
    malformed = draft("malformed")
    weekly_limit = "weekly task limit reached (1 of 1)"
    pass_busy = "another automatic queueing pass is running"
    interruption = "automatic queueing interrupted"
    scout("newer-end", NOW - 2).write_text(
        json.dumps(
            [
                None,
                {**result(a), "reason": 101},
                result(z, weekly_limit),
                result(z, "Duplicate in the same file"),
                {**result(malformed), "queued": 0},
                result(malformed, "\ud800"),
                {**result(a, "Project is paused"), "proof_refusal": "malformed memo"},
                result(busy, pass_busy),
                result(interrupted, interruption),
                result(dropped),
                result(hand_queued),
                {**result(queued), "queued": True},
                result("unknown-task"),
            ]
        ),
        encoding="utf-8",
    )
    scout("older-end", CUTOFF, start=OLD + 0.5).write_text(
        json.dumps(
            [
                result(z, "Duplicate from an older scout"),
                result(a, pass_busy),
                result(older),
                result(retriaged, "queue is paused"),
                result(no_verdict, pass_busy),
                *(result(task_id, row["reason"]) for task_id, row in permanent.items()),
            ]
        ),
        encoding="utf-8",
    )
    if triaged:
        _record_scout_decisions(
            ledger,
            tmp_project,
            "newer-end",
            dict.fromkeys([z, busy, interrupted, a], "queue"),
            at=NOW - 3,
        )
        _record_scout_decisions(
            ledger,
            tmp_project,
            "older-end",
            dict.fromkeys([retriaged, *permanent], "queue"),
            at=CUTOFF,
        )
        _record_scout_decisions(ledger, tmp_project, "older-end", {retriaged: "report"}, at=NOW)
    scout("live-boundary", NOW).write_text(json.dumps([result(boundary)]), encoding="utf-8")
    for scout_id, end, project in (
        ("old", OLD, tmp_project),
        ("future", NOW + 1, tmp_project),
        ("unsettled", None, tmp_project),
        ("elsewhere", NOW - 1, tmp_path / "other"),
    ):
        path = scout(scout_id, end, project=project)
        path.write_text(json.dumps([result(draft(scout_id))]), encoding="utf-8")
    scout("missing-file", NOW - 1)
    scout("bad-json", NOW - 1).write_text("[", encoding="utf-8")
    scout("not-a-list", NOW - 1).write_text(json.dumps(result(malformed)), encoding="utf-8")
    scout("bad-utf8", NOW - 1).write_bytes(b"\xff")
    unreadable = scout("unreadable", NOW - 1)
    unreadable.write_text(json.dumps([result(draft("unreadable"))]), encoding="utf-8")
    scout("symlink", NOW - 1).symlink_to(unreadable)

    read_text = Path.read_text

    def read_except_unreadable(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == unreadable:
            raise PermissionError("cannot read this record")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_except_unreadable)
    waiting = [
        {"task_id": z, "title": "Current title", "reason": weekly_limit},
        {"task_id": busy, "title": "busy", "reason": pass_busy},
        {"task_id": interrupted, "title": "interrupted", "reason": interruption},
    ]
    left = [
        {"task_id": a, "title": "a", "reason": "Project is paused"},
        {"task_id": older, "title": "older", "reason": "Other refusal"},
        {"task_id": retriaged, "title": "retriaged", "reason": "queue is paused"},
        {"task_id": no_verdict, "title": "no-verdict", "reason": pass_busy},
        *({"task_id": task_id, **row} for task_id, row in permanent.items()),
    ]
    if not triaged:
        # Legacy records can have refusals even though the project has no triage verdicts.
        left = [waiting[0], left[0], *waiting[1:], *left[1:]]
        waiting = []
    live = build_progress(ledger, tmp_project, now=NOW)
    assert live["drafts"]["waiting_for_a_turn"] == waiting
    assert live["drafts"]["left_for_a_person"] == [
        {"task_id": boundary, "title": "boundary", "reason": "Other refusal"},
        *left,
    ]
    historical = build_progress(ledger, tmp_project, now=NOW, live=False)
    assert historical["drafts"]["waiting_for_a_turn"] == waiting
    assert historical["drafts"]["left_for_a_person"] == left
    text = render_progress(live)
    if triaged:
        assert (
            f"\nWaiting for its turn\n- Current title — {weekly_limit}\n- busy — {pass_busy}\n"
            f"- interrupted — {interruption}\n" in text
        )
        assert (
            "\nLeft for a person\n- boundary — Other refusal\n- a — Project is paused\n- older — Other refusal"
            f"\n- retriaged — queue is paused\n- no-verdict — {pass_busy}\n" in text
        )
    else:
        assert "Waiting for its turn" not in text
        assert (
            "\nLeft for a person\n- boundary — Other refusal\n"
            f"- Current title — {weekly_limit}\n- a — Project is paused\n- busy — {pass_busy}\n"
            f"- interrupted — {interruption}\n- older — Other refusal\n" in text
        )

    def no_record_read(path: Path, *args: Any, **kwargs: Any) -> str:
        assert path.name != "auto-queue.json", "trend rows must not read auto queue results"
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", no_record_read)
    trend = build_progress(ledger, tmp_project, now=NOW, live=False, trend_only=True)
    assert set(trend) == {"headline", "landed"}


def test_progress_without_triage_table(ledger: Ledger, tmp_project: Path) -> None:
    with ledger._write() as conn:
        conn.execute("DROP TABLE triage_decisions")
        conn.execute("DROP TABLE triage_sessions")
        conn.execute("PRAGMA user_version = 13")
    with Ledger(ledger.db_path, read_only=True) as older:
        assert not older.triage_available
        data = build_progress(older, tmp_project, now=NOW)
    assert data["headline"]["triage_sessions"] == 0
    assert data["headline"]["triage_cost_usd"] == 0.0
    assert data["triage"] is None


def test_progress_triage_agreement_is_all_time_and_aggregate_only(
    ledger: Ledger, tmp_project: Path, tmp_path: Path
) -> None:
    other_project = tmp_path / "other"
    shadow_reason = "This private shadow verdict must not be in progress."
    old_time = datetime.fromtimestamp(OLD, UTC).isoformat()
    reported = _seed_task(
        ledger, tmp_project, "reported", source="scout", status="reported", reported_at=old_time
    )
    reported_2 = _seed_task(
        ledger, tmp_project, "reported-2", source="scout", status="reported", reported_at=old_time
    )
    reported_3 = _seed_task(
        ledger, tmp_project, "reported-3", source="scout", status="reported", reported_at=old_time
    )
    dropped = _seed_task(
        ledger,
        tmp_project,
        "wrong",
        source="scout",
        status="dropped",
        drop_class="wrong",
        dropped_at=old_time,
    )
    queued = _seed_task(
        ledger, tmp_project, "queued", source="scout", status="queued", queued_at=OLD, size="M"
    )
    queued_2 = _seed_task(
        ledger, tmp_project, "queued-2", source="scout", status="queued", queued_at=OLD, size="M"
    )
    future = _seed_task(ledger, tmp_project, "future", source="scout", status="reported")
    other = _seed_task(ledger, other_project, "reported", source="scout", status="reported")
    for tag, project, timestamp, verdicts in (
        (
            "old",
            tmp_project,
            OLD,
            [
                (reported, "report"),
                (reported_2, "report"),
                (reported_3, "report"),
                (dropped, "queue"),
                (queued, "report"),
                (queued_2, "report"),
            ],
        ),
        ("future", tmp_project, NOW + 1, [(future, "report")]),
        ("other", other_project, OLD, [(other, "report")]),
    ):
        scout_id = ledger.create_scout(
            {
                "id": f"scout-{tag}",
                "project": str(project),
                "model": "test/scout",
                "report_path": "unused",
            }
        )
        ledger.create_triage_session(
            {
                "id": tag,
                "scout_id": scout_id,
                "project": str(project),
                "model": "test/triage",
                "started_at": timestamp,
                "cost_usd": 1.0,
            }
        )
        ledger.record_triage_decisions(
            tag,
            [
                {
                    "task_id": task_id,
                    "decision": decision,
                    "reason": shadow_reason,
                    "stale_files": None,
                    "decided_at": timestamp,
                }
                for task_id, decision in verdicts
            ],
        )

    subdir = tmp_project / "subdir"
    subdir.mkdir()
    data = build_progress(ledger, subdir, now=NOW)
    triage = data["triage"]
    assert triage["agreed"] == 3, "progress agreed count must count matching decisions"
    assert triage == {
        "decided": 4,
        "agreed": 3,
        "agreement_rate": 0.75,
        "gate_held": 2,
        "queue_on_wrong": 1,
    }
    assert data["headline"]["triage_sessions"] == 0
    assert data["headline"]["triage_cost_usd"] == 0.0
    text = render_progress(data)
    assert text.splitlines()[-2:] == [
        "Triage",
        "Triage agreement to date: 3/4 (75.0%); gate held: 2; queue on wrong: 1",
    ]
    assert shadow_reason not in str(data)
    assert shadow_reason not in text


def test_progress_cost_is_windowed_and_project_scoped(
    ledger: Ledger, tmp_project: Path, tmp_path: Path
) -> None:
    scout = _seed_task(ledger, tmp_project, "scout-work", source="scout abc")
    manual = _seed_task(ledger, tmp_project, "manual-work")
    _seed_run(
        ledger,
        tmp_project,
        "old-scout",
        scout,
        ended_at=NOW,
        cost_usd=1.6,
        model_plan="test/plan",
        plan_cost_usd=0.1,
    )
    _seed_run(
        ledger,
        tmp_project,
        "active-scout",
        scout,
        status="running",
        ended_at=None,
        cost_usd=0.6,
    )
    _seed_run(
        ledger,
        tmp_project,
        "failed",
        manual,
        status="failed",
        started_at=CUTOFF,
        ended_at=NOW,
        cost_usd=0.42,
        model_plan="test/plan",
        plan_cost_usd=0.12,
    )
    _seed_run(
        ledger,
        tmp_project,
        "ends-later",
        manual,
        started_at=NOW,
        ended_at=NOW + 1,
        cost_usd=20,
        model_plan="test/plan",
        plan_cost_usd=0.2,
    )
    _seed_run(
        ledger, tmp_project, "future", scout, started_at=NOW + 1, ended_at=NOW + 1, cost_usd=9
    )
    other_project = tmp_path / "other"
    other = _seed_task(ledger, other_project, "elsewhere", source="scout abc")
    _seed_run(ledger, other_project, "other-cost", other, ended_at=NOW, cost_usd=5)
    with ledger._write() as conn:
        conn.executemany(
            "INSERT INTO iterations (run_id, n, session_id, model, started_at, ended_at, cost_usd) "
            "VALUES (?, ?, 'session', 'test/implement', ?, ?, ?)",
            [
                ("old-scout", 1, OLD - 1, OLD, 0.3),
                ("old-scout", 2, OLD, CUTOFF, 0.7),
                ("active-scout", 1, CUTOFF, None, 0.25),
                ("ends-later", 1, NOW, NOW + 1, 9),
            ],
        )

    data = build_progress(ledger, tmp_project, now=NOW)

    assert data["headline"]["cost_by_source_usd"] == {"manual": 0.62, "scout": 1.8, "auto": 0.0}
    assert [(row["run_id"], row["cost_usd"]) for row in data["landed"]] == [("old-scout", 1.6)]


def _git(project: Path, *args: str, **env: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=project,
        env={**os.environ, **env},
        capture_output=True,
        check=True,
        text=True,
    ).stdout.strip()


def _commit_at(
    project: Path,
    subject: str,
    timestamp: float,
    *,
    author_time: float | None = None,
    amend: bool = False,
) -> str:
    _git(project, "add", "-A")
    author = timestamp if author_time is None else author_time
    _git(
        project,
        "commit",
        *(["--amend", "--reset-author"] if amend else []),
        "--allow-empty",
        "-m",
        subject,
        GIT_COMMITTER_DATE=f"@{int(timestamp)} +0000",
        GIT_AUTHOR_DATE=f"@{int(author)} +0000",
    )
    return _git(project, "rev-parse", "HEAD")


def _seed_iteration_commits(ledger: Ledger, run_id: str, *commits: str | None) -> None:
    with ledger._write() as conn:
        conn.executemany(
            "INSERT INTO iterations (run_id, n, session_id, model, started_at, ended_at, commit_sha) "
            "VALUES (?, ?, 'session', 'test/implement', ?, ?, ?)",
            [(run_id, n, OLD, OLD, sha) for n, sha in enumerate(commits, start=1)],
        )


@pytest.mark.parametrize(
    ("command", "output", "error"),
    [
        (("rev-parse", "--verify", "HEAD^{commit}"), None, "cannot resolve Git HEAD"),
        (("log", "--no-show-signature"), None, "cannot read Git history"),
        (("log", "--no-show-signature"), b"malformed\0history", "cannot parse Git history"),
    ],
)
def test_historical_progress_requires_git_history(
    ledger: Ledger,
    tmp_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: tuple[str, ...],
    output: bytes | None,
    error: str,
) -> None:
    _commit_at(tmp_project, "In the window", NOW - 1, amend=True)
    real_git = progress._git

    def git(project: Path, *args: str, input_data: bytes | None = None) -> bytes | None:
        if args[: len(command)] == command:
            return output
        return real_git(project, *args, input_data=input_data)

    monkeypatch.setattr(progress, "_git", git)
    with pytest.raises(ProgressProjectError, match=error) as exc:
        build_progress(ledger, tmp_project, now=NOW, live=False)
    assert str(tmp_project) in str(exc.value)
    assert build_progress(ledger, tmp_project, now=NOW)["other_commits"] == []


def test_progress_diff_stats(ledger: Ledger, tmp_project: Path) -> None:
    base = _commit_at(tmp_project, "Base", OLD, amend=True)
    (tmp_project / "README.md").write_text("Changed\nTwo lines\n")
    head = _commit_at(tmp_project, "Change README", CUTOFF)
    (tmp_project / "new.txt").write_text("One line\n")
    added = _commit_at(tmp_project, "Add a file", NOW - 2)
    (tmp_project / "new.txt").unlink()
    removed = _commit_at(tmp_project, "Remove a file", NOW - 1)
    manual = _seed_task(ledger, tmp_project, "manual")
    scout = _seed_task(ledger, tmp_project, "scout", source="scout abc")
    for name, start, tip in (
        ("insertions-only", head, added),
        ("deletions-only", added, removed),
        ("empty-diff", head, head),
        ("missing-commit", "1" * 40, head),
        ("not-a-sha", "HEAD", head),
        ("missing-head", base, None),
    ):
        _seed_run(
            ledger, tmp_project, name, manual, base_commit=start, head_commit=tip, ended_at=NOW
        )
    _seed_run(
        ledger,
        tmp_project,
        "scout-pr",
        scout,
        base_commit=base,
        head_commit=head,
        delivery="pr",
        pr_url=PR_URL,
        cost_usd=0.1,
    )
    _append_event_at(ledger, "scout-pr", NOW, "land", result="merged")
    _append_event_at(ledger, "scout-pr", NOW, "review_feedback")
    _seed_iteration_commits(ledger, "insertions-only", removed, "2" * 40)

    data = build_progress(ledger, tmp_project, now=NOW)
    assert [row["run_id"] for row in data["landed"]] == sorted(
        row["run_id"] for row in data["landed"]
    )
    assert {
        row["run_id"]: (row["files_changed"], row["insertions"], row["deletions"])
        for row in data["landed"]
    } == {
        "scout-pr": (1, 2, 1),
        "insertions-only": (1, 1, 0),
        "deletions-only": (1, 0, 1),
        "empty-diff": (0, 0, 0),
        "missing-commit": (None, None, None),
        "not-a-sha": (None, None, None),
        "missing-head": (None, None, None),
    }
    pr = data["landed"][-1]
    assert (pr["source"], pr["pr_url"], pr["cost_usd"], pr["review_rounds"]) == (
        "scout",
        PR_URL,
        0.1,
        1,
    )
    assert data["landed"][0]["source"] == "manual"


@pytest.mark.parametrize("moved_base", [False, True], ids=["direct", "moved-base"])
def test_progress_discarded_review_fix(ledger: Ledger, tmp_project: Path, moved_base: bool) -> None:
    map_dir = tmp_project / "docs/architecture"
    map_dir.mkdir(parents=True)
    (map_dir / "map.toml").write_text(
        '[parts.work]\nname = "Work"\nsummary = "Fixture"\nat = [0, 0, 1]\n'
        'files = ["accepted.py", "discarded_one.py", "discarded_two.py"]\n'
    )
    base = _commit_at(tmp_project, "Base", OLD, amend=True)
    _git(tmp_project, "checkout", "-b", "reviewed")
    (tmp_project / "accepted.py").write_text("pass\n")
    reviewed = _commit_at(tmp_project, "Reviewed change", NOW - 5)
    (tmp_project / "discarded_one.py").write_text("pass\n")
    fix_one = _commit_at(tmp_project, "First failed review fix", NOW - 4)
    (tmp_project / "discarded_two.py").write_text("pass\n")
    fix_two = _commit_at(tmp_project, "Second failed review fix", NOW - 3)
    _git(tmp_project, "reset", "--hard", reviewed)
    _git(tmp_project, "checkout", "main")
    if moved_base:
        (tmp_project / "coordinator.txt").write_text("Independent change\n")
        coordinator = _commit_at(tmp_project, "Coordinator change", NOW - 2)
        _git(tmp_project, "cherry-pick", reviewed, GIT_COMMITTER_DATE=f"@{int(NOW - 1)} +0000")
        head = _git(tmp_project, "rev-parse", "HEAD")
        assert head != reviewed
        other_commits = [coordinator]
    else:
        _git(tmp_project, "merge", "--ff-only", "reviewed")
        head = reviewed
        other_commits = []

    task = _seed_task(ledger, tmp_project, "work", status="landed")
    run = _seed_run(
        ledger, tmp_project, "run", task, base_commit=base, head_commit=head, ended_at=NOW
    )
    failed = [VerifyResult("full-suite", False, 1, 0.1, "A test failed").as_dict()]
    for n, commit in enumerate((reviewed, fix_one, fix_two), start=1):
        if n == 2:
            ledger.append_event(run, "helmraiser", "review_feedback", {"round": 1})
        passed = n == 1
        results = [VerifyResult("full-suite", True, 0, 0.1, "").as_dict()] if passed else failed
        ledger.start_iteration(run, n, "session", "test/implement")
        ledger.append_event(
            run, "helmraiser", "verify_result", {"n": n, "passed": passed, "results": results}
        )
        ledger.finish_iteration(
            run, n, agent_ok=True, commit_sha=commit, verify_passed=passed, verify_results=results
        )
        if n == 1:
            ledger.append_event(run, "helmraiser", "review_verdict", {"verdict": "concerns"})
    diagnostics = {"round": 1, "reason": "verify_exhausted", "failed_steps": ["full-suite"]}
    ledger.append_event(run, "helmraiser", "review_round_abandoned", diagnostics)

    data = build_progress(ledger, tmp_project, now=NOW)
    (row,) = data["landed"]
    assert (row["files_changed"], row["insertions"], row["deletions"]) == (1, 1, 0)
    assert row["structure"] == {
        "files_added": [{"path": "accepted.py", "part": {"id": "work", "name": "Work"}}],
        "files_removed": [],
        "links_added": [],
        "links_removed": [],
        "dependencies_added": [],
    }
    eligible = structure_note._eligible_change(ledger, run)
    assert eligible is not None
    assert eligible.endpoints == (base, reviewed)
    assert eligible.structure == row["structure"]
    assert [commit["sha"] for commit in data["other_commits"]] == other_commits

    assert [
        (iteration["commit_sha"], iteration["verify_passed"], iteration["verify_results"])
        for iteration in ledger.iterations(run)
        if iteration["n"] > 1
    ] == [(fix_one, 0, failed), (fix_two, 0, failed)]
    (abandoned,) = ledger.events(run, types=("review_round_abandoned",))
    assert abandoned["payload"] == diagnostics


@pytest.mark.parametrize("base_updated", [False, True])
def test_progress_rebased_onto_moved_base(
    ledger: Ledger, tmp_project: Path, base_updated: bool
) -> None:
    map_dir = tmp_project / "docs/architecture"
    map_dir.mkdir(parents=True)
    (map_dir / "map.toml").write_text(
        '[parts.work]\nname = "Work"\nsummary = "Fixture"\nat = [0, 0, 1]\n'
        'files = ["second.py", "other.py"]\n'
    )
    base = _commit_at(tmp_project, "Base", OLD, amend=True)
    _git(tmp_project, "checkout", "-b", "reviewed")
    (tmp_project / "first.txt").write_text("One line\n")
    first = _commit_at(tmp_project, "First iteration", CUTOFF)
    (tmp_project / "second.py").write_text("Two\nlines\n")
    reviewed = _commit_at(tmp_project, "Second iteration", CUTOFF + 1)
    _git(tmp_project, "checkout", "-b", "other-reviewed", base)
    (tmp_project / "other.py").write_text("Other run\n")
    other_reviewed = _commit_at(tmp_project, "Other run", CUTOFF + 2)

    _git(tmp_project, "checkout", "main")
    (tmp_project / "coordinator.txt").write_text("Independent change\n")
    coordinator = _commit_at(tmp_project, "Coordinator change", NOW - 4)
    _git(tmp_project, "checkout", "-b", "other-replay", other_reviewed)
    _git(
        tmp_project,
        "rebase",
        "--onto",
        coordinator,
        base,
        GIT_COMMITTER_DATE=f"@{int(NOW - 3)} +0000",
    )
    other_head = _git(tmp_project, "rev-parse", "HEAD")
    assert other_head != other_reviewed
    _git(tmp_project, "checkout", "main")
    _git(tmp_project, "merge", "--ff-only", other_head)
    _git(tmp_project, "checkout", "-b", "replay", reviewed)
    _git(
        tmp_project,
        "rebase",
        "--onto",
        other_head,
        base,
        GIT_COMMITTER_DATE=f"@{int(NOW - 1)} +0000",
    )
    replay = _git(tmp_project, "rev-parse", "HEAD")
    assert replay != reviewed
    assert _git(tmp_project, "rev-parse", "HEAD^") != first
    _git(tmp_project, "checkout", "main")
    _git(tmp_project, "merge", "--ff-only", replay)

    task = _seed_task(ledger, tmp_project, "work")
    for run_id, recorded_base, head, landed_at, iterations in (
        ("rebased", other_head if base_updated else base, replay, NOW, (first, reviewed, None)),
        ("other-run", coordinator, other_head, NOW - 2, (other_reviewed,)),
    ):
        _seed_run(
            ledger,
            tmp_project,
            run_id,
            task,
            delivery="pr",
            base_commit=recorded_base,
            head_commit=head,
        )
        _seed_iteration_commits(ledger, run_id, *iterations)
        _append_event_at(ledger, run_id, landed_at, "land", result="merged")

    data = build_progress(ledger, tmp_project, now=NOW)
    assert [row["run_id"] for row in data["landed"]] == ["rebased", "other-run"]
    row = data["landed"][0]
    assert (row["files_changed"], row["insertions"], row["deletions"]) == (2, 3, 0)
    assert row["structure"] == {
        "files_added": [{"path": "second.py", "part": {"id": "work", "name": "Work"}}],
        "files_removed": [],
        "links_added": [],
        "links_removed": [],
        "dependencies_added": [],
    }
    assert [commit["sha"] for commit in data["other_commits"]] == [coordinator]


def test_progress_other_commits(ledger: Ledger, tmp_project: Path, tmp_path: Path) -> None:
    _commit_at(tmp_project, "Base", OLD, amend=True)
    late = _commit_at(tmp_project, "Independent change", CUTOFF + 10)
    (tmp_project / "first.txt").write_text("First delivered patch\n")
    first_delivered = _commit_at(tmp_project, "First delivered change", CUTOFF + 2)
    (tmp_project / "last.txt").write_text("Last delivered patch\n")
    last_delivered = _commit_at(tmp_project, "Last delivered change", CUTOFF + 3)
    (tmp_project / "unconfirmed.txt").write_text("No confirmed landing\n")
    unmerged = _commit_at(tmp_project, "No confirmed land", CUTOFF, author_time=OLD)
    newest = _commit_at(tmp_project, "Most recent", NOW)
    _commit_at(tmp_project, "Future change", NOW + 1)
    linked = tmp_path / "linked"
    _git(tmp_project, "worktree", "add", "-b", "linked", str(linked))
    _commit_at(linked, "Not on the primary branch", NOW)
    task = _seed_task(ledger, tmp_project, "work")
    _seed_run(ledger, tmp_project, "old-land", task, base_commit=late, head_commit=last_delivered)
    _seed_run(
        ledger,
        tmp_project,
        "new-land",
        task,
        base_commit=first_delivered,
        head_commit=last_delivered,
        ended_at=NOW,
    )
    _seed_run(
        ledger,
        tmp_project,
        "open-pr",
        task,
        base_commit=last_delivered,
        head_commit=unmerged,
        delivery="pr",
        pr_url=PR_URL,
        ended_at=NOW,
    )
    _append_event_at(ledger, "open-pr", NOW, "delivered")
    _seed_run(ledger, tmp_project, "empty-land", task, base_commit=unmerged, head_commit=newest)
    _seed_run(
        ledger,
        tmp_project,
        "unreadable-range",
        task,
        base_commit="0" * 40,
        head_commit=newest,
    )

    data = build_progress(ledger, linked, now=NOW)

    assert data["project"] == str(tmp_project)
    assert [run["run_id"] for run in data["landed"]] == ["new-land"]
    assert data["other_commits"] == [
        {
            "sha": sha,
            "subject": subject,
            "committed_at": datetime.fromtimestamp(ts, UTC).isoformat(),
        }
        for sha, subject, ts in [
            (unmerged, "No confirmed land", CUTOFF),
            (late, "Independent change", CUTOFF + 10),
            (newest, "Most recent", NOW),
        ]
    ]
    _git(tmp_project, "checkout", "--detach", newest)
    detached = build_progress(ledger, tmp_project, now=NOW)
    assert detached["other_commits"] == []
    assert detached["plan"] == {}
    historical = build_progress(ledger, tmp_project, now=NOW + 1, live=False)
    assert historical["other_commits"] == []
    assert historical["headline"]["runs_landed"] == 1


def test_progress_excludes_only_recorded_merge_heads(ledger: Ledger, tmp_project: Path) -> None:
    base = _commit_at(tmp_project, "Base", OLD, amend=True)
    _git(tmp_project, "checkout", "-b", "reviewed")
    (tmp_project / "reviewed.txt").write_text("Reviewed change\n")
    reviewed = _commit_at(tmp_project, "Run change", NOW - 5)
    _git(tmp_project, "checkout", "main")
    (tmp_project / "coordinator.txt").write_text("Independent change\n")
    coordinator = _commit_at(tmp_project, "Coordinator change", NOW - 4)
    _git(
        tmp_project,
        "merge",
        "--no-ff",
        "-m",
        "Recorded merge",
        reviewed,
        GIT_COMMITTER_DATE=f"@{int(NOW - 3)} +0000",
    )
    recorded_merge = _git(tmp_project, "rev-parse", "HEAD")
    task = _seed_task(ledger, tmp_project, "work")
    _seed_run(
        ledger,
        tmp_project,
        "merged",
        task,
        delivery="pr",
        base_commit=base,
        head_commit=recorded_merge,
    )
    _seed_iteration_commits(ledger, "merged", reviewed)
    _append_event_at(ledger, "merged", NOW - 3, "land", result="merged")

    _git(tmp_project, "checkout", "-b", "unrecorded")
    (tmp_project / "unrecorded.txt").write_text("Unrecorded change\n")
    unrecorded = _commit_at(tmp_project, "Unrecorded change", NOW - 2)
    _git(tmp_project, "checkout", "main")
    _git(
        tmp_project,
        "merge",
        "--no-ff",
        "-m",
        "Unrecorded merge",
        unrecorded,
        GIT_COMMITTER_DATE=f"@{int(NOW - 1)} +0000",
    )
    unrecorded_merge = _git(tmp_project, "rev-parse", "HEAD")

    data = build_progress(ledger, tmp_project, now=NOW)
    assert [commit["sha"] for commit in data["other_commits"]] == [
        coordinator,
        unrecorded,
        unrecorded_merge,
    ]


def test_progress_compares_committed_plan(ledger: Ledger, tmp_project: Path) -> None:
    tasks = tmp_project / "TASKS.md"
    issues = tmp_project / "docs/known-issues.md"
    issues.parent.mkdir()
    tasks.write_text("# Tasks\n\n### T-1 Original title\n### T-4 Remove this task\n")
    issues.write_text("### KI-3 Broken\n- Status: open\n### KI-5 Removed issue\n- Status: open\n")
    _commit_at(tmp_project, "Baseline", OLD, amend=True)
    tasks.write_text("### T-100 Not the latest pre-window commit by time\n")
    _commit_at(tmp_project, "Clock skew", OLD - 1)
    tasks.write_text("### T-1 Edited title\n### T-10 Added at the window start\n")
    _commit_at(tmp_project, "At the window start", CUTOFF)
    tasks.write_text(tasks.read_text() + "### T-2 Added last\n")
    issues.write_text(
        "### KI-3 Repaired\n- **Status:** fixed\n"
        "### KI-4 Missing status\n"
        "### KI-10 New issue\n- Status: open\n"
        "### KI-2\n- Status: open\n"
        "##### KI-99 Unsupported heading level\n- Status: open\n"
    )
    _commit_at(tmp_project, "Update plan", NOW)
    tasks.write_text(tasks.read_text() + "### T-11 Added after the window\n")
    issues.write_text(issues.read_text() + "### KI-11 Later issue\n- Status: open\n")
    _commit_at(tmp_project, "Extend the plan after the window", NOW + 1)
    tasks.write_text("### T-99 Dirty task list\n")
    issues.unlink()

    assert build_progress(ledger, tmp_project, now=NOW)["plan"] == {
        "tasks": {
            "added": [
                {"id": "T-2", "title": "Added last"},
                {"id": "T-10", "title": "Added at the window start"},
            ],
            "removed": [{"id": "T-4", "title": "Remove this task"}],
        },
        "known_issues": {
            "opened": [
                {"id": "KI-2", "title": "", "status": "open"},
                {"id": "KI-10", "title": "New issue", "status": "open"},
            ],
            "status_changed": [
                {"id": "KI-3", "title": "Repaired", "old_status": "open", "new_status": "fixed"},
            ],
        },
    }
    assert build_progress(ledger, tmp_project, now=OLD - 2)["plan"] == {}


def test_progress_ignores_unrecognized_plan_files(ledger: Ledger, tmp_project: Path) -> None:
    issues = tmp_project / "docs/known-issues.md"
    issues.parent.mkdir()
    issues.write_text("##### KI-1 Old format\n- Status: open\n")
    _commit_at(tmp_project, "Baseline with no task list", OLD, amend=True)
    issues.write_text("### KI-1 New format\n- Status: fixed\n")
    (tmp_project / "TASKS.md").write_text("### T-3 New task\n")
    _commit_at(tmp_project, "Switch issue format and add tasks", NOW)

    assert build_progress(ledger, tmp_project, now=NOW)["plan"] == {
        "tasks": {"added": [{"id": "T-3", "title": "New task"}], "removed": []},
    }


def test_progress_accepts_state_file_headings(ledger: Ledger, tmp_project: Path) -> None:
    issues = tmp_project / "docs/known-issues.md"
    issues.parent.mkdir()
    issues.write_text("## KI-7 — Report arrives late\n- Status: open\n")
    _commit_at(tmp_project, "Start tracking issues", OLD, amend=True)
    issues.write_text(
        "## KI-7 — Report arrives late\n- **Status:** fixed\n"
        "#### KI-8: Direct colon\n- Status: open\n"
        "### KI-9 – Three hashes\n- Status: open\n"
        "# KI-10 One hash\n- Status: open\n"
        "###### KI-11 Six hashes\n- Status: open\n"
    )
    (tmp_project / "TASKS.md").write_text(
        "## T-2 — Two hashes\n"
        "### T-3 – Three hashes\n"
        "#### T-4 - Four hashes\n"
        "## T-5: Direct colon\n"
        "#### T-6 Plain title\n"
        "## T-7: — Keep this dash\n"
        "# T-8 One hash\n"
        "##### T-9 Five hashes\n"
        "###### T-10 Six hashes\n"
        "## T-11\n"
        "#### T-12 —\n"
        "#### T-4.3 Not T-4\n"
    )
    _commit_at(tmp_project, "Update the plan", NOW)

    assert build_progress(ledger, tmp_project, now=NOW)["plan"] == {
        "tasks": {
            "added": [
                {"id": "T-2", "title": "Two hashes"},
                {"id": "T-3", "title": "Three hashes"},
                {"id": "T-4", "title": "Four hashes"},
                {"id": "T-5", "title": "Direct colon"},
                {"id": "T-6", "title": "Plain title"},
                {"id": "T-7", "title": "— Keep this dash"},
            ],
            "removed": [],
        },
        "known_issues": {
            "opened": [
                {"id": "KI-8", "title": "Direct colon", "status": "open"},
                {"id": "KI-9", "title": "Three hashes", "status": "open"},
            ],
            "status_changed": [
                {
                    "id": "KI-7",
                    "title": "Report arrives late",
                    "old_status": "open",
                    "new_status": "fixed",
                },
            ],
        },
    }


def test_progress_omits_plan_file_deleted_at_head(ledger: Ledger, tmp_project: Path) -> None:
    tasks = tmp_project / "TASKS.md"
    issues = tmp_project / "docs/known-issues.md"
    issues.parent.mkdir()
    tasks.write_text("### T-1 Keep tracking this task\n")
    issues.write_text("### KI-1 Missing total\n- Status: open\n")
    _commit_at(tmp_project, "Start tracking the plan", OLD, amend=True)
    tasks.unlink()
    issues.write_text("### KI-1 Missing total\n- Status: fixed\n")
    _commit_at(tmp_project, "Remove task file and fix issue", NOW)

    assert build_progress(ledger, tmp_project, now=NOW)["plan"] == {
        "known_issues": {
            "opened": [],
            "status_changed": [
                {
                    "id": "KI-1",
                    "title": "Missing total",
                    "old_status": "open",
                    "new_status": "fixed",
                },
            ],
        },
    }


def test_progress_plan_without_earlier_commit(ledger: Ledger, tmp_project: Path) -> None:
    (tmp_project / "TASKS.md").write_text("### T-1 First task\n")
    head = _commit_at(tmp_project, "Start the plan", CUTOFF, amend=True)
    _git(tmp_project, "checkout", "--detach", head)

    data = build_progress(ledger, tmp_project, now=NOW)
    assert data["other_commits"] == []
    assert data["plan"] == {
        "tasks": {"added": [{"id": "T-1", "title": "First task"}], "removed": []}
    }


def test_historical_progress_optionally_reports_new_waiting_tasks(
    ledger: Ledger, tmp_project: Path
) -> None:
    tasks = tmp_project / "TASKS.md"
    tasks.write_text(
        "## T-2 — Change status\n- Status: doing\n" "### T-3 Already waiting\n- Status: waiting\n"
    )
    _commit_at(tmp_project, "Baseline", OLD, amend=True)
    tasks.write_text(
        "### T-10: New task\n- Status: waiting \n- Summary:  New <summary> \n"
        "## T-2 — Change status\n- **Status:**  waiting \n- **Summary:**  A <summary> \n"
        "- Status: done\n- Summary: Ignore duplicates\n"
        "### T-3 Already waiting\n- Status: waiting\n"
        "#### T-4 No fields\n##### T-5 Invalid heading\n- Status: waiting\n"
        "### T-6 No summary\n- Status: waiting\n# Notes\n- Summary: Not part of T-6\n"
    )
    _commit_at(tmp_project, "Window end state", NOW - 1)
    tasks.write_text("### T-7 Excluded end\n- Status: waiting\n")
    _commit_at(tmp_project, "At the excluded end", NOW)
    tasks.write_text("### T-8 Dirty list\n- Status: waiting\n")

    default = build_progress(ledger, tmp_project, now=NOW, live=False)
    data = build_progress(ledger, tmp_project, now=NOW, live=False, include_waiting_tasks=True)
    assert "waiting_tasks" not in default
    assert data["plan"] == default["plan"]
    assert data["waiting_tasks"] == [
        {"id": "T-2", "title": "Change status", "summary": "A <summary>"},
        {"id": "T-6", "title": "No summary"},
        {"id": "T-10", "title": "New task", "summary": "New <summary>"},
    ]
    for options in ({"live": True}, {"live": False, "trend_only": True}):
        with pytest.raises(ValueError, match="waiting tasks require a full historical report"):
            build_progress(ledger, tmp_project, now=NOW, include_waiting_tasks=True, **options)


@pytest.mark.parametrize("unreadable", [False, True])
def test_waiting_tasks_baseline_absent_or_unreadable(
    ledger: Ledger, tmp_project: Path, unreadable: bool
) -> None:
    tasks = tmp_project / "TASKS.md"
    if unreadable:
        tasks.write_bytes(b"\xff")
    _commit_at(tmp_project, "Baseline", OLD, amend=True)
    tasks.write_text("### T-1 Wait for the owner\n- Status: waiting\n")
    _commit_at(tmp_project, "Start waiting", CUTOFF)

    if unreadable:
        with pytest.raises(
            ProgressProjectError, match=f"cannot read committed TASKS.md for {tmp_project}"
        ):
            build_progress(ledger, tmp_project, now=NOW, live=False, include_waiting_tasks=True)
    else:
        data = build_progress(ledger, tmp_project, now=NOW, live=False, include_waiting_tasks=True)
        assert data["waiting_tasks"] == [{"id": "T-1", "title": "Wait for the owner"}]
