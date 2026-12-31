"""Publish completed progress windows as private local pages."""

from __future__ import annotations

import fcntl
import os
import sqlite3
import stat
import subprocess
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from os import stat_result
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any

from helmraiser.ledger.db import Ledger
from helmraiser.loop.progress import (
    _SCOUT_SOURCES,
    _primary_checkout,
    build_progress,
    daily_progress_path,
    progress_projects,
)
from helmraiser.loop.progress_html import ProgressTrendDay, render_progress_html

if TYPE_CHECKING:
    from helmraiser.loop.structure_change import StructureCache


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


def _write_page(reports: Path, path: Path, html: str) -> None:
    _private_dir(reports, create=True)
    if path.parent != reports:
        _private_dir(path.parent, create=True)
    # The context removes this temporary path on exit, even if publication is interrupted.
    with NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="",
        prefix=".progress-",
        dir=path.parent,
        delete_on_close=False,
    ) as temp:
        temp.write(html)
        temp.close()
        Path(temp.name).replace(path)


def _seven_day_trend(ledger: Ledger, project: str, start: datetime) -> list[ProgressTrendDay]:
    rows = []
    for offset in range(7):
        day = start + timedelta(days=offset)
        end = day + timedelta(days=1)
        data = build_progress(
            ledger, project, since="24h", now=end.timestamp(), live=False, trend_only=True
        )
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
                scout_runs_landed=sum(run["source"] in _SCOUT_SOURCES for run in data["landed"]),
                auto_runs_landed=sum(run["source"] == "auto" for run in data["landed"]),
                drafts_queued_by_hand=queued,
                drafts_reported=reported,
                drafts_dropped=dropped,
                drafts_auto_closed=headline["drafts_auto_closed"],
                share_worth_queueing=queued / decisions if decisions else None,
            )
        )
    return rows


def _write_architecture_page(
    ledger: Ledger, reports: Path, page: Path, repo: Path, *, project: str, now: float
) -> bool:
    from helmraiser.loop.architecture import (
        ArchitectureMapMissing,
        read_architecture,
        with_architecture_activity,
    )

    try:
        data = read_architecture(repo)
    except ArchitectureMapMissing:
        return False

    from helmraiser.loop.architecture_html import render_architecture_html

    data = with_architecture_activity(data, ledger, repo, project_key=project, now=now)
    _write_page(reports, page, render_architecture_html(data, project=repo.name))
    return True


def _page_error(result: dict[str, Any], exc: Exception, *, prefix: str = "") -> None:
    message = prefix + (str(exc) or type(exc).__name__)
    previous = result["error"]
    result["error"] = f"{previous}; {message}" if previous is not None else message


def write_progress_reports(
    ledger: Ledger,
    data_dir: Path,
    *,
    now: float | None = None,
    scope: Callable[[str], bool] | None = None,
    projects: Sequence[str] | None = None,
    structure_cache: StructureCache | None = None,
) -> list[dict[str, Any]]:
    """Publish current architecture and missing progress pages with visible activity.

    Use the already scoped project keys from the publication pass when provided.
    """
    cache = {} if structure_cache is None else structure_cache
    now = time.time() if now is None else now
    if projects is None:
        projects = progress_projects(ledger, now=now, scope=scope)
    midnight = datetime.fromtimestamp(now, UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = (midnight - timedelta(days=1)).date()
    this_monday = midnight - timedelta(days=midnight.weekday())
    previous_monday = this_monday - timedelta(days=7)
    year, week, _ = previous_monday.isocalendar()
    reports = data_dir / "reports"
    results: list[dict[str, Any]] = []
    for project in projects:
        result: dict[str, Any] = {
            "project": project,
            "written": [],
            "skipped": [],
            "quiet": [],
            "error": None,
        }
        results.append(result)
        try:
            daily = daily_progress_path(reports, project, yesterday)
            _private_dir(reports)
            _private_dir(daily.parent)
            weekly = daily.with_name(f"weekly-{year}-W{week:02d}.html")
            daily_exists, weekly_exists = daily.exists(), weekly.exists()
            result["skipped"] = [
                str(path)
                for path, exists in ((daily, daily_exists), (weekly, weekly_exists))
                if exists
            ]
            primary = _primary_checkout(Path(project))
            architecture = daily.with_name("architecture.html")
            try:
                map_present = _write_architecture_page(
                    ledger, reports, architecture, primary, project=project, now=now
                )
            except (OSError, sqlite3.Error, ValueError, subprocess.SubprocessError) as exc:
                _page_error(result, exc, prefix="architecture.html: ")
                map_present = True  # A failed refresh can still link to the previous page.
            else:
                if map_present:
                    result["written"].append(str(architecture))
            has_architecture = False
            if map_present:
                try:
                    has_architecture = stat.S_ISREG(architecture.lstat().st_mode)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    _page_error(result, exc, prefix="architecture.html: ")
            trends: dict[datetime, list[ProgressTrendDay]] = {}
            for path, exists, since, end in (
                (daily, daily_exists, "24h", midnight),
                (weekly, weekly_exists, "7d", this_monday),
            ):
                if exists:
                    continue
                data = build_progress(
                    ledger,
                    project,
                    since=since,
                    now=end.timestamp(),
                    live=False,
                    structure_cache=cache,
                )
                drafts = data["drafts"]
                if not any(
                    (
                        data["landed"],
                        drafts["reported"],
                        drafts["dropped"],
                        drafts["left_for_a_person"],
                        drafts["waiting_for_a_turn"],
                        data["plan"],
                        data["other_commits"],
                    )
                ):
                    result["quiet"].append(str(path))
                    continue
                if end not in trends:
                    trends[end] = _seven_day_trend(ledger, project, end - timedelta(days=7))
                html = render_progress_html(
                    data, trend=trends[end], has_architecture=has_architecture
                )
                _write_page(reports, path, html)
                result["written"].append(str(path))
        except (OSError, sqlite3.Error, ValueError, subprocess.SubprocessError) as exc:
            _page_error(result, exc)
    return results


def _page_stat(path: Path) -> stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"overview page must be a regular file: {path}")
    return info


def _index_source(dated: Path, info: stat_result | None) -> tuple[Path, stat_result | None]:
    """Choose by report date, not write order. None means use the just-rendered HTML."""
    for page in dated.parent.iterdir():
        if page.name <= dated.name or not page.match("overview-????-??-??.html"):
            continue
        try:
            date.fromisoformat(page.stem.removeprefix("overview-"))
        except ValueError:
            continue
        candidate = page.lstat()
        if stat.S_ISREG(candidate.st_mode):
            dated, info = page, candidate
    return dated, info


@contextmanager
def _overview_lock(reports: Path) -> Iterator[None]:
    _private_dir(reports, create=True)
    # Lock the directory itself: all overview dates share one index, and no lock
    # file needs to be created or removed. Closing the fd releases the lock.
    fd = os.open(reports, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise OSError("another overview write is in progress") from exc
        yield
    finally:
        os.close(fd)


def write_progress_overview(
    ledger: Ledger,
    data_dir: Path,
    *,
    now: float | None = None,
    scope: Callable[[str], bool] | None = None,
    projects: Sequence[str] | None = None,
    structure_cache: StructureCache | None = None,
) -> dict[str, Any]:
    """Publish the previous UTC day's overview and index the newest dated page."""
    now = time.time() if now is None else now
    day = datetime.fromtimestamp(now, UTC).date() - timedelta(days=1)
    reports = data_dir / "reports"
    dated = reports / f"overview-{day.isoformat()}.html"
    index = reports / "index.html"
    result: dict[str, Any] = {"project": None, "written": [], "skipped": [], "error": None}
    try:
        with _overview_lock(reports):
            dated_info = _page_stat(dated)
            if dated_info is None:
                from helmraiser.loop.progress_overview import (
                    build_progress_overview,
                    render_progress_overview,
                )

                html = render_progress_overview(
                    build_progress_overview(
                        ledger,
                        reports,
                        now=now,
                        scope=scope,
                        projects=projects,
                        structure_cache=structure_cache,
                    )
                )
                _write_page(reports, dated, html)
                result["written"].append(str(dated))
            else:
                result["skipped"].append(str(dated))

            # A pass for the next UTC day may have acquired the lock first.
            source, source_info = _index_source(dated, dated_info)
            index_info = _page_stat(index)
            if source_info is not None:
                if index_info is not None and index_info.st_mtime_ns >= source_info.st_mtime_ns:
                    result["skipped"].append(str(index))
                    return result
                with source.open(encoding="utf-8", newline="") as saved:
                    html = saved.read()
            _write_page(reports, index, html)
            result["written"].append(str(index))
    except (OSError, sqlite3.Error, ValueError, subprocess.SubprocessError) as exc:
        result["error"] = str(exc) or type(exc).__name__
    return result
