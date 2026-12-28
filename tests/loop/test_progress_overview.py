import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

from helmraiser.ledger.db import Ledger
from helmraiser.loop import progress, progress_overview
from helmraiser.loop.progress import daily_progress_path
from helmraiser.loop.progress_overview import (
    FailedScout,
    NeedsYou,
    ProgressOverview,
    ProjectOverview,
    UnavailableProject,
    build_progress_overview,
    render_progress_overview,
)
from helmraiser.loop.progress_style import LandedDay
from tests.loop.test_architecture import PART, _commit_map, _put
from tests.loop.test_progress import (
    _append_event_at,
    _commit_at,
    _seed_run,
    _seed_scout_result_path,
    _seed_task,
)
from tests.loop.test_progress_html import _Page
from tests.loop.test_structure_note import SAMPLE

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
        if slug == "Pending plan":
            ledger.record_approval(run, "scope", "pending")  # The latest pending row wins.
        approval = ledger.record_approval(run, kind, "pending")
        with ledger._write() as conn:
            conn.execute("UPDATE approvals SET decided_at = ? WHERE id = ?", (created, approval))
        if slug == "Resolved":
            assert ledger.decide_approval(approval, "approved")

    queries: list[str] = []
    conn = ledger._get_conn()
    conn.set_trace_callback(queries.append)
    try:
        assert set(_project_row(ledger, tmp_path).needs_you) == {
            NeedsYou("Run waits for approval: Pending plan", "plan · 1 minute"),
            NeedsYou("Run waits for approval: Old pending merge", "merge · 2 days"),
        }
    finally:
        conn.set_trace_callback(None)
    [query] = [query for query in queries if "FROM approvals" in query]
    assert str(tmp_project) in query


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


def test_overview_hides_unpicked_pair_failure_reason(ledger: Ledger, tmp_project: Path) -> None:
    model = "example/private-model"
    reason = f"{model} did not respond"
    task = _task(ledger, tmp_project, "Compare the runs", status="failed")
    failed = _seed_run(
        ledger,
        tmp_project,
        "run-x",
        task,
        model_implement=model,
        started_at=START,
        ended_at=START + 1,
        status="failed",
        failure_reason=reason,
    )
    other = _seed_run(
        ledger, tmp_project, "run-y", task, started_at=START, ended_at=START + 1, status="aborted"
    )
    experiment = ledger.start_experiment("trial", {"A": {}, "B": {}}, quota_brake=0.85)
    pair = ledger.create_pair(experiment, task, "A", "B")
    with ledger._write() as conn:
        conn.execute("UPDATE pairs SET run_x = ?, run_y = ? WHERE id = ?", (failed, other, pair))

    def render() -> str:
        return render_progress_overview(
            build_progress_overview(ledger, tmp_project.parent / "reports", now=NOW)
        )

    html = render()
    assert "Run failed: Compare the runs" in html
    assert "Run run-x · hidden did not respond" in html
    assert model not in html and "private-model" not in html

    assert ledger.set_pair_pick(pair, "Y", decided_by="judged")
    assert f"Run run-x · {reason}" in render()


def test_needs_you_ignores_later_failure_when_task_landed(
    ledger: Ledger, tmp_project: Path, tmp_path: Path
) -> None:
    task = _task(ledger, tmp_project, "Land the winner", status="landed")
    winner = _seed_run(ledger, tmp_project, "winner", task, started_at=START, ended_at=START + 3)
    loser = _seed_run(
        ledger,
        tmp_project,
        "loser",
        task,
        started_at=START + 1,
        ended_at=START + 2,
        status="failed",
        failure_reason="Losing arm failed",
    )
    experiment = ledger.start_experiment("trial", {"A": {}, "B": {}}, quota_brake=0.85)
    pair = ledger.create_pair(experiment, task, "A", "B")
    with ledger._write() as conn:
        conn.execute("UPDATE pairs SET run_x = ?, run_y = ? WHERE id = ?", (winner, loser, pair))
    assert ledger.set_pair_pick(pair, "X", decided_by="judged")

    row = _project_row(ledger, tmp_path)

    assert [run["run_id"] for run in row.landed] == [winner]
    assert row.needs_you == []


def test_overview_counts_waiting_scout_drafts(
    ledger: Ledger, tmp_project: Path, tmp_path: Path
) -> None:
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
    _task(
        ledger,
        tmp_project,
        "today",
        source="scout-code",
        queued_by="helmraiser",
        created_at=END + 1,
    )

    html = render_progress_overview(build_progress_overview(ledger, tmp_path / "reports", now=NOW))
    drafts = html.split("<h2>What happened to the drafts</h2>")[1].split("</section>")[0]
    needs_you = html.split("<h2>Needs you</h2>")[1].split("</section>")[0]

    assert "<b>5</b>Waiting</div>" in drafts
    assert "unreviewed scout" not in needs_you
    assert "Nothing needs your attention." in needs_you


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
    structure_cache = {}
    data = build_progress_overview(
        ledger,
        tmp_path / "reports",
        now=NOW,
        scope=lambda project: project != str(excluded),
        structure_cache=structure_cache,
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
    full_call = {
        "since": "24h",
        "now": END,
        "live": False,
        "include_waiting_tasks": True,
        "structure_cache": structure_cache,
    }
    assert calls[str(missing)] == [full_call]
    for project_calls in calls.values():
        assert project_calls[0]["structure_cache"] is structure_cache
    for project in (sibling, tmp_project):
        assert calls[str(project)] == [
            full_call,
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
    html = render_progress_overview(data)
    assert "Daily activity totals exclude projects with unavailable data." in html
    assert f"Data unavailable: cannot use the primary Git checkout for {missing}" in html


def test_overview_links_unavailable_project_to_existing_daily_page(
    ledger: Ledger, tmp_path: Path
) -> None:
    project = tmp_path / "missing # project"
    _task(ledger, project, "No checkout")
    reports = tmp_path / "reports"
    reports.mkdir(mode=0o700)
    daily = daily_progress_path(reports, str(project), DAY)
    daily.parent.mkdir(mode=0o700)
    daily.write_text("Previously published")

    html = render_progress_overview(build_progress_overview(ledger, reports, now=NOW))

    assert "Data unavailable: cannot use the primary Git checkout" in html
    assert "Daily activity totals exclude projects with unavailable data." in html
    assert _Page(html).links == [("a", quote(daily.relative_to(reports).as_posix()))]


def test_overview_keeps_ledger_alerts_without_git(ledger: Ledger, tmp_path: Path) -> None:
    project = tmp_path / "missing-checkout"
    waiting = _task(ledger, project, "Review the change", status="awaiting_approval")
    pending_run = _seed_run(
        ledger,
        project,
        "wait-for-merge",
        waiting,
        status="awaiting_approval",
        started_at=START,
        ended_at=None,
    )
    approval = ledger.record_approval(pending_run, "merge", "pending")
    with ledger._write() as conn:
        conn.execute("UPDATE approvals SET decided_at = ? WHERE id = ?", (NOW - 3600, approval))
    failed = _task(ledger, project, "Repair the build", status="failed")
    _seed_run(
        ledger,
        project,
        "failed-build",
        failed,
        status="failed",
        started_at=START,
        ended_at=START + 1,
        failure_reason="Tests failed",
    )
    _task(ledger, project, "Older idea", source="scout-code", created_at=NOW - 49 * 3600)

    html = render_progress_overview(build_progress_overview(ledger, tmp_path / "reports", now=NOW))
    needs_you = html.split("<h2>Needs you</h2>")[1].split("</section>")[0]

    drafts = html.split("<h2>What happened to the drafts</h2>")[1].split("</section>")[0]

    assert "2 items need you." in html
    assert "Run waits for approval: Review the change</b>merge · 1 hour" in needs_you
    assert "Run failed: Repair the build</b>Run failed-build · Tests failed" in needs_you
    assert "<b>1</b>Waiting</div>" in drafts
    assert "Daily activity totals exclude projects with unavailable data." in html
    assert "unreviewed scout" not in needs_you
    assert "Could not be fully checked: missing-checkout." in needs_you
    assert "Nothing needs your attention." not in needs_you


def test_overview_reports_incomplete_check_instead_of_all_clear(
    ledger: Ledger, tmp_project: Path, tmp_path: Path
) -> None:
    _task(ledger, tmp_project, "No actions")
    (tmp_project / "TASKS.md").write_bytes(b"\xff")
    _commit_at(tmp_project, "Unreadable tasks", START, amend=True)

    html = render_progress_overview(build_progress_overview(ledger, tmp_path / "reports", now=NOW))
    needs_you = html.split("<h2>Needs you</h2>")[1].split("</section>")[0]

    assert f"Could not be fully checked: {tmp_project.name}." in needs_you
    assert "Nothing needs your attention." not in needs_you
    assert "Data unavailable: cannot read committed TASKS.md" in html


@pytest.mark.parametrize("missing_checkout", [True, False])
def test_overview_keeps_scout_failures_for_unavailable_project(
    ledger: Ledger, tmp_project: Path, tmp_path: Path, missing_checkout: bool
) -> None:
    project = tmp_path / "missing-checkout" if missing_checkout else tmp_project
    _task(ledger, project, "Recent task")
    if not missing_checkout:
        (project / "TASKS.md").write_bytes(b"\xff")
        _commit_at(project, "Unreadable tasks", START, amend=True)
    _scout(
        ledger,
        project,
        "failed-scout",
        lens="tests",
        started_at=START,
        ended_at=START + 60,
        outcome="failed",
        cost_usd=1.25,
        error="Cannot open <results>",
    )

    html = render_progress_overview(build_progress_overview(ledger, tmp_path / "reports", now=NOW))

    assert "<h2>What went wrong</h2>" in html
    assert (
        f"{project.name}: tests scout failed at Thursday 24 December 2026, 00:01 UTC"
        " — Cannot open &lt;results&gt;"
    ) in html
    assert "Daily activity totals exclude projects with unavailable data." in html
    assert "total spend</dt><dd>$0.00" in html
    assert "<b>$0.00</b>Scouts" in html


def test_overview_renders_sections_and_totals(
    ledger: Ledger, tmp_project: Path, tmp_path: Path, git_init: Callable[[Path], None]
) -> None:
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    git_init(sibling)
    manual = _task(ledger, tmp_project, "manual")
    _seed_run(ledger, tmp_project, "manual", manual, ended_at=START, cost_usd=1.125)
    in_window = datetime.fromtimestamp(START, UTC).isoformat()
    scout = _task(ledger, sibling, "scouted", source="scout-code", queued_at=START, status="landed")
    _seed_run(ledger, sibling, "scouted", scout, ended_at=END - 1, cost_usd=2.125)
    _append_event_at(ledger, "scouted", START, "review_feedback")
    automatic = _task(
        ledger,
        sibling,
        "automatic",
        source="scout tests",
        queued_by="helmraiser",
        queued_at=START,
        status="landed",
    )
    _seed_run(ledger, sibling, "auto", automatic, ended_at=END - 2, cost_usd=0.625)
    abandoned = _task(ledger, sibling, "Other work")
    _seed_run(
        ledger, sibling, "not-landed", abandoned, status="aborted", ended_at=START, cost_usd=0.625
    )
    _task(ledger, sibling, "kept", source="scout", reported_at=in_window, status="reported")
    _task(ledger, tmp_project, "dropped", source="scout", dropped_at=in_window, status="dropped")
    _task(
        ledger,
        sibling,
        "closed",
        source="scout",
        status="dropped",
        dropped_at=in_window,
        closed_by="helmraiser",
    )
    for i, (project, outcome, cost, triage) in enumerate(
        [(sibling, "failed", 0.375, 0.125), (tmp_project, "succeeded", 0.625, 0.25)]
    ):
        _scout(
            ledger,
            project,
            f"spent-{i}",
            lens="tests",
            started_at=START,
            ended_at=START + 60,
            outcome=outcome,
            cost_usd=cost,
            error="Cannot open results" if outcome == "failed" else None,
        )
        ledger.create_triage_session(
            {
                "id": f"triage-{i}",
                "scout_id": f"spent-{i}",
                "project": str(project),
                "model": "test/triage",
                "started_at": START,
                "cost_usd": triage,
            }
        )

    draft = _task(ledger, tmp_project, "waiting-draft", source="scout tests")
    refusal = "Automatic queue is on hold for this project"
    record = _seed_scout_result_path(
        ledger, tmp_project, "refusing-scout", started_at=START, ended_at=START + 60
    )
    record.write_text(
        json.dumps([{"task_id": draft, "queued": False, "reason": refusal}]), encoding="utf-8"
    )
    page = render_progress_overview(build_progress_overview(ledger, tmp_path / "reports", now=NOW))
    assert _Page(page).headings == [
        "3 changes landed in 2 projects.\n0 items need you.",
        "Needs you",
        "By project",
        "Where the money went",
        "What happened to the drafts",
        "What landed",
        "What went wrong",
    ]
    for fragment in (
        "Thursday 24 December 2026",
        "24 December 2026: 2 scout, 1 manual",
        "found by scouts</dt><dd>2 (1 started automatically)</dd>",
        "needed no review fix</dt><dd>2 of 3",
        "total spend</dt><dd>$5.88",
        "$4.50</b>Run spend",
        "$1.00</b>Scouts",
        "$0.38</b>Draft triage",
        "<b>1</b>Hand-queued</div>",
        "<b>1</b>Auto-queued</div>",
        "<b>1</b>Reported",
        "<b>1</b>Dropped",
        "<b>1</b>Waiting</div>",
        "sibling: tests scout failed at Thursday 24 December 2026, 00:01 UTC — Cannot open results",
        "Snapshot taken Friday 25 December 2026,\n12:32 UTC.",
    ):
        assert fragment in page
    assert page.count('<details class="run">') == 3
    assert '<b class="tag s">auto</b><span>automatic</span>' in page
    assert "Left for a person" not in page and refusal not in page
    assert "yesterday" not in page.lower()
    assert "passed first time" not in page.lower()


def test_overview_shows_note_without_drawing_pictures(ledger, tmp_project, tmp_path, monkeypatch):
    from helmraiser.loop import structure_note_html

    base = _commit_map(tmp_project, PART, {"src/pkg/a.py": "pass\n"})
    _put(tmp_project, "pyproject.toml", '[project]\ndependencies = ["tiny-dep"]\n')
    tip = _commit_at(tmp_project, "Add a dependency", START + 10)
    _seed_run(
        ledger,
        tmp_project,
        "noted",
        _task(ledger, tmp_project, "Noted landing"),
        base_commit=base,
        head_commit=tip,
        ended_at=START + 11,
    )
    _seed_run(
        ledger,
        tmp_project,
        "plain",
        _task(ledger, tmp_project, "Plain landing"),
        base_commit=base,
        head_commit=tip,
        ended_at=START + 10,
    )
    _append_event_at(ledger, "noted", NOW, "structure_note", outcome="succeeded", note=SAMPLE)
    monkeypatch.setattr(
        structure_note_html,
        "render_structure_pictures",
        lambda *_: pytest.fail("the overview must not render pictures"),
    )
    page = render_progress_overview(build_progress_overview(ledger, tmp_path / "reports", now=NOW))
    rows = page.split("<h2>What landed</h2>", 1)[1]
    noted, plain = rows.split("<span>Plain landing</span>", 1)
    assert f'<p class="structure-note-title">{SAMPLE["title"]}</p>' in noted
    assert f'<p class="structure-note-text">{escape(SAMPLE["text"])}</p>' in noted
    assert 'class="structure-note"' not in plain
    assert "New dependency: tiny-dep" in noted and "New dependency: tiny-dep" in plain
    assert not any(
        token in page
        for token in ('class="structure-picture"', "<h4>Before</h4>", "<h4>After</h4>")
    )
    assert '<svg class="bars"' in page


def test_overview_excludes_landed_drafts_only_from_project_counts(
    ledger: Ledger, tmp_project: Path, tmp_path: Path
) -> None:
    transition = datetime.fromtimestamp(START, UTC).isoformat()
    landed_report = _task(
        ledger,
        tmp_project,
        "later-landed",
        title="Same title",
        source="scout",
        reported_at=transition,
        queued_at=START + 1,
        status="landed",
    )
    landed_drop = _task(
        ledger,
        tmp_project,
        "dropped-landed",
        source="scout",
        dropped_at=transition,
        status="landed",
    )
    _seed_run(ledger, tmp_project, "reported-run", landed_report, ended_at=START + 2)
    _seed_run(ledger, tmp_project, "dropped-run", landed_drop, ended_at=START + 3)
    _task(
        ledger,
        tmp_project,
        "still-reported",
        title="Same title",
        source="scout",
        reported_at=transition,
        status="reported",
    )
    _task(
        ledger,
        tmp_project,
        "still-dropped",
        source="scout",
        dropped_at=transition,
        status="dropped",
    )
    _task(
        ledger,
        tmp_project,
        "auto-closed",
        source="scout",
        dropped_at=transition,
        closed_by="helmraiser",
        status="dropped",
    )

    page = render_progress_overview(build_progress_overview(ledger, tmp_path / "reports", now=NOW))

    assert '<span class="mute">1 reported, 1 dropped</span>' in page
    assert "<b>1</b>Hand-queued</div>" in page
    assert "started automatically" not in page
    assert "<b>2</b>Reported" in page
    assert "<b>2</b>Dropped" in page


def test_overview_escapes_values_and_only_links_existing_daily_pages(
    ledger: Ledger, tmp_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reports = tmp_path / "reports"
    reports.mkdir(mode=0o700)
    project = tmp_path / 'work #<project> "one"'
    project.symlink_to(tmp_project, target_is_directory=True)
    title, reason, summary = "Fix <title>", 'Avoid <reason> & "quotes".', "Try <task-summary>."
    task = _task(
        ledger,
        project,
        "work",
        title=title,
        body=f"## Goal\n\n{reason}",
        verify=[{"red_on_base": True, "red_output": "MUTANT SURVIVED: test <b>"}],
    )
    _seed_run(ledger, project, "run", task, ended_at=START)
    (tmp_project / "TASKS.md").write_text(
        f"## T-2 Try it\n- Status: waiting\n- Summary: {summary}\n"
    )
    _commit_at(tmp_project, "Waiting", START, amend=True)
    daily = daily_progress_path(reports, str(project), DAY)
    daily.parent.mkdir(mode=0o700)
    daily.write_text("daily")
    _task(ledger, tmp_project, "quiet")
    other = daily_progress_path(reports, str(tmp_project), DAY)
    other.parent.mkdir(mode=0o700)
    other.with_name("weekly-2026-W51.html").write_text("weekly")
    other.symlink_to(daily)

    data = build_progress_overview(ledger, reports, now=NOW)

    def no_reads(*args: object, **kwargs: object) -> Any:
        pytest.fail("rendering must not read the filesystem, Git or ledger")

    with monkeypatch.context() as m:
        m.setattr(Path, "lstat", no_reads)
        m.setattr(Path, "open", no_reads)
        m.setattr(progress, "_run_git", no_reads)
        m.setattr(ledger, "_get_conn", no_reads)
        html = render_progress_overview(data)
    for value in (str(project), title, reason, summary):
        assert escape(value) in html
    landing = html.split('<details class="run">', 1)[1]
    fold, after = landing.split("</details>", 1)
    assert escape(title) in fold
    assert "behaviour breaks:" not in fold
    assert after.startswith(
        "<p>Test that now fails when its behaviour breaks: &quot;test &lt;b&gt;&quot;</p>"
    )
    assert "test <b>" not in html
    page = _Page(html)
    assert {tag for tag, _ in page.tags}.isdisjoint(
        {"project", "reason", "task-summary", "img", "script"}
    )
    assert page.links == [("a", quote(daily.relative_to(reports).as_posix()))]
    assert "%20%23" in (page.links[0][1] or "")
    assert "0 changes landed" in html


def _segment_styles(html: str) -> list[str]:
    return [
        attrs["style"] or "" for tag, attrs in _Page(html).tags if tag == "div" and "style" in attrs
    ]


def test_overview_breakdowns_use_value_weights(ledger: Ledger, tmp_project: Path, tmp_path: Path):
    _task(ledger, tmp_project, "Recent work")
    row = replace(
        _project_row(ledger, tmp_path),
        run_spend=0.125,
        scout_spend=0.25,
        triage_spend=0,
        queued=0,
        reported=1,
        dropped=4,
    )

    html = render_progress_overview(ProgressOverview(DAY, SNAPSHOT, [row]))

    assert _segment_styles(html) == [
        f"flex: {weight} 1 0" for weight in (0.5, 1, 0, 0, 0, 0.25, 1, 0)
    ]
    assert "min-width: min(100%, 6.5rem)" in html


def test_overview_renders_empty_day(ledger: Ledger, tmp_path: Path) -> None:
    html = render_progress_overview(build_progress_overview(ledger, tmp_path / "reports", now=NOW))
    assert "0 changes landed in 0 projects." in html
    assert "Nothing needs your attention." in html
    assert "No active projects in scope." in html
    assert "No changes landed on this date." in html
    assert "What went wrong" not in html
    assert html.count('<rect class="z"') == 7
    assert _segment_styles(html) == ["flex: 1 1 0"] * 8
    assert "Friday 18 December 2026: 0 scout, 0 manual" in html
    assert "Thursday 24 December 2026: 0 scout, 0 manual" in html
