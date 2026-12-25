"""Collect a daily overview of the projects in scope."""

from __future__ import annotations

import sqlite3
import stat
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from helmraiser.ledger.db import Ledger
from helmraiser.loop.progress import _source, build_progress, daily_progress_path, progress_projects
from helmraiser.loop.progress_style import LandedDay
from helmraiser.utils.markdown import parse_frontmatter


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
    reported: int
    dropped: int
    needs_you: list[NeedsYou]
    failed_scouts: list[FailedScout]


@dataclass(frozen=True)
class UnavailableProject:
    project: str
    error: str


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
        latest_start: dict[str, float] = {}
        for run in runs:
            task_id, started = run["task_id"], run["started_at"]
            latest_start[task_id] = max(latest_start.get(task_id, started), started)
        for run in runs:
            task_id, run_id = run["task_id"], run["run_id"]
            task = tasks.get(task_id, {})
            title = task.get("title") or task_id
            if approval := ledger.pending_approval(run_id):
                age = _age(now - approval["decided_at"])
                needs_you.append(
                    NeedsYou(f"Run waits for approval: {title}", f"{approval['kind']} · {age}")
                )
            ended = run["ended_at"]
            if (
                run["status"] == "failed"
                and ended is not None
                and start <= ended < end
                and task.get("status") != "queued"
                and latest_start[task_id] == run["started_at"]
            ):
                reason = run["failure_reason"]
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
    scout = sum(run["source"] == "scout" for run in landed)
    return LandedDay(day, scout, len(landed) - scout)


def _project_overview(
    ledger: Ledger, reports: Path, project: str, end: datetime, now: float
) -> ProjectOverview:
    start = end - timedelta(days=1)
    day = start.date()
    daily = build_progress(
        ledger, project, since="24h", now=end.timestamp(), live=False, include_waiting_tasks=True
    )
    days = []
    for offset in range(6, 0, -1):
        trend_end = end - timedelta(days=offset)
        trend = build_progress(
            ledger, project, since="24h", now=trend_end.timestamp(), live=False, trend_only=True
        )
        days.append(_landed_day(day - timedelta(days=offset), trend["landed"]))
    days.append(_landed_day(day, daily["landed"]))
    needs_you, scout_spend, failed_scouts = _collect_ledger_items(
        ledger, project, start=start.timestamp(), end=end.timestamp(), now=now
    )
    for task in daily["waiting_tasks"]:
        detail = task["id"] + (f" · {task['summary']}" if task.get("summary") else "")
        needs_you.append(NeedsYou(f"Task now waits: {task['title']}", detail))
    headline = daily["headline"]
    return ProjectOverview(
        project=project,
        daily_href=_daily_href(reports, project, day),
        days=days,
        landed=daily["landed"],
        run_spend=sum(headline["cost_by_source_usd"].values()),
        scout_spend=scout_spend,
        triage_spend=headline["triage_cost_usd"],
        queued=headline["drafts_queued_by_hand"],
        reported=headline["drafts_reported"],
        dropped=headline["drafts_dropped"],
        needs_you=needs_you,
        failed_scouts=failed_scouts,
    )


def build_progress_overview(
    ledger: Ledger,
    reports: Path,
    *,
    now: float | None = None,
    scope: Callable[[str], bool] | None = None,
) -> ProgressOverview:
    """Collect the prior UTC day's activity and current items needing the owner."""
    now = time.time() if now is None else now
    snapshot = datetime.fromtimestamp(now, UTC)
    end = snapshot.replace(hour=0, minute=0, second=0, microsecond=0)
    day = (end - timedelta(days=1)).date()
    rows: list[ProjectOverview | UnavailableProject] = []
    for project in progress_projects(ledger, now=now, scope=scope):
        try:
            rows.append(_project_overview(ledger, reports, project, end, now))
        except (OSError, sqlite3.Error, ValueError, subprocess.SubprocessError) as exc:
            rows.append(UnavailableProject(project, str(exc) or type(exc).__name__))
    return ProgressOverview(day, snapshot, rows)
