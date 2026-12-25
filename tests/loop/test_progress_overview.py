from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from helmraiser.ledger.db import Ledger
from helmraiser.loop import progress_overview
from helmraiser.loop.progress_overview import (
    FailedScout,
    NeedsYou,
    ProjectOverview,
    UnavailableProject,
    build_progress_overview,
)
from helmraiser.loop.progress_style import LandedDay
from tests.loop.test_progress import _append_event_at, _commit_at, _seed_run, _seed_task

SNAPSHOT = datetime(2026, 12, 25, 12, 32, tzinfo=UTC)
NOW = SNAPSHOT.timestamp()
END = SNAPSHOT.replace(hour=0, minute=0).timestamp()
START = END - 86400
DAY = (SNAPSHOT - timedelta(days=1)).date()


def _task(ledger: Ledger, project: Path, slug: str, **fields: Any) -> str:
    updated = fields.pop("updated_at", NOW)
    task_id = _seed_task(ledger, project, slug, **fields)
    with ledger._write() as conn:
        conn.execute("UPDATE tasks SET updated_at = ? WHERE task_id = ?", (updated, task_id))
    return task_id


def _project_row(ledger: Ledger, tmp_path: Path) -> ProjectOverview:
    [row] = build_progress_overview(ledger, tmp_path / "reports", now=NOW).projects
    assert isinstance(row, ProjectOverview), row
    return row


def test_needs_you_approvals(ledger: Ledger, tmp_project: Path, tmp_path: Path) -> None:
    for slug, kind, created in (
        ("Pending plan", "plan", NOW - 60),
        ("Old pending merge", "merge", NOW - 49 * 3600),
        ("Resolved", "merge", NOW - 3600),
    ):
        task = _task(ledger, tmp_project, slug)
        run = _seed_run(
            ledger, tmp_project, slug, task, status="awaiting_approval", started_at=START - 86400
        )
        approval = ledger.record_approval(run, kind, "pending")
        with ledger._write() as conn:
            conn.execute("UPDATE approvals SET decided_at = ? WHERE id = ?", (created, approval))
        if slug == "Resolved":
            assert ledger.decide_approval(approval, "approved")

    assert set(_project_row(ledger, tmp_path).needs_you) == {
        NeedsYou("Run waits for approval: Pending plan", "plan · 1 minute"),
        NeedsYou("Run waits for approval: Old pending merge", "merge · 2 days"),
    }


def test_needs_you_failed_runs(ledger: Ledger, tmp_project: Path, tmp_path: Path) -> None:
    for slug, status, ended in (
        ("Start boundary", "failed", START),
        ("Before start", "failed", START - 1),
        ("End boundary", "failed", END),
        ("Queued again", "queued", END - 1),
        ("Retried", "running", END - 1),
        ("Equal starts", "failed", END - 1),
    ):
        task = _task(ledger, tmp_project, slug, status=status)
        _seed_run(
            ledger,
            tmp_project,
            slug,
            task,
            status="failed",
            started_at=START - 2,
            ended_at=ended,
            failure_reason="Tests failed" if slug == "Start boundary" else None,
        )
        if slug in {"Retried", "Equal starts"}:
            _seed_run(
                ledger,
                tmp_project,
                slug + " retry",
                task,
                status="running",
                started_at=END + 1 if slug == "Retried" else START - 2,
                ended_at=None,
            )

    assert set(_project_row(ledger, tmp_path).needs_you) == {
        NeedsYou("Run failed: Start boundary", "Run Start boundary · Tests failed"),
        NeedsYou("Run failed: Equal starts", "Run Equal starts"),
    }


def test_needs_you_old_scout_drafts(ledger: Ledger, tmp_project: Path, tmp_path: Path) -> None:
    for hours in (47, 48, 49, 121):
        _task(ledger, tmp_project, str(hours), source="scout-code", created_at=NOW - 3600 * hours)
    _task(ledger, tmp_project, "manual", created_at=NOW - 3600 * 200)
    _task(
        ledger,
        tmp_project,
        "reported",
        source="scout",
        status="reported",
        created_at=NOW - 3600 * 200,
    )
    assert _project_row(ledger, tmp_path).needs_you == [
        NeedsYou("2 unreviewed scout drafts", "Oldest: 5 days")
    ]


def test_needs_you_waiting_tasks(ledger: Ledger, tmp_project: Path, tmp_path: Path) -> None:
    _task(ledger, tmp_project, "Recent")
    task_file = tmp_project / "TASKS.md"
    task_file.write_text(
        "## T-2 — In progress before\n- Status: doing\n"
        "### T-1 Already waiting\n- **Status:** waiting\n"
    )
    _commit_at(tmp_project, "Baseline", START - 1, amend=True)
    task_file.write_text(
        "## T-2 — In progress before\n- **Status:** waiting\n- Summary: Try it on a phone.\n"
        "### T-1 Already waiting\n- Status: waiting\n"
        "#### T-3: New and waiting\n- Status: waiting\n- **Summary:** Ask the owner.\n"
    )
    _commit_at(tmp_project, "Updated plan", START)
    assert _project_row(ledger, tmp_path).needs_you == [
        NeedsYou("Task now waits: In progress before", "T-2 · Try it on a phone."),
        NeedsYou("Task now waits: New and waiting", "T-3 · Ask the owner."),
    ]


def _scout(ledger: Ledger, project: Path, slug: str, **fields: Any) -> None:
    ledger.create_scout(
        {"id": slug, "project": str(project), "model": "test/scout", "report_path": "", **fields}
    )


def test_overview_collection_scope_and_windows(
    ledger: Ledger,
    tmp_project: Path,
    tmp_path: Path,
    git_init: Callable[[Path], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sibling = tmp_path / "another"
    sibling.mkdir()
    git_init(sibling)
    excluded, inactive, missing = (tmp_path / name for name in ("excluded", "inactive", "missing"))
    _task(ledger, inactive, "old", updated_at=NOW - 30 * 86400 - 1)
    _task(ledger, excluded, "out of scope")
    _task(ledger, missing, "unavailable")
    manual = _task(ledger, tmp_project, "manual", updated_at=NOW - 30 * 86400)
    scout = _task(ledger, sibling, "scouted", source="scout-fix")
    _seed_run(ledger, tmp_project, "manual", manual, ended_at=START, cost_usd=1.5)
    _seed_run(ledger, sibling, "scouted", scout, ended_at=END - 1, cost_usd=2)
    _append_event_at(ledger, "scouted", START, "review_feedback")
    _seed_run(ledger, sibling, "last week", scout, ended_at=START - 6 * 86400)
    _seed_run(ledger, sibling, "outside", scout, ended_at=END, cost_usd=100)

    _scout(ledger, sibling, "running", started_at=START, cost_usd=100)
    for slug, started, ended in (
        ("Spent after end", START, END + 1),
        ("Failed at start", START - 1, START),
        ("Failed at end", END - 1, END),
        ("Started at end", END, END + 1),
        ("Failed before start", START - 2, START - 1),
    ):
        _scout(
            ledger,
            sibling,
            slug,
            lens="tests",
            started_at=started,
            ended_at=ended,
            cost_usd=1.25,
            outcome="failed",
            error=slug,
        )

    calls: dict[str, list[dict[str, Any]]] = {}
    real_build = progress_overview.build_progress

    def record_build(ledger: Ledger, project: str, **kwargs: Any) -> dict[str, Any]:
        calls.setdefault(project, []).append(kwargs)
        return real_build(ledger, project, **kwargs)

    monkeypatch.setattr(progress_overview, "build_progress", record_build)
    data = build_progress_overview(
        ledger, tmp_path / "reports", now=NOW, scope=lambda project: project != str(excluded)
    )
    assert data.day == DAY
    assert data.snapshot == SNAPSHOT
    assert [row.project for row in data.projects] == sorted(
        map(str, (sibling, missing, tmp_project))
    )
    rows = {row.project: row for row in data.projects}
    assert rows[str(missing)] == UnavailableProject(
        str(missing), f"cannot use the primary Git checkout for {missing}"
    )
    assert set(calls) == set(rows)
    assert len(calls[str(missing)]) == 1
    for project in (sibling, tmp_project):
        assert calls[str(project)] == [
            {"since": "24h", "now": END, "live": False, "include_waiting_tasks": True},
            *[
                {"since": "24h", "now": END - offset * 86400, "live": False, "trend_only": True}
                for offset in range(6, 0, -1)
            ],
        ]
    scouted, manual_row = rows[str(sibling)], rows[str(tmp_project)]
    assert isinstance(scouted, ProjectOverview)
    assert isinstance(manual_row, ProjectOverview)
    assert (manual_row.run_spend, manual_row.scout_spend) == (1.5, 0)
    assert (scouted.run_spend, scouted.scout_spend) == (2, 2.5)
    assert [row["review_rounds"] for row in scouted.landed] == [1]
    assert scouted.days == [
        LandedDay(DAY - timedelta(days=offset), int(offset in {6, 0}), 0)
        for offset in range(6, -1, -1)
    ]
    assert manual_row.days[-1] == LandedDay(DAY, 0, 1)
    assert scouted.failed_scouts == [
        FailedScout("tests", datetime.fromtimestamp(START, UTC), "Failed at start")
    ]
