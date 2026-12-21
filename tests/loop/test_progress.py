from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from helmraiser.ledger.db import Ledger
from helmraiser.loop.progress import build_progress
from helmraiser.utils.markdown import serialize_frontmatter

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
) -> str:
    task_id = f"-{project.name}/{slug}"
    snapshot = serialize_frontmatter({"source": source}, body)
    with ledger._write() as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, id, project, title, priority, status, policy, "
            "isolation, source_path, snapshot, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 1, 'draft', 'review', 'none', ?, ?, ?, ?)",
            (task_id, slug, str(project), title or slug, str(project / slug), snapshot, OLD, NOW),
        )
    return task_id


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
    scout = _seed_task(ledger, tmp_project, "scouted", source="scout-findings", body=body)
    manual = _seed_task(ledger, tmp_project, "by-hand", body="## Verify\n\nNo goal here.")
    _seed_run(ledger, tmp_project, "local", manual, ended_at=CUTOFF)
    _seed_run(ledger, tmp_project, "pr", scout, delivery="pr", pr_url=PR_URL, cost_usd=1.234567)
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
    assert data["headline"]["runs_landed"] == 3
    assert data["headline"]["runs_in_flight"] == 1
    assert [row["run_id"] for row in data["landed"]] == ["pr", "outside", "local"]
    assert data["landed"][0] == {
        "run_id": "pr",
        "task_id": scout,
        "title": "scouted",
        "source": "scout",
        "why": "A reason wrapped across lines. "
        + "x" * (400 - len("A reason wrapped across lines. ")),
        "cost_usd": 1.2346,
        "review_rounds": 2,
        "pr_url": PR_URL,
        "files_changed": None,
        "insertions": None,
        "deletions": None,
    }
    assert data["landed"][-1]["source"] == "manual"
    assert data["landed"][-1]["why"] == ""
    assert data["in_flight"] == [
        {
            "run_id": "awaiting",
            "title": "scouted",
            "source": "scout",
            "status": "awaiting_approval",
            "pending": "merge",
        }
    ]
