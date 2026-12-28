"""Collect and render a daily overview of the projects in scope."""

from __future__ import annotations

import math
import sqlite3
import stat
import subprocess
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from helmraiser.ledger.db import Ledger
from helmraiser.loop import blinding
from helmraiser.loop.progress import (
    _SCOUT_SOURCES,
    _source,
    build_progress,
    daily_progress_path,
    drafts_without_landings,
    progress_projects,
)
from helmraiser.loop.progress_style import (
    LandedDay,
    _text,
    day_bars,
    document,
    full_date,
    landed_item,
)
from helmraiser.utils.markdown import parse_frontmatter

if TYPE_CHECKING:
    from helmraiser.loop.structure_change import StructureCache


@dataclass(frozen=True)
class NeedsYou:
    title: str
    detail: str


@dataclass(frozen=True)
class FailedScout:
    lens: str
    ended_at: datetime
    error: str | None


@dataclass(frozen=True)
class ProjectOverview:
    project: str
    daily_href: str | None
    days: list[LandedDay]
    landed: list[dict[str, Any]]
    run_spend: float
    scout_spend: float
    triage_spend: float
    queued: int
    queued_automatically: int
    reported: int
    dropped: int
    needs_you: list[NeedsYou]
    failed_scouts: list[FailedScout]
    reported_also_landed: int = 0
    dropped_also_landed: int = 0


@dataclass(frozen=True)
class UnavailableProject:
    project: str
    error: str
    daily_href: str | None = None
    needs_you: list[NeedsYou] = field(default_factory=list)
    failed_scouts: list[FailedScout] = field(default_factory=list)


@dataclass(frozen=True)
class ProgressOverview:
    day: date
    snapshot: datetime
    projects: list[ProjectOverview | UnavailableProject]


def _age(seconds: float) -> str:
    unit, period = "minute", 60
    if seconds >= 86400:
        unit, period = "day", 86400
    elif seconds >= 3600:
        unit, period = "hour", 3600
    count = max(0, int(seconds // period))
    return f"{count} {unit}{'' if count == 1 else 's'}"


def _collect_ledger_items(
    ledger: Ledger, project: str, *, start: float, end: float, now: float
) -> tuple[list[NeedsYou], float, list[FailedScout]]:
    needs_you: list[NeedsYou] = []
    failed_scouts: list[FailedScout] = []
    scout_spend = 0.0
    with ledger.read_snapshot():
        tasks = {task["task_id"]: task for task in ledger.list_tasks(project=project)}
        runs = ledger.list_runs(project=project)
        # Later IDs replace earlier pending rows, matching Ledger.pending_approval.
        approvals = {
            row["run_id"]: row
            for row in ledger._get_conn().execute(
                "SELECT a.run_id, a.kind, a.decided_at FROM approvals AS a "
                "JOIN runs AS r ON r.run_id = a.run_id "
                "WHERE r.project = ? AND a.decision = 'pending' ORDER BY a.id",
                (project,),
            )
        }
        latest_start: dict[str, float] = {}
        for run in runs:
            task_id, started = run["task_id"], run["started_at"]
            latest_start[task_id] = max(latest_start.get(task_id, started), started)
        for run in runs:
            task_id, run_id = run["task_id"], run["run_id"]
            task = tasks.get(task_id, {})
            title = task.get("title") or task_id
            if approval := approvals.get(run_id):
                age = _age(now - approval["decided_at"])
                needs_you.append(
                    NeedsYou(f"Run waits for approval: {title}", f"{approval['kind']} · {age}")
                )
            ended = run["ended_at"]
            if (
                run["status"] == "failed"
                and ended is not None
                and start <= ended < end
                and task.get("status") not in {"queued", "landed"}
                and latest_start[task_id] == run["started_at"]
            ):
                reason = blinding.failure_reason(ledger, run)
                detail = f"Run {run_id}" + (f" · {reason}" if reason else "")
                needs_you.append(NeedsYou(f"Run failed: {title}", detail))

        ages = [
            now - task["created_at"]
            for task in tasks.values()
            if task["status"] == "draft"
            and now - task["created_at"] > 48 * 3600
            and _source(parse_frontmatter(task["snapshot"])["frontmatter"]) == "scout"
        ]
        if ages:
            label = "draft" if len(ages) == 1 else "drafts"
            needs_you.append(
                NeedsYou(f"{len(ages)} unreviewed scout {label}", f"Oldest: {_age(max(ages))}")
            )

        for scout in ledger.list_scouts(project):
            if scout["outcome"] != "running" and start <= scout["started_at"] < end:
                scout_spend += float(scout["cost_usd"] or 0.0)
            ended = scout["ended_at"]
            if scout["outcome"] == "failed" and ended is not None and start <= ended < end:
                failed_scouts.append(
                    FailedScout(scout["lens"], datetime.fromtimestamp(ended, UTC), scout["error"])
                )
    return needs_you, scout_spend, failed_scouts


def _daily_href(reports: Path, project: str, day: date) -> str | None:
    daily = daily_progress_path(reports, project, day)
    try:
        for directory in (reports, daily.parent):
            mode = directory.lstat().st_mode
            if not stat.S_ISDIR(mode) or stat.S_IMODE(mode) != 0o700:
                return None
        if stat.S_ISREG(daily.lstat().st_mode):
            return quote(daily.relative_to(reports).as_posix(), safe="/")
    except OSError:
        pass
    return None


def _landed_day(day: date, landed: list[dict[str, Any]]) -> LandedDay:
    scout = sum(run["source"] in _SCOUT_SOURCES for run in landed)
    return LandedDay(day, scout, len(landed) - scout)


def _project_overview(
    ledger: Ledger,
    project: str,
    end: datetime,
    now: float,
    daily_href: str | None,
    *,
    structure_cache: StructureCache,
) -> ProjectOverview | UnavailableProject:
    start = end - timedelta(days=1)
    day = start.date()
    needs_you: list[NeedsYou] = []
    failed_scouts: list[FailedScout] = []
    try:
        # Release the ledger snapshot before reading Git. Keep ledger alerts and
        # scout failures if the checkout or committed plan cannot be read.
        needs_you, scout_spend, failed_scouts = _collect_ledger_items(
            ledger, project, start=start.timestamp(), end=end.timestamp(), now=now
        )
        daily = build_progress(
            ledger,
            project,
            since="24h",
            now=end.timestamp(),
            live=False,
            include_waiting_tasks=True,
            structure_cache=structure_cache,
        )
        days = []
        for offset in range(6, 0, -1):
            trend_end = end - timedelta(days=offset)
            trend = build_progress(
                ledger, project, since="24h", now=trend_end.timestamp(), live=False, trend_only=True
            )
            days.append(_landed_day(day - timedelta(days=offset), trend["landed"]))
        days.append(_landed_day(day, daily["landed"]))
    except (OSError, sqlite3.Error, ValueError, subprocess.SubprocessError) as exc:
        return UnavailableProject(
            project=project,
            error=str(exc) or type(exc).__name__,
            daily_href=daily_href,
            needs_you=needs_you,
            failed_scouts=failed_scouts,
        )
    for task in daily["waiting_tasks"]:
        detail = task["id"] + (f" · {task['summary']}" if task.get("summary") else "")
        needs_you.append(NeedsYou(f"Task now waits: {task['title']}", detail))
    headline = daily["headline"]
    drafts = drafts_without_landings(daily)
    return ProjectOverview(
        project=project,
        daily_href=daily_href,
        days=days,
        landed=daily["landed"],
        run_spend=sum(headline["cost_by_source_usd"].values()),
        scout_spend=scout_spend,
        triage_spend=headline["triage_cost_usd"],
        queued=headline["drafts_queued_by_hand"],
        queued_automatically=headline["drafts_queued_automatically"],
        reported=headline["drafts_reported"],
        dropped=headline["drafts_dropped"],
        needs_you=needs_you,
        failed_scouts=failed_scouts,
        reported_also_landed=headline["drafts_reported"] - len(drafts["reported"]),
        dropped_also_landed=headline["drafts_dropped"]
        - sum(not draft["auto_closed"] for draft in drafts["dropped"]),
    )


def build_progress_overview(
    ledger: Ledger,
    reports: Path,
    *,
    now: float | None = None,
    scope: Callable[[str], bool] | None = None,
    projects: Sequence[str] | None = None,
    structure_cache: StructureCache | None = None,
) -> ProgressOverview:
    """Collect the prior UTC day's activity and current items needing the owner.

    Use the already scoped project keys from the publication pass when provided.
    """
    now = time.time() if now is None else now
    snapshot = datetime.fromtimestamp(now, UTC)
    end = snapshot.replace(hour=0, minute=0, second=0, microsecond=0)
    day = (end - timedelta(days=1)).date()
    if projects is None:
        projects = progress_projects(ledger, now=now, scope=scope)
    cache = {} if structure_cache is None else structure_cache
    rows = [
        _project_overview(
            ledger, project, end, now, _daily_href(reports, project, day), structure_cache=cache
        )
        for project in projects
    ]
    return ProgressOverview(day, snapshot, rows)


def _project_name(project: str) -> str:
    return _text(Path(project).name or project)


def _count(count: int, singular: str) -> str:
    return f"{count} {singular}{'' if count == 1 else 's'}"


def _headline(
    day: date, projects: list[ProjectOverview], attention_count: int, total_spend: float
) -> str:
    scout: Counter[date] = Counter()
    manual: Counter[date] = Counter()
    for project in projects:
        for row in project.days:
            scout[row.day] += row.scout
            manual[row.day] += row.manual
    dates = [day - timedelta(days=offset) for offset in range(6, -1, -1)]
    chart = day_bars([LandedDay(date, scout[date], manual[date]) for date in dates])
    landed = [run for project in projects for run in project.landed]
    automatic = sum(run["source"] == "auto" for run in landed)
    started_automatically = f" ({automatic} started automatically)" if automatic else ""
    no_fix = sum(run["review_rounds"] == 0 for run in landed)
    project_count = sum(bool(project.landed) for project in projects)
    attention = "item needs" if attention_count == 1 else "items need"
    return f"""<header class="band top"><div class="in hero"><div>
<p class="date">{_text(full_date(day))}</p>
<h1>{_count(len(landed), 'change')} landed in {_count(project_count, 'project')}.
{attention_count} {attention} you.</h1>
<dl class="nums"><div><dt>found by scouts</dt><dd>{scout[day]}{started_automatically}</dd></div>
<div><dt>needed no review fix</dt><dd>{no_fix} of {len(landed)}</dd></div>
<div><dt>total spend</dt><dd>${total_spend:.2f}</dd></div></dl></div>
<div>{chart}<p class="key"><i class="s" aria-hidden="true"></i>Scout
<i class="m" aria-hidden="true"></i>Manual</p></div></div></header>"""


def _needs_you(items: list[tuple[str, NeedsYou]], unchecked: list[UnavailableProject]) -> str:
    rows = "".join(
        f'<li><b title="{_text(project)}">{_project_name(project)}: {_text(item.title)}</b>'
        f"{_text(item.detail)}</li>"
        for project, item in items
    )
    if not rows and not unchecked:
        return "<p>Nothing needs your attention.</p>"
    notice = ""
    if unchecked:
        names = ", ".join(_project_name(project.project) for project in unchecked)
        notice = f"<p>Could not be fully checked: {names}.</p>"
    return (f"<ul>{rows}</ul>" if rows else "") + notice


def _by_project(projects: list[ProjectOverview | UnavailableProject]) -> str:
    if not projects:
        return "<p>No active projects in scope.</p>"
    rows = [
        '<div class="proj head" aria-hidden="true"><span>Project</span><span>Last 7 days</span>'
        "<span>That day</span><span>Run spend</span></div>"
    ]
    if any(isinstance(project, UnavailableProject) for project in projects):
        rows.append('<p class="mute">Totals exclude projects with unavailable data.</p>')
    for project in projects:
        name = f'<strong title="{_text(project.project)}">{_project_name(project.project)}</strong>'
        if isinstance(project, UnavailableProject):
            content = f'{name}<span class="error">Data unavailable: {_text(project.error)}</span>'
        else:
            reported = project.reported - project.reported_also_landed
            dropped = project.dropped - project.dropped_also_landed
            content = (
                f"{name}<span>{day_bars(project.days, compact=True)}</span>"
                f"<span><b>{_count(len(project.landed), 'change')} landed</b><br>"
                f'<span class="mute">{reported} reported, {dropped} dropped</span></span>'
                f'<span aria-label="Run spend: ${project.run_spend:.2f}">${project.run_spend:.2f}</span>'
            )
        if project.daily_href is None:
            rows.append(f'<div class="proj">{content}</div>')
        else:
            rows.append(f'<a class="proj" href="{_text(project.daily_href)}">{content}</a>')
    return "\n".join(rows)


def _landed(projects: list[ProjectOverview]) -> str:
    groups = [
        f'<h3 title="{_text(project.project)}">{_project_name(project.project)}</h3>'
        + "\n".join(landed_item(run, pictures=False) for run in project.landed)
        for project in projects
        if project.landed
    ]
    if not groups:
        return "<p>No changes landed on this date.</p>"
    return '<p class="mute">Open a line for the reason, size and pull request.</p>' + "\n".join(
        groups
    )


def _scout_failures(projects: list[ProjectOverview | UnavailableProject]) -> str:
    rows = []
    for project in projects:
        for scout in project.failed_scouts:
            ended = f"{full_date(scout.ended_at)}, {scout.ended_at:%H:%M} UTC"
            error = f" — {_text(scout.error)}" if scout.error else ""
            rows.append(
                f'<li title="{_text(project.project)}">{_project_name(project.project)}: '
                f"{_text(scout.lens)} scout failed at {_text(ended)}{error}</li>"
            )
    return f'<ul class="list">{"".join(rows)}</ul>' if rows else ""


def _breakdown(segments: Sequence[tuple[str, int | float]], *, money: bool = False) -> str:
    weights = [max(value, 0) if math.isfinite(value) else 0 for _, value in segments]
    peak = max(weights)
    cells = []
    for (label, value), weight in zip(segments, weights, strict=True):
        # Preserve the ratios even for sub-dollar totals. For all zeroes, use equal widths.
        grow = weight / peak if peak else 1
        figure = f"${value:.2f}" if money else str(value)
        cells.append(f'<div style="flex: {grow:g} 1 0"><b>{_text(figure)}</b>{_text(label)}</div>')
    return f'<div class="stack">{"".join(cells)}</div>'


def render_progress_overview(data: ProgressOverview) -> str:
    """Render the collected overview without reading the ledger or filesystem."""
    projects = [row for row in data.projects if isinstance(row, ProjectOverview)]
    unchecked = [row for row in data.projects if isinstance(row, UnavailableProject)]
    items = [(row.project, item) for row in data.projects for item in row.needs_you]
    runs = sum(project.run_spend for project in projects)
    scouts = sum(project.scout_spend for project in projects)
    triage = sum(project.triage_spend for project in projects)
    spend = _breakdown(
        [("Run spend", runs), ("Scouts", scouts), ("Draft triage", triage)], money=True
    )
    drafts = _breakdown(
        [
            ("Queued by hand", sum(project.queued for project in projects)),
            ("Queued automatically", sum(project.queued_automatically for project in projects)),
            ("Reported", sum(project.reported for project in projects)),
            ("Dropped", sum(project.dropped for project in projects)),
        ]
    )
    failed = _scout_failures(data.projects)
    failure_section = (
        f'<section class="band soft"><div class="in"><h2>What went wrong</h2>{failed}</div></section>'
        if failed
        else ""
    )
    return document(
        f"Helmraiser daily overview — {full_date(data.day)}",
        f"""<main>
{_headline(data.day, projects, len(items), runs + scouts + triage)}
<section class="band call"><div class="in"><h2>Needs you</h2>{_needs_you(items, unchecked)}</div></section>
<section class="band"><div class="in"><h2>By project</h2>{_by_project(data.projects)}</div></section>
<div class="band soft"><div class="in two">
<section><h2>Where the money went</h2>{spend}</section>
<section><h2>What happened to the drafts</h2>{drafts}</section>
</div></div>
<section class="band"><div class="in"><h2>What landed</h2>{_landed(projects)}</div></section>
{failure_section}
</main>
<footer class="band"><p class="in note">Snapshot taken {_text(full_date(data.snapshot))},
{data.snapshot:%H:%M} UTC.</p></footer>""",
    )
