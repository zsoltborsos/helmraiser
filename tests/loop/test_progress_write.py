import fcntl
import json
import os
import sqlite3
import stat
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

from helmraiser.cli.commands import WorkerTerminated
from helmraiser.ledger.db import Ledger
from helmraiser.loop import progress, progress_overview, progress_write, structure_change
from helmraiser.loop.progress_write import write_progress_overview, write_progress_reports
from tests.loop.test_architecture import PART, _commit_map, _put
from tests.loop.test_progress import (
    _append_event_at,
    _commit_at,
    _git,
    _record_scout_decisions,
    _seed_run,
    _seed_scout_result_path,
    _seed_task,
)

MONDAY = datetime(2021, 1, 4, tzinfo=UTC)
NOW = (MONDAY + timedelta(hours=12)).timestamp()
RECENT_CUTOFF = NOW - 30 * 86400


def _seed_project(
    ledger: Ledger, project: Path, slug: str, *, updated_at: float = NOW, source: str = "manual"
) -> str:
    task_id = _seed_task(ledger, project, slug, created_at=RECENT_CUTOFF - 86400, source=source)
    with ledger._write() as conn:
        conn.execute("UPDATE tasks SET updated_at = ? WHERE task_id = ?", (updated_at, task_id))
    return task_id


def _daily(data_dir: Path, project: Path) -> Path:
    suffix = sha256(str(project).encode("utf-8")).hexdigest()[:8]
    return data_dir / "reports" / f"{project.name}-{suffix}" / "daily-2021-01-03.html"


def test_write_daily_pages(
    ledger: Ledger,
    data_dir: Path,
    tmp_path: Path,
    tmp_project: Path,
    git_init: Callable[[Path], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sibling = tmp_path / "another" / tmp_project.name
    sibling.mkdir(parents=True)
    git_init(sibling)
    for project in (sibling, tmp_project):
        _commit_at(project, "Work in both windows", MONDAY.timestamp() - 60, amend=True)
    _seed_project(ledger, tmp_project, "one", updated_at=RECENT_CUTOFF)
    _seed_project(ledger, tmp_project, "two")
    _seed_project(ledger, sibling, "sibling")
    _seed_project(ledger, tmp_path / "inactive", "inactive", updated_at=RECENT_CUTOFF - 1)
    _seed_project(ledger, tmp_path / "future", "future", updated_at=NOW + 1)
    excluded = tmp_path / "excluded"
    _seed_project(ledger, excluded, "excluded")

    def scope(project: str) -> bool:
        return project != str(excluded)

    original_mode = data_dir.stat().st_mode
    projects = sorted([sibling, tmp_project])
    paths = [_daily(data_dir, project) for project in projects]
    assert paths[0].parent != paths[1].parent
    pages = [(daily, daily.with_name("weekly-2020-W53.html")) for daily in paths]
    assert write_progress_reports(ledger, data_dir, now=NOW, scope=scope) == [
        {
            "project": str(project),
            "written": [str(p) for p in pair],
            "skipped": [],
            "quiet": [],
            "error": None,
        }
        for project, pair in zip(projects, pages, strict=True)
    ]
    for project, path in zip(projects, paths, strict=True):
        html = path.read_text(encoding="utf-8")
        assert html.startswith("<!doctype html>")
        assert str(project) in html
        assert "24h: 2021-01-03 00:00 to 2021-01-04 00:00 (UTC)" in html
        assert "in flight" not in html.lower()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE((data_dir / "reports").stat().st_mode) == 0o700
    assert data_dir.stat().st_mode == original_mode
    all_pages = {path for pair in pages for path in pair}
    assert set((data_dir / "reports").rglob("*.html")) == all_pages
    original_pages = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in all_pages}

    def no_build(*args: object, **kwargs: object) -> None:
        pytest.fail("must skip existing pages before building")

    monkeypatch.setattr(progress_write, "build_progress", no_build)
    assert write_progress_reports(ledger, data_dir, now=NOW, scope=scope) == [
        {
            "project": str(project),
            "written": [],
            "skipped": [str(p) for p in pair],
            "quiet": [],
            "error": None,
        }
        for project, pair in zip(projects, pages, strict=True)
    ]
    assert {
        path: (path.read_bytes(), path.stat().st_mtime_ns) for path in all_pages
    } == original_pages


def test_writer_uses_explicit_projects_without_discovery(
    ledger: Ledger,
    data_dir: Path,
    tmp_path: Path,
    tmp_project: Path,
    git_init: Callable[[Path], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sibling = tmp_path / "z-project"
    sibling.mkdir()
    git_init(sibling)
    selected = (sibling, tmp_project)
    for project in selected:
        _commit_at(project, "Work in both windows", MONDAY.timestamp() - 60, amend=True)

    def no_discovery(*args: object, **kwargs: object) -> None:
        pytest.fail("explicit projects must bypass discovery")

    monkeypatch.setattr(progress_write, "progress_projects", no_discovery)
    assert write_progress_reports(ledger, data_dir, now=NOW, projects=[]) == []
    assert not (data_dir / "reports").exists()

    results = write_progress_reports(
        ledger, data_dir, now=NOW, projects=tuple(map(str, selected)), scope=lambda _: False
    )
    assert [entry["project"] for entry in results] == list(map(str, selected))
    for project, entry in zip(selected, results, strict=True):
        daily = _daily(data_dir, project)
        weekly = daily.with_name("weekly-2020-W53.html")
        assert entry["error"] is None and entry["written"] == [str(daily), str(weekly)]
        assert daily.is_file() and weekly.is_file()


def test_writer_replaces_architecture_and_links_new_progress_pages(
    ledger: Ledger, data_dir: Path, tmp_project: Path, tmp_path: Path
) -> None:
    registered = tmp_path / "registered"
    registered.symlink_to(tmp_project, target_is_directory=True)
    task = _seed_project(ledger, registered, "work")
    base = _git(tmp_project, "rev-parse", "HEAD")
    _commit_map(tmp_project, PART, {"src/pkg/a.py": "pass\n"})
    head = _commit_at(tmp_project, "Map and Python file", MONDAY.timestamp() - 60, amend=True)
    (tmp_project / "README.md").write_text("Independent change in the completed windows\n")
    published = _commit_at(tmp_project, "Independent progress", MONDAY.timestamp() - 30)
    _seed_run(ledger, registered, "run", task, base_commit=base, head_commit=head, ended_at=NOW - 1)
    daily = _daily(data_dir, registered)
    weekly = daily.with_name("weekly-2020-W53.html")
    page = daily.with_name("architecture.html")
    [first] = write_progress_reports(ledger, data_dir, now=NOW)
    assert first == {
        "project": str(registered),
        "written": [str(page), str(daily), str(weekly)],
        "skipped": [],
        "quiet": [],
        "error": None,
    }
    link = '<a href="architecture.html">Architecture map</a>'
    original_pages = {
        path: (path.read_bytes(), path.stat().st_mtime_ns) for path in (daily, weekly)
    }
    assert all(link.encode() in html for html, _ in original_pages.values())
    first_html = page.read_text(encoding="utf-8")
    assert "First part" in first_html and published in first_html
    assert "1 landed run in 7 days" in first_html

    changed = _commit_map(tmp_project, PART.replace("First", "Renamed"))
    [second] = write_progress_reports(ledger, data_dir, now=NOW)
    assert second == {
        "project": str(registered),
        "written": [str(page)],
        "skipped": [str(daily), str(weekly)],
        "quiet": [],
        "error": None,
    }
    current = page.read_text(encoding="utf-8")
    assert "Renamed part" in current and "First part" not in current and changed in current
    assert original_pages == {
        path: (path.read_bytes(), path.stat().st_mtime_ns) for path in (daily, weekly)
    }

    _git(tmp_project, "rm", "docs/architecture/map.toml")
    next_monday = MONDAY + timedelta(days=7)
    _commit_at(tmp_project, "Remove the map", next_monday.timestamp() - 30)
    [removed] = write_progress_reports(ledger, data_dir, now=NOW)
    assert removed == {**second, "written": []}
    assert page.read_text(encoding="utf-8") == current

    new_daily = daily.with_name("daily-2021-01-10.html")
    new_weekly = daily.with_name("weekly-2021-W01.html")
    [following] = write_progress_reports(ledger, data_dir, now=NOW + 7 * 86400)
    assert following == {
        "project": str(registered),
        "written": [str(new_daily), str(new_weekly)],
        "skipped": [],
        "quiet": [],
        "error": None,
    }
    assert all(link not in path.read_text(encoding="utf-8") for path in (new_daily, new_weekly))
    assert page.read_text(encoding="utf-8") == current
    assert f"<title>{tmp_project.name} architecture</title>" in first_html
    assert original_pages == {
        path: (path.read_bytes(), path.stat().st_mtime_ns) for path in (daily, weekly)
    }


def test_writer_publishes_architecture_on_a_quiet_day(
    ledger: Ledger, data_dir: Path, tmp_project: Path
) -> None:
    _seed_project(ledger, tmp_project, "work")
    old = NOW - 10 * 86400
    _commit_at(tmp_project, "Old initial commit", old, amend=True)
    _commit_map(tmp_project, PART, {"src/pkg/a.py": "pass\n"})
    head = _commit_at(tmp_project, "Old map commit", old, amend=True)
    daily = _daily(data_dir, tmp_project)
    page = daily.with_name("architecture.html")
    assert write_progress_reports(ledger, data_dir, now=NOW) == [
        {
            "project": str(tmp_project),
            "written": [str(page)],
            "skipped": [],
            "quiet": [str(daily), str(daily.with_name("weekly-2020-W53.html"))],
            "error": None,
        }
    ]
    assert set(page.parent.iterdir()) == {page}
    assert head in page.read_text(encoding="utf-8")
    assert stat.S_IMODE(page.stat().st_mode) == 0o600
    assert stat.S_IMODE(page.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(page.parent.parent.stat().st_mode) == 0o700


@pytest.mark.parametrize("progress_fails", [False, True])
def test_architecture_error_does_not_stop_progress_pages(
    ledger: Ledger,
    data_dir: Path,
    tmp_project: Path,
    tmp_path: Path,
    git_init,
    monkeypatch,
    progress_fails: bool,
) -> None:
    later = tmp_path / "z-later"
    later.mkdir()
    git_init(later)
    for project in (tmp_project, later):
        _seed_project(ledger, project, "work")
        _commit_map(project, PART, {"src/pkg/a.py": "pass\n"})
        _commit_at(project, "Work in both windows", MONDAY.timestamp() - 60, amend=True)
    daily = _daily(data_dir, tmp_project)
    page = daily.with_name("architecture.html")
    page.parent.parent.mkdir(mode=0o700)
    page.parent.mkdir(mode=0o700)
    page.write_text("previous map", encoding="utf-8")
    replace = Path.replace

    def fail_replacement(src: Path, dest: Path) -> Path:
        if dest == page:
            assert src.read_text(encoding="utf-8").startswith("<!doctype html>")
            raise OSError("cannot replace map")
        if progress_fails and dest == daily:
            raise OSError("cannot replace daily page")
        return replace(src, dest)

    monkeypatch.setattr(Path, "replace", fail_replacement)
    first, following = write_progress_reports(ledger, data_dir, now=NOW)
    assert first["project"] == str(tmp_project)
    expected = "architecture.html: cannot replace map"
    if progress_fails:
        assert first["error"] == expected + "; cannot replace daily page"
        assert first["written"] == []
    else:
        assert first["error"] == expected
        weekly = daily.with_name("weekly-2020-W53.html")
        assert first["written"] == [str(daily), str(weekly)]
        for path in (daily, weekly):
            assert 'href="architecture.html"' in path.read_text(encoding="utf-8")
    assert page.read_text(encoding="utf-8") == "previous map"
    assert list(page.parent.glob(".progress-*")) == []
    assert following["project"] == str(later) and following["error"] is None
    assert [Path(path).name for path in following["written"]] == [
        "architecture.html",
        "daily-2021-01-03.html",
        "weekly-2020-W53.html",
    ]


def test_writer_does_not_link_a_symlink_as_architecture(
    ledger: Ledger, data_dir: Path, tmp_project: Path, monkeypatch
) -> None:
    _seed_project(ledger, tmp_project, "work")
    _commit_map(tmp_project, PART, {"src/pkg/a.py": "pass\n"})
    _commit_at(tmp_project, "Work in both windows", MONDAY.timestamp() - 60, amend=True)
    daily = _daily(data_dir, tmp_project)
    page = daily.with_name("architecture.html")
    page.parent.parent.mkdir(mode=0o700)
    page.parent.mkdir(mode=0o700)
    page.symlink_to(tmp_project / "README.md")
    replace = Path.replace

    def fail_replacement(src: Path, dest: Path) -> Path:
        if dest == page:
            raise OSError("cannot replace map")
        return replace(src, dest)

    monkeypatch.setattr(Path, "replace", fail_replacement)
    [entry] = write_progress_reports(ledger, data_dir, now=NOW)
    assert entry["error"] == "architecture.html: cannot replace map"
    weekly = daily.with_name("weekly-2020-W53.html")
    assert entry["written"] == [str(daily), str(weekly)]
    for path in (daily, weekly):
        assert 'href="architecture.html"' not in path.read_text(encoding="utf-8")
    assert page.is_symlink()


def test_writer_uses_stored_symlink_key_for_ledger_activity(
    ledger: Ledger, data_dir: Path, tmp_project: Path, tmp_path: Path
) -> None:
    registered = tmp_path / "registered"
    registered.symlink_to(tmp_project, target_is_directory=True)
    landed_at = MONDAY.timestamp() - 60
    _commit_at(tmp_project, "Git activity in the primary checkout", landed_at, amend=True)
    selected = _seed_project(ledger, registered, "registered-work")
    excluded = _seed_project(ledger, tmp_project, "other-project-work")
    _seed_run(ledger, registered, "selected-run", selected, ended_at=landed_at, cost_usd=1.5)
    _seed_run(ledger, tmp_project, "excluded-run", excluded, ended_at=landed_at, cost_usd=7.0)

    [entry] = write_progress_reports(
        ledger, data_dir, now=NOW, scope=lambda project: project == str(registered)
    )

    daily = _daily(data_dir, registered)
    weekly = daily.with_name("weekly-2020-W53.html")
    assert entry == {
        "project": str(registered),
        "written": [str(daily), str(weekly)],
        "skipped": [],
        "quiet": [],
        "error": None,
    }
    for path in (daily, weekly):
        page = path.read_text(encoding="utf-8")
        assert f'<p class="note">{registered}</p>' in page
        assert "registered-work" in page
        assert "other-project-work" not in page
        assert "Git activity in the primary checkout" in page
    assert "<td>2021-01-03</td><td>1</td><td>$1.5000</td>" in weekly.read_text(encoding="utf-8")
    assert not _daily(data_dir, tmp_project).parent.exists()


def test_project_errors_do_not_stop_writes(
    ledger: Ledger,
    data_dir: Path,
    tmp_path: Path,
    tmp_project: Path,
    git_init: Callable[[Path], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing = tmp_path / "a-missing"
    broken = tmp_path / "b-ledger"
    broken.mkdir()
    git_init(broken)
    for project in (missing, broken, tmp_project):
        _seed_project(ledger, project, "work")
    _commit_at(tmp_project, "Work in both windows", MONDAY.timestamp() - 60, amend=True)
    real_list_tasks = ledger.list_tasks

    def list_tasks(*, project: str) -> list[dict[str, Any]]:
        if project == str(broken):
            raise sqlite3.OperationalError("cannot read project tasks")
        return real_list_tasks(project=project)

    monkeypatch.setattr(ledger, "list_tasks", list_tasks)
    absent, unreadable, healthy = write_progress_reports(ledger, data_dir, now=NOW)
    assert absent == {
        "project": str(missing),
        "written": [],
        "skipped": [],
        "quiet": [],
        "error": f"cannot use the primary Git checkout for {missing}",
    }
    assert unreadable == {
        "project": str(broken),
        "written": [],
        "skipped": [],
        "quiet": [],
        "error": "cannot read project tasks",
    }
    assert healthy == {
        "project": str(tmp_project),
        "written": [
            str(_daily(data_dir, tmp_project)),
            str(_daily(data_dir, tmp_project).with_name("weekly-2020-W53.html")),
        ],
        "skipped": [],
        "quiet": [],
        "error": None,
    }


@pytest.mark.parametrize("timeout", [False, True])
def test_branch_probe_failure_does_not_publish_incomplete_reports(
    ledger: Ledger,
    data_dir: Path,
    tmp_project: Path,
    monkeypatch: pytest.MonkeyPatch,
    timeout: bool,
) -> None:
    _seed_project(ledger, tmp_project, "work")
    _commit_at(
        tmp_project, "Other commit that must not disappear", MONDAY.timestamp() - 60, amend=True
    )
    real_run = subprocess.run

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if argv == ["git", "symbolic-ref", "--quiet", "HEAD"]:
            if timeout:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            raise subprocess.CalledProcessError(128, argv, stderr=b"fatal: cannot read HEAD")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    [entry] = write_progress_reports(ledger, data_dir, now=NOW)

    assert entry["project"] == str(tmp_project)
    assert entry["written"] == entry["skipped"] == entry["quiet"] == []
    assert "git symbolic-ref HEAD" in entry["error"]
    assert str(tmp_project) in entry["error"]
    assert not (data_dir / "reports").exists()
    assert (
        progress.build_progress(ledger, tmp_project, now=MONDAY.timestamp())["other_commits"] == []
    )

    monkeypatch.setattr(subprocess, "run", real_run)
    [retried] = write_progress_reports(ledger, data_dir, now=NOW)
    assert retried["error"] is None and len(retried["written"]) == 2
    assert "Other commit that must not disappear" in _daily(data_dir, tmp_project).read_text()


@pytest.mark.parametrize("interrupt", [False, True])
def test_failed_publication_cleans_its_temporary_file(
    ledger: Ledger,
    data_dir: Path,
    tmp_project: Path,
    tmp_path: Path,
    git_init: Callable[[Path], None],
    monkeypatch: pytest.MonkeyPatch,
    interrupt: bool,
) -> None:
    later = tmp_path / "z-later"
    later.mkdir()
    git_init(later)
    for project in (tmp_project, later):
        _commit_at(project, "Work in both windows", MONDAY.timestamp() - 60, amend=True)
    _seed_project(ledger, tmp_project, "first")
    _seed_project(ledger, later, "second")
    daily = _daily(data_dir, tmp_project)
    staged: list[Path] = []
    real_replace = Path.replace

    def replace(src: Path, dest: Path) -> Path:
        if dest != daily:
            return real_replace(src, dest)
        staged.append(src)
        assert src.parent == dest.parent
        assert stat.S_IMODE(src.stat().st_mode) == 0o600
        html = src.read_text(encoding="utf-8")
        assert html.startswith("<!doctype html>") and html.endswith("</html>")
        assert not dest.exists()
        if interrupt:
            raise WorkerTerminated()
        raise OSError("rename failed")

    monkeypatch.setattr(Path, "replace", replace)
    if interrupt:
        with pytest.raises(WorkerTerminated):
            write_progress_reports(ledger, data_dir, now=NOW)
        assert not _daily(data_dir, later).parent.exists()
    else:
        first, second = write_progress_reports(ledger, data_dir, now=NOW)
        assert first["error"] == "rename failed"
        assert first["written"] == []
        assert second["error"] is None
        assert _daily(data_dir, later).is_file()
    assert len(staged) == 1 and not staged[0].exists()
    assert not daily.exists()


@pytest.mark.parametrize("symlink", [False, True])
def test_writer_refuses_unsafe_report_directory(
    ledger: Ledger, data_dir: Path, tmp_project: Path, symlink: bool
) -> None:
    _seed_project(ledger, tmp_project, "work")
    reports = data_dir / "reports"
    if symlink:
        reports.symlink_to(tmp_project, target_is_directory=True)
    else:
        reports.mkdir()
        reports.chmod(0o755)
    mode = reports.lstat().st_mode

    [result] = write_progress_reports(ledger, data_dir, now=NOW)

    assert "must be a private directory (mode 0700)" in result["error"]
    assert result["written"] == []
    assert reports.lstat().st_mode == mode
    assert not list(reports.glob("*/*.html"))

    overview = write_progress_overview(ledger, data_dir, now=NOW)
    assert overview["error"] == result["error"]
    assert overview["project"] is None and not overview["written"] and not overview["skipped"]
    assert reports.lstat().st_mode == mode
    assert not list(reports.glob("*.html"))


def test_seven_day_trend_needs_no_git_or_commit_attribution(
    ledger: Ledger, tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = MONDAY.timestamp()
    scout = _seed_task(ledger, tmp_project, "scouted", source="scout", queued_at=start)
    manual = _seed_task(ledger, tmp_project, "manual")
    _seed_run(
        ledger,
        tmp_project,
        "pr",
        scout,
        delivery="pr",
        started_at=start,
        ended_at=start,
        cost_usd=1.5,
    )
    _append_event_at(ledger, "pr", start + 86400, "land", result="merged")
    _seed_run(ledger, tmp_project, "local", manual, started_at=start, ended_at=start, cost_usd=0.5)
    automatic = _seed_task(
        ledger, tmp_project, "auto", source="scout tests", queued_at=start, queued_by="helmraiser"
    )
    _seed_run(
        ledger,
        tmp_project,
        "auto",
        automatic,
        started_at=start,
        ended_at=start + 86400,
        cost_usd=3.0,
    )

    _seed_task(
        ledger,
        tmp_project,
        "reported",
        source="scout",
        status="reported",
        reported_at=MONDAY.isoformat(),
    )
    _seed_task(ledger, tmp_project, "hand-only", source="scout", queued_at=start + 2 * 86400)

    def no_commits(*args: object, **kwargs: object) -> None:
        pytest.fail("trend rows must not read Git or look up iteration commits")

    monkeypatch.setattr(progress, "_run_git", no_commits)
    monkeypatch.setattr(progress, "_last_iteration_commit", no_commits)
    rows = progress_write._seven_day_trend(ledger, str(tmp_project), MONDAY)

    assert len(rows) == 7
    assert [row.runs_landed for row in rows] == [1, 2, 0, 0, 0, 0, 0]
    assert [row.scout_runs_landed for row in rows] == [0, 2, 0, 0, 0, 0, 0]
    assert [row.auto_runs_landed for row in rows] == [0, 1, 0, 0, 0, 0, 0]
    assert [row.run_cost_usd for row in rows] == [2.0, 3.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    assert rows[0].drafts_queued_by_hand == 1 and rows[0].drafts_reported == 1
    assert rows[0].share_worth_queueing == 0.5
    assert rows[1].share_worth_queueing is None
    assert rows[2].drafts_queued_by_hand == 1 and rows[2].share_worth_queueing == 1.0


def test_previous_iso_week_with_daily_trend(
    ledger: Ledger, data_dir: Path, tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_project(ledger, tmp_project, "work")
    calls: list[tuple[str, datetime, bool]] = []
    full_caches: list[structure_change.StructureCache] = []
    previous_monday = MONDAY - timedelta(days=7)

    def build(
        passed_ledger: Ledger,
        project: str,
        *,
        since: str,
        now: float,
        live: bool,
        trend_only: bool = False,
        structure_cache: structure_change.StructureCache | None = None,
    ) -> dict[str, Any]:
        assert passed_ledger is ledger and project == str(tmp_project) and live is False
        if trend_only:
            assert structure_cache is None
        else:
            assert structure_cache is not None
            full_caches.append(structure_cache)
        end = datetime.fromtimestamp(now, UTC)
        calls.append((since, end, trend_only))
        start = end - timedelta(days=7 if since == "7d" else 1)
        first_day = start == previous_monday
        second_day = start == previous_monday + timedelta(days=1)
        landed = [
            {
                "title": source,
                "source": source,
                "run_id": source,
                "task_id": source,
                "landed_at": start.isoformat(),
                "why": "",
                "pr_url": None,
                "cost_usd": 99.0,  # Whole-run cost, not the spend in the headline window.
                "review_rounds": 0,
                "files_changed": None,
            }
            for source in ("manual", "scout")
            if first_day
        ]
        return {
            "project": project,
            "window": {"since": since, "from": start.isoformat(), "to": end.isoformat()},
            "headline": {
                "drafts_proposed": 0,
                "drafts_queued_by_hand": 1 if first_day else 0,
                "drafts_queued_automatically": 0,
                "drafts_reported": 1 if first_day or second_day else 0,
                "drafts_dropped": 2 if first_day else 0,
                "drafts_auto_closed": 3,
                "runs_landed": len(landed),
                "cost_by_source_usd": {"scout": 1.0, "manual": 2.5} if first_day else {},
                "triage_sessions": 0,
                "triage_cost_usd": 0.0,
            },
            "landed": landed,
            "drafts": {
                "dropped": [],
                "reported": [],
                "left_for_a_person": [],
                "waiting_for_a_turn": [],
            },
            "other_commits": (
                []
                if trend_only
                else [
                    {
                        "sha": "f" * 40,
                        "subject": "Work in this window",
                        "committed_at": start.isoformat(),
                    }
                ]
            ),
            "plan": {},
            "triage": None,
        }

    monkeypatch.setattr(progress_write, "build_progress", build)
    daily = _daily(data_dir, tmp_project)
    weekly = daily.with_name("weekly-2020-W53.html")
    [result] = write_progress_reports(ledger, data_dir, now=NOW)
    assert result["written"] == [str(daily), str(weekly)]
    assert result["error"] is None
    endpoints = [("24h", previous_monday + timedelta(days=offset), True) for offset in range(1, 8)]
    # Monday's daily and weekly windows end together and share one set of trend reads.
    assert calls == [("24h", MONDAY, False), *endpoints, ("7d", MONDAY, False)]
    assert len(full_caches) == 2 and full_caches[0] is full_caches[1]
    daily_html = daily.read_text(encoding="utf-8")
    assert "<svg" in daily_html
    assert "Monday 28 December 2020: 1 scout, 1 manual" in daily_html
    assert "<table" not in daily_html
    html = weekly.read_text(encoding="utf-8")
    assert "<svg" in html and "<details><summary>Weekly trend</summary>" in html
    assert "7d: 2020-12-28 00:00 to 2021-01-04 00:00 (UTC)" in html
    assert "Monday 28 December 2020: 2 landed, $198.00" in html
    rows = html.split("<tbody>\n")[1].split("\n</tbody>")[0].splitlines()
    assert [row.split("</td>")[0] for row in rows] == [
        f"<tr><td>{(previous_monday + timedelta(days=offset)).date()}" for offset in range(7)
    ]
    assert rows[0] == (
        "<tr><td>2020-12-28</td><td>2</td><td>$3.5000</td><td>1</td>"
        "<td>0</td><td>1</td><td>1</td><td>2</td><td>3</td><td>25.0%</td></tr>"
    )
    assert rows[1].endswith("<td>3</td><td>0.0%</td></tr>")
    assert rows[2].endswith("<td>3</td><td></td></tr>")

    # The next day writes only the missing daily page, not another weekly roll-up.
    calls.clear()
    [result] = write_progress_reports(ledger, data_dir, now=NOW + 86400)
    assert result["written"] == [str(daily.with_name("daily-2021-01-04.html"))]
    assert result["skipped"] == [str(weekly)]
    tuesday = MONDAY + timedelta(days=1)
    assert calls == [("24h", tuesday, False), *endpoints[1:], ("24h", tuesday, True)]
    next_daily = daily.with_name("daily-2021-01-04.html").read_text(encoding="utf-8")
    assert "Monday 28 December 2020: 1 scout, 1 manual" not in next_daily
    assert "Monday 4 January 2021: 0 scout, 0 manual" in next_daily

    # A missing weekly page is still eligible midweek even when the daily page exists.
    weekly.unlink()
    calls.clear()
    [result] = write_progress_reports(ledger, data_dir, now=NOW + 86400)
    assert result["written"] == [str(weekly)]
    assert result["skipped"] == [str(daily.with_name("daily-2021-01-04.html"))]
    assert calls == [("7d", MONDAY, False), *endpoints]

    # Midweek, two missing pages need distinct trends because their end dates differ.
    tuesday_daily = daily.with_name("daily-2021-01-04.html")
    tuesday_daily.unlink()
    weekly.unlink()
    calls.clear()
    [result] = write_progress_reports(ledger, data_dir, now=NOW + 86400)
    assert result["written"] == [str(tuesday_daily), str(weekly)]
    assert calls == [
        ("24h", tuesday, False),
        *endpoints[1:],
        ("24h", tuesday, True),
        ("7d", MONDAY, False),
        *endpoints,
    ]


def test_daily_and_weekly_share_one_structure_comparison(
    ledger: Ledger, data_dir: Path, tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sunday = MONDAY.timestamp() - 60
    _put(tmp_project, "docs/architecture/map.toml", PART)
    before = _commit_at(tmp_project, "Establish map", sunday - 1)
    _put(tmp_project, "src/pkg/a.py", "pass\n")
    after = _commit_at(tmp_project, "Add source", sunday)
    task = _seed_project(ledger, tmp_project, "work")
    _seed_run(
        ledger, tmp_project, "run", task, base_commit=before, head_commit=after, ended_at=sunday
    )
    calls = []
    real_compare = structure_change.compare_structure

    def compare(repo: Path, base: str, tip: str) -> structure_change.StructureResult:
        calls.append((repo, base, tip))
        return real_compare(repo, base, tip)

    monkeypatch.setattr(structure_change, "compare_structure", compare)
    [result] = write_progress_reports(ledger, data_dir, now=NOW)
    assert result["error"] is None
    daily = _daily(data_dir, tmp_project)
    weekly = daily.with_name("weekly-2020-W53.html")
    assert result["written"] == [str(daily.with_name("architecture.html")), str(daily), str(weekly)]
    for path in (daily, weekly):
        assert "<p>New files: src/pkg/a.py [First]</p>" in path.read_text(encoding="utf-8")
    assert calls == [(tmp_project, before, after)]


def test_weekly_error_preserves_daily_page(
    ledger: Ledger, data_dir: Path, tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_project(ledger, tmp_project, "work")
    _commit_at(tmp_project, "Work in the daily window", MONDAY.timestamp() - 60, amend=True)
    real_build = progress_write.build_progress

    def build(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if kwargs["since"] == "7d":
            raise sqlite3.OperationalError("weekly summary failed")
        return real_build(*args, **kwargs)

    monkeypatch.setattr(progress_write, "build_progress", build)
    [result] = write_progress_reports(ledger, data_dir, now=NOW)
    daily = _daily(data_dir, tmp_project)
    assert result == {
        "project": str(tmp_project),
        "written": [str(daily)],
        "skipped": [],
        "quiet": [],
        "error": "weekly summary failed",
    }
    assert daily.is_file()
    assert not daily.with_name("weekly-2020-W53.html").exists()


def test_quiet_windows_do_not_publish_or_remove_existing_pages(
    ledger: Ledger, data_dir: Path, tmp_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = (MONDAY - timedelta(days=8)).timestamp()
    _commit_at(tmp_project, "Old baseline", old, amend=True)
    _seed_project(ledger, tmp_project, "recent-task")
    scout_id = ledger.create_scout(
        {
            "id": "earlier-scout",
            "project": str(tmp_project),
            "model": "test/scout",
            "report_path": "unused",
        }
    )
    ledger.create_triage_session(
        {
            "id": "earlier-triage",
            "scout_id": scout_id,
            "project": str(tmp_project),
            "model": "test/triage",
            "started_at": old,
            "cost_usd": 0.5,
        }
    )
    data = progress.build_progress(ledger, tmp_project, now=MONDAY.timestamp(), live=False)
    assert data["triage"] is not None and data["headline"]["triage_sessions"] == 0

    def no_trend(*args: object) -> None:
        pytest.fail("a quiet window needs no trend reads")

    monkeypatch.setattr(progress_write, "_seven_day_trend", no_trend)
    daily = _daily(data_dir, tmp_project)
    weekly = daily.with_name("weekly-2020-W53.html")
    [result] = write_progress_reports(ledger, data_dir, now=NOW)
    assert result == {
        "project": str(tmp_project),
        "written": [],
        "skipped": [],
        "quiet": [str(daily), str(weekly)],
        "error": None,
    }
    assert not daily.parent.exists()

    (data_dir / "reports").mkdir(mode=0o700)
    daily.parent.mkdir(mode=0o700)
    daily.write_bytes(b"Already published")
    before = daily.read_bytes(), daily.stat().st_mtime_ns
    [result] = write_progress_reports(ledger, data_dir, now=NOW)
    assert result == {
        "project": str(tmp_project),
        "written": [],
        "skipped": [str(daily)],
        "quiet": [str(weekly)],
        "error": None,
    }
    assert (daily.read_bytes(), daily.stat().st_mtime_ns) == before
    assert not weekly.exists()


@pytest.mark.parametrize("landed_on_monday", [False, True])
def test_only_busy_window_is_written(
    ledger: Ledger, data_dir: Path, tmp_project: Path, landed_on_monday: bool
) -> None:
    _commit_at(tmp_project, "Old baseline", (MONDAY - timedelta(days=8)).timestamp(), amend=True)
    task = _seed_project(ledger, tmp_project, "recent-task")
    # Saturday is in the previous week but not in Sunday's daily report.
    # Monday is in Tuesday's daily report but not in the previous week.
    landed_at = MONDAY + timedelta(days=0 if landed_on_monday else -2, hours=12)
    _seed_run(ledger, tmp_project, "window-landing", task, ended_at=landed_at.timestamp())
    daily = _daily(data_dir, tmp_project)
    weekly = daily.with_name("weekly-2020-W53.html")
    if landed_on_monday:
        daily = daily.with_name("daily-2021-01-04.html")
    busy, quiet = (daily, weekly) if landed_on_monday else (weekly, daily)
    now = NOW + 86400 if landed_on_monday else NOW

    [result] = write_progress_reports(ledger, data_dir, now=now)

    assert result == {
        "project": str(tmp_project),
        "written": [str(busy)],
        "skipped": [],
        "quiet": [str(quiet)],
        "error": None,
    }
    assert "window-landing" in busy.read_text(encoding="utf-8")
    assert not quiet.exists()


@pytest.mark.parametrize("activity", ["reported draft", "plan change"])
def test_draft_or_plan_change_alone_is_enough_to_publish(
    ledger: Ledger, data_dir: Path, tmp_project: Path, activity: str
) -> None:
    _commit_at(tmp_project, "Old baseline", (MONDAY - timedelta(days=8)).timestamp(), amend=True)
    _seed_project(ledger, tmp_project, "recent-task")
    saturday = MONDAY - timedelta(days=2)
    if activity == "reported draft":
        _seed_task(
            ledger,
            tmp_project,
            "later",
            source="scout",
            status="reported",
            reported_at=saturday.isoformat(),
            report_reason="Keep this for later",
        )
        expected = "<strong>later</strong> — Keep this for later"
    else:
        (tmp_project / "TASKS.md").write_text("## T-1 Add to the plan\n")
        head = _commit_at(tmp_project, "Update the plan", saturday.timestamp())
        # A detached HEAD still supplies the plan revisions, but no other branch commits.
        _git(tmp_project, "checkout", "--detach", head)
        expected = "<strong>Task added</strong> · Add to the plan"

    daily = _daily(data_dir, tmp_project)
    weekly = daily.with_name("weekly-2020-W53.html")
    [result] = write_progress_reports(ledger, data_dir, now=NOW)

    assert result == {
        "project": str(tmp_project),
        "written": [str(weekly)],
        "skipped": [],
        "quiet": [str(daily)],
        "error": None,
    }
    html = weekly.read_text(encoding="utf-8")
    assert expected in html
    assert "<summary>Other commits</summary>" not in html
    assert "<h2>What landed</h2>" not in html
    assert not daily.exists()


@pytest.mark.parametrize(
    "queued, triaged_to_queue, reason, heading",
    [
        (True, False, "queued", None),
        (False, False, "weekly task limit reached (1 of 1)", "Left for a person"),
        (False, True, "weekly task limit reached (1 of 1)", "Waiting for its turn"),
        (False, True, "acceptance check did not pass", "Left for a person"),
    ],
)
def test_automatic_queue_result_alone_publishes_only_for_refusals(
    ledger: Ledger,
    data_dir: Path,
    tmp_project: Path,
    queued: bool,
    triaged_to_queue: bool,
    reason: str,
    heading: str | None,
) -> None:
    _commit_at(tmp_project, "Old baseline", (MONDAY - timedelta(days=8)).timestamp(), amend=True)
    task_id = _seed_project(ledger, tmp_project, "recent-draft", source="scout tests")
    ended_at = (MONDAY - timedelta(hours=12)).timestamp()
    record = _seed_scout_result_path(
        ledger, tmp_project, "sunday-scout", started_at=ended_at - 60, ended_at=ended_at
    )
    if triaged_to_queue:
        _record_scout_decisions(
            ledger, tmp_project, "sunday-scout", {task_id: "queue"}, at=ended_at
        )
    record.write_text(
        json.dumps([{"task_id": task_id, "queued": queued, "reason": reason}]), encoding="utf-8"
    )
    daily = _daily(data_dir, tmp_project)
    pages = [daily, daily.with_name("weekly-2020-W53.html")]
    names = list(map(str, pages))

    [result] = write_progress_reports(ledger, data_dir, now=NOW)

    assert result == {
        "project": str(tmp_project),
        "written": [] if queued else names,
        "skipped": [],
        "quiet": names if queued else [],
        "error": None,
    }
    for page in pages:
        if queued:
            assert not page.exists()
        else:
            html = page.read_text(encoding="utf-8")
            assert f"<h2>{heading}</h2>" in html
            other = (
                "Left for a person" if heading == "Waiting for its turn" else "Waiting for its turn"
            )
            assert f"<h2>{other}</h2>" not in html
            assert f"<li><strong>recent-draft</strong> — {reason}</li>" in html


def test_write_overview_and_repair_index(
    ledger: Ledger, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reports = data_dir / "reports"
    dated = reports / "overview-2021-01-03.html"
    index = reports / "index.html"
    mode = data_dir.stat().st_mode

    def write() -> dict[str, Any]:
        return write_progress_overview(ledger, data_dir, now=NOW)

    assert write() == {
        "project": None,
        "written": [str(dated), str(index)],
        "skipped": [],
        "error": None,
    }
    original = dated.read_bytes()
    assert b"Sunday 3 January 2021" in original
    assert index.read_bytes() == original
    assert stat.S_IMODE(reports.stat().st_mode) == 0o700
    assert stat.S_IMODE(dated.stat().st_mode) == stat.S_IMODE(index.stat().st_mode) == 0o600
    assert data_dir.stat().st_mode == mode
    mtime = dated.stat().st_mtime_ns

    def no_build(*args: object, **kwargs: object) -> None:
        pytest.fail("must reuse the dated overview")

    monkeypatch.setattr(progress_overview, "build_progress_overview", no_build)
    assert write() == {
        "project": None,
        "written": [],
        "skipped": [str(dated), str(index)],
        "error": None,
    }
    assert (dated.read_bytes(), dated.stat().st_mtime_ns) == (original, mtime)

    index.unlink()
    repaired = {"project": None, "written": [str(index)], "skipped": [str(dated)], "error": None}
    assert write() == repaired
    assert index.read_bytes() == original
    assert dated.stat().st_mtime_ns == mtime

    # An older copy is replaced from the archive without normalizing its line endings.
    archived = original.replace(b"\n", b"\r\n")
    dated.write_bytes(archived)
    mtime = dated.stat().st_mtime_ns
    index.write_text("old index")
    os.utime(index, ns=(mtime - 1, mtime - 1))
    assert write() == repaired
    assert index.read_bytes() == archived
    assert (dated.read_bytes(), dated.stat().st_mtime_ns) == (archived, mtime)


def test_out_of_order_overview_writes_keep_index_on_newest_day(
    ledger: Ledger, data_dir: Path
) -> None:
    reports = data_dir / "reports"
    older = reports / "overview-2021-01-02.html"
    newest = reports / "overview-2021-01-03.html"
    index = reports / "index.html"
    midnight = MONDAY.timestamp()

    # The pass started after midnight reaches the publication lock first.
    first = write_progress_overview(ledger, data_dir, now=midnight)
    assert first["written"] == [str(newest), str(index)] and first["error"] is None
    snapshot = newest.read_bytes()
    assert index.read_bytes() == snapshot
    assert write_progress_overview(ledger, data_dir, now=midnight - 1) == {
        "project": None,
        "written": [str(older)],
        "skipped": [str(index)],
        "error": None,
    }
    assert b"Saturday 2 January 2021" in older.read_bytes()
    assert index.read_bytes() == newest.read_bytes() == snapshot

    # Repair from the newest dated regular file, not the last write or a lookalike.
    index.unlink()
    (reports / "overview-2021-01-04.html").symlink_to(older)
    (reports / "overview-2021-02-31.html").write_text("not a report")
    assert write_progress_overview(ledger, data_dir, now=midnight - 1) == {
        "project": None,
        "written": [str(index)],
        "skipped": [str(older)],
        "error": None,
    }
    assert index.read_bytes() == snapshot


def test_overview_serializes_collection_and_both_publications(
    ledger: Ledger, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reports = data_dir / "reports"
    dated = reports / "overview-2021-01-03.html"
    index = reports / "index.html"
    stages = []
    real_build = progress_overview.build_progress_overview
    real_write = progress_write._write_page
    real_stat = progress_write._page_stat

    def try_lock(root: Path) -> None:
        # Open independently, as a second writer would, to check real lock contention.
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

    def assert_exclusive(root: Path) -> None:
        with pytest.raises(BlockingIOError):
            try_lock(root)

    def page_stat(path):
        assert_exclusive(path.parent)
        return real_stat(path)

    def build(ledger, reports, **kwargs):
        stages.append("collect")
        assert_exclusive(reports)
        return real_build(ledger, reports, **kwargs)

    def publish(reports, path, html):
        stages.append(path.name)
        assert_exclusive(reports)
        return real_write(reports, path, html)

    monkeypatch.setattr(progress_overview, "build_progress_overview", build)
    monkeypatch.setattr(progress_write, "_write_page", publish)
    monkeypatch.setattr(progress_write, "_page_stat", page_stat)
    first = write_progress_overview(ledger, data_dir, now=NOW)
    assert first["written"] == [str(dated), str(index)] and first["error"] is None
    try_lock(reports)
    second = write_progress_overview(ledger, data_dir, now=NOW + 3600)
    assert second["skipped"] == [str(dated), str(index)] and second["error"] is None
    assert dated.read_bytes() == index.read_bytes()
    assert stages == ["collect", dated.name, index.name]


def test_overview_reports_busy_lock_without_waiting(
    ledger: Ledger, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reports = data_dir / "reports"
    reports.mkdir(mode=0o700)
    real_flock = fcntl.flock
    fd = os.open(reports, os.O_RDONLY | os.O_DIRECTORY)
    try:
        real_flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def no_block(fd: int, operation: int) -> None:
            assert operation == fcntl.LOCK_EX | fcntl.LOCK_NB
            real_flock(fd, operation)

        monkeypatch.setattr(fcntl, "flock", no_block)
        assert write_progress_overview(ledger, data_dir, now=NOW) == {
            "project": None,
            "written": [],
            "skipped": [],
            "error": "another overview write is in progress",
        }
        assert not list(reports.iterdir())
    finally:
        os.close(fd)


def test_overview_index_failure_preserves_dated_page(
    ledger: Ledger, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reports = data_dir / "reports"
    dated = reports / "overview-2021-01-03.html"
    index = reports / "index.html"
    real_replace = Path.replace

    def replace(src: Path, dest: Path) -> Path:
        if dest == index:
            assert src.parent == dest.parent
            assert dated.read_bytes() == src.read_bytes()
            raise OSError("index publication failed")
        return real_replace(src, dest)

    monkeypatch.setattr(Path, "replace", replace)
    assert write_progress_overview(ledger, data_dir, now=NOW) == {
        "project": None,
        "written": [str(dated)],
        "skipped": [],
        "error": "index publication failed",
    }
    assert list(reports.iterdir()) == [dated]


@pytest.mark.parametrize("name", ["overview-2021-01-03.html", "index.html"])
def test_overview_rejects_symlink_pages(ledger: Ledger, data_dir: Path, name: str) -> None:
    reports = data_dir / "reports"
    reports.mkdir(mode=0o700)
    target = data_dir / "outside.html"
    target.write_text("unrelated")
    page = reports / name
    page.symlink_to(target)

    result = write_progress_overview(ledger, data_dir, now=NOW)
    assert result["error"] == f"overview page must be a regular file: {page}"
    assert page.is_symlink()
    assert target.read_text() == "unrelated"
