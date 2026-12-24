import sqlite3
import stat
from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

from helmraiser.cli.commands import WorkerTerminated
from helmraiser.ledger.db import Ledger
from helmraiser.loop import progress_write
from helmraiser.loop.progress_write import write_progress_reports
from tests.loop.test_progress import _seed_task

NOW = datetime(2021, 1, 4, 12, tzinfo=UTC).timestamp()
RECENT_CUTOFF = NOW - 30 * 86400


def _seed_project(ledger: Ledger, project: Path, slug: str, *, updated_at: float = NOW) -> None:
    task_id = _seed_task(ledger, project, slug, created_at=RECENT_CUTOFF - 86400)
    with ledger._write() as conn:
        conn.execute("UPDATE tasks SET updated_at = ? WHERE task_id = ?", (updated_at, task_id))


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
    assert write_progress_reports(ledger, data_dir, now=NOW, scope=scope) == [
        {"project": str(project), "written": [str(path)], "skipped": [], "error": None}
        for project, path in zip(projects, paths, strict=True)
    ]
    original_pages = []
    for project, path in zip(projects, paths, strict=True):
        html = path.read_text(encoding="utf-8")
        original_pages.append((html, path.stat().st_mtime_ns))
        assert html.startswith("<!doctype html>")
        assert str(project) in html
        assert "24h: 2021-01-03 00:00 to 2021-01-04 00:00 (UTC)" in html
        assert "in flight" not in html.lower()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE((data_dir / "reports").stat().st_mode) == 0o700
    assert data_dir.stat().st_mode == original_mode
    assert set((data_dir / "reports").rglob("*.html")) == set(paths)

    def no_build(*args: object, **kwargs: object) -> None:
        pytest.fail("must skip existing pages before building")

    monkeypatch.setattr(progress_write, "build_progress", no_build)
    assert write_progress_reports(ledger, data_dir, now=NOW, scope=scope) == [
        {"project": str(project), "written": [], "skipped": [str(path)], "error": None}
        for project, path in zip(projects, paths, strict=True)
    ]
    assert [(path.read_text(encoding="utf-8"), path.stat().st_mtime_ns) for path in paths] == (
        original_pages
    )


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
        "error": f"cannot use the primary Git checkout for {missing}",
    }
    assert unreadable == {
        "project": str(broken),
        "written": [],
        "skipped": [],
        "error": "cannot read project tasks",
    }
    assert healthy == {
        "project": str(tmp_project),
        "written": [str(_daily(data_dir, tmp_project))],
        "skipped": [],
        "error": None,
    }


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
