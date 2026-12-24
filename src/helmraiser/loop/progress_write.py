"""Publish completed project progress windows as private local pages."""

from __future__ import annotations

import sqlite3
import stat
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from helmraiser.ledger.db import Ledger
from helmraiser.loop.progress import build_progress
from helmraiser.loop.progress_html import ProgressTrendDay, render_progress_html


def _private_dir(path: Path, *, create: bool = False) -> None:
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        if create:
            raise
        return
    if not stat.S_ISDIR(mode) or stat.S_IMODE(mode) != 0o700:
        raise OSError(f"report directory must be a private directory (mode 0700): {path}")


def _write_page(path: Path, html: str) -> None:
    _private_dir(path.parent.parent, create=True)
    _private_dir(path.parent, create=True)
    # The context removes this temporary path on exit, even if publication is interrupted.
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", prefix=".progress-", dir=path.parent, delete_on_close=False
    ) as temp:
        temp.write(html)
        temp.close()
        Path(temp.name).replace(path)


def _weekly_trend(ledger: Ledger, project: Path, monday: datetime) -> list[ProgressTrendDay]:
    rows = []
    for offset in range(7):
        day = monday + timedelta(days=offset)
        end = day + timedelta(days=1)
        data = build_progress(ledger, project, since="24h", now=end.timestamp(), live=False)
        headline = data["headline"]
        queued = headline["drafts_queued_by_hand"]
        reported = headline["drafts_reported"]
        dropped = headline["drafts_dropped"]
        decisions = queued + reported + dropped
        rows.append(
            ProgressTrendDay(
                day=day.date(),
                runs_landed=headline["runs_landed"],
                run_cost_usd=sum(headline["cost_by_source_usd"].values()),
                scout_runs_landed=sum(run["source"] == "scout" for run in data["landed"]),
                drafts_queued_by_hand=queued,
                drafts_reported=reported,
                drafts_dropped=dropped,
                drafts_auto_closed=headline["drafts_auto_closed"],
                share_worth_queueing=queued / decisions if decisions else None,
            )
        )
    return rows


def write_progress_reports(
    ledger: Ledger,
    data_dir: Path,
    *,
    now: float | None = None,
    scope: Callable[[str], bool] | None = None,
) -> list[dict[str, Any]]:
    """Write missing progress pages for projects with recent task updates."""
    now = time.time() if now is None else now
    projects = (
        ledger._get_conn()
        .execute(
            "SELECT DISTINCT project FROM tasks WHERE updated_at BETWEEN ? AND ? ORDER BY project",
            (now - 30 * 86400, now),
        )
        .fetchall()
    )
    midnight = datetime.fromtimestamp(now, UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = (midnight - timedelta(days=1)).date()
    this_monday = midnight - timedelta(days=midnight.weekday())
    previous_monday = this_monday - timedelta(days=7)
    year, week, _ = previous_monday.isocalendar()
    reports = data_dir / "reports"
    results: list[dict[str, Any]] = []
    for (project,) in projects:
        if scope is not None and not scope(project):
            continue
        result: dict[str, Any] = {"project": project, "written": [], "skipped": [], "error": None}
        results.append(result)
        try:
            suffix = sha256(project.encode("utf-8")).hexdigest()[:8]
            directory = reports / f"{Path(project).name}-{suffix}"
            _private_dir(reports)
            _private_dir(directory)
            daily = directory / f"daily-{yesterday.isoformat()}.html"
            weekly = directory / f"weekly-{year}-W{week:02d}.html"
            daily_exists, weekly_exists = daily.exists(), weekly.exists()
            result["skipped"] = [
                str(path)
                for path, exists in ((daily, daily_exists), (weekly, weekly_exists))
                if exists
            ]
            checkout = Path(project)
            if not daily_exists:
                data = build_progress(
                    ledger, checkout, since="24h", now=midnight.timestamp(), live=False
                )
                _write_page(daily, render_progress_html(data))
                result["written"].append(str(daily))
            if not weekly_exists:
                data = build_progress(
                    ledger, checkout, since="7d", now=this_monday.timestamp(), live=False
                )
                trend = _weekly_trend(ledger, checkout, previous_monday)
                _write_page(weekly, render_progress_html(data, trend=trend))
                result["written"].append(str(weekly))
        except (OSError, sqlite3.Error, ValueError, subprocess.SubprocessError) as exc:
            result["error"] = str(exc) or type(exc).__name__
    return results
