import json
import os
import re
import shlex
import signal
import sqlite3
import subprocess
import time
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from helmraiser.cli.app import app
from helmraiser.ledger.db import Ledger
from helmraiser.loop import progress_write, structure_change
from helmraiser.loop.progress import daily_progress_path
from helmraiser.task.loader import parse_task
from helmraiser.utils.markdown import serialize_frontmatter
from tests.ledger.test_db import run_row
from tests.loop.test_architecture import PART, SECOND, _put
from tests.loop.test_progress import (
    _append_event_at,
    _record_scout_decisions,
    _seed_run,
    _seed_scout_result_path,
)

runner = CliRunner()
SECTIONS = ["Landed", "In flight", "Reported", "Dropped", "Other commits", "Plan"]


def _commit(repo: Path, subject: str, at: int, *, amend: bool = False) -> str:
    def git(*args: str) -> str:
        date = f"@{at} +0000"
        return subprocess.run(
            ["git", *args],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
            env={**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date},
        ).stdout.strip()

    git("add", "-A")
    git("commit", "-m", subject, *(["--amend", "--reset-author"] if amend else []))
    return git("rev-parse", "HEAD")


def _task(ledger: Ledger, repo: Path, slug: str, title: str, **fields: Any) -> str:
    snapshot = serialize_frontmatter(
        {"id": slug, "title": title, "project": str(repo), "policy": "review", **fields},
        "## Goal\n\nMake the report easier to use.",
    )
    return ledger.upsert_task(parse_task(snapshot, repo / f"{slug}.md", {}), snapshot)


def test_progress_json_and_text(
    tmp_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_project
    data_dir = tmp_path / "selected-data"
    default_dir = tmp_path / "unused-default"
    monkeypatch.setenv("HELMRAISER_DATA_DIR", str(default_dir))
    now = int(time.time())
    tasks = repo / "TASKS.md"
    issues = repo / "docs/known-issues.md"
    issues.parent.mkdir()
    tasks.write_text("### T-1 Ship the report\n")
    issues.write_text("### KI-1 Missing total\n- Status: open\n")
    base = _commit(repo, "Starting plan", now - 8 * 86400, amend=True)
    (repo / "README.md").write_text("# New heading\nReport available.\n")
    scout_head = _commit(repo, "Build the report", now - 300)
    (repo / "help.txt").write_text("Show the report\n")
    manual_head = _commit(repo, "Document the report", now - 200)
    tasks.write_text("### T-2 Schedule the report\n")
    issues.write_text("### KI-1 Missing total\n- Status: fixed\n")
    independent = _commit(repo, "Update the plan independently", now - 100)

    url = "https://example.test/project/pull/12"
    transition_time = datetime.fromtimestamp(now, UTC).isoformat()
    with Ledger(data_dir / "helmraiser.db") as ledger:
        scout = _task(
            ledger, repo, "build", "Build the report", source="scout abc", status="queued"
        )
        manual = _task(
            ledger,
            repo,
            "docs",
            "Document the report",
            verify=[
                {
                    "name": "check-report",
                    "run": "python -m pytest -k report",
                    "red_on_base": True,
                    "red_output": "MUTANT SURVIVED: test report <b>",
                }
            ],
        )
        pending = _task(ledger, repo, "review", "Review the guide")
        reported = _task(
            ledger,
            repo,
            "follow-up",
            "Write a follow-up",
            source="scout abc",
            status="reported",
            reported_at=transition_time,
            report_reason="Wait for owner input",
        )
        dropped = _task(
            ledger,
            repo,
            "not-needed",
            "Duplicate idea",
            source="scout abc",
            status="dropped",
            dropped_at=transition_time,
            drop_reason="Already done",
            drop_class="duplicate",
        )
        auto_closed = _task(
            ledger,
            repo,
            "auto-closed",
            "Unwanted idea",
            source="scout abc",
            status="dropped",
            dropped_at=datetime.fromtimestamp(now - 1, UTC).isoformat(),
            drop_reason="Closed by triage",
            drop_class="unwanted",
            closed_by="helmraiser",
        )
        ledger.create_run(
            {
                **run_row("scout-run", scout, str(repo), "landed"),
                "delivery": "pr",
                "pr_url": url,
                "started_at": now - 500,
                "ended_at": now - 300,
                "base_commit": base,
                "head_commit": scout_head,
                "cost_usd": 0.2,
            }
        )
        ledger.append_event("scout-run", "helmraiser", "land", {"result": "merged"})
        ledger.append_event("scout-run", "helmraiser", "review_feedback", {})
        ledger.create_run(
            {
                **run_row("manual-run", manual, str(repo), "landed"),
                "started_at": now - 300,
                "ended_at": now - 200,
                "base_commit": scout_head,
                "head_commit": manual_head,
                "cost_usd": 0.1,
            }
        )
        ledger.create_run(run_row("pending-run", pending, str(repo), "awaiting_approval"))
        ledger.record_approval("pending-run", "merge", "pending")

    args = ["progress", str(repo), "--since", "7d", "--data-dir", str(data_dir)]
    result = runner.invoke(app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["project"] == str(repo)
    assert data["triage"] is None
    assert data["window"]["since"] == "7d"
    assert data["headline"] == {
        "drafts_proposed": 4,
        "drafts_queued_by_hand": 1,
        "drafts_queued_automatically": 0,
        "drafts_reported": 1,
        "drafts_dropped": 1,
        "drafts_auto_closed": 1,
        "runs_landed": 2,
        "runs_in_flight": 1,
        "cost_by_source_usd": {"manual": 0.1, "scout": 0.2, "auto": 0.0},
        "triage_sessions": 0,
        "triage_cost_usd": 0.0,
    }
    assert [
        (
            r["source"],
            r["cost_usd"],
            r["review_rounds"],
            r["pr_url"],
            r["files_changed"],
            r["insertions"],
            r["deletions"],
        )
        for r in data["landed"]
    ] == [("scout", 0.2, 1, url, 1, 2, 1), ("manual", 0.1, 0, None, 1, 1, 0)]
    assert all(row["structure"] is None for row in data["landed"])
    assert [row["proved"] for row in data["landed"]] == [[], ["test report <b>"]]
    assert data["landed"][1]["landed_at"] == datetime.fromtimestamp(now - 200, UTC).isoformat()
    assert data["in_flight"] == [
        {
            "run_id": "pending-run",
            "title": "Review the guide",
            "source": "manual",
            "status": "awaiting_approval",
            "pending": "merge",
        },
    ]
    promote = f"helmraiser drafts promote {shlex.quote(reported)}"
    assert data["drafts"] == {
        "reported": [
            {
                "task_id": reported,
                "title": "Write a follow-up",
                "reason": "Wait for owner input",
                "promote_command": promote,
            }
        ],
        "dropped": [
            {
                "task_id": dropped,
                "title": "Duplicate idea",
                "class": "duplicate",
                "reason": "Already done",
                "auto_closed": False,
            },
            {
                "task_id": auto_closed,
                "title": "Unwanted idea",
                "class": "unwanted",
                "reason": "Closed by triage",
                "auto_closed": True,
            },
        ],
        "left_for_a_person": [],
        "waiting_for_a_turn": [],
    }
    assert [commit["sha"] for commit in data["other_commits"]] == [independent]
    assert data["plan"] == {
        "tasks": {
            "added": [{"id": "T-2", "title": "Schedule the report"}],
            "removed": [{"id": "T-1", "title": "Ship the report"}],
        },
        "known_issues": {
            "opened": [],
            "status_changed": [
                {
                    "id": "KI-1",
                    "title": "Missing total",
                    "old_status": "open",
                    "new_status": "fixed",
                }
            ],
        },
    }
    text = runner.invoke(app, args)
    assert text.exit_code == 0, text.output
    assert [line for line in text.stdout.splitlines() if line in SECTIONS] == SECTIONS
    for fragment in (
        "[scout] Build the report",
        "[manual] Document the report",
        'Test that now fails when its behaviour breaks: "test report <b>"',
        "[manual] Review the guide",
        "files changed: 1, +2/-1",
        "pending merge approval",
        "Make the report easier to use.",
        url,
        "Wait for owner input",
        promote,
        "1 dropped, 1 closed automatically",
        "Duplicate idea (duplicate) — Already done",
        "Unwanted idea (unwanted) (closed automatically) — Closed by triage",
        "Update the plan independently",
        "KI-1 Missing total: open -> fixed",
    ):
        assert fragment in text.stdout

    current = runner.invoke(
        app, ["progress", str(repo), "--data-dir", str(data_dir), "--since", "0h"]
    )
    assert current.exit_code == 0, current.output
    assert [line for line in current.stdout.splitlines() if line in SECTIONS] == ["In flight"]

    html = runner.invoke(app, [*args, "--html"])
    assert html.exit_code == 0, html.output
    assert html.stdout.startswith("<!doctype html>")
    assert "<span>Build the report</span><em>$0.20</em></summary>" in html.stdout
    assert f'<a href="{url}">{url}</a>' in html.stdout
    assert "(unwanted) (closed automatically) — Closed by triage" in html.stdout
    manual_fold, after = html.stdout.split("<span>Document the report</span>", 1)[1].split(
        "</details>", 1
    )
    assert "behaviour breaks:" not in manual_fold
    assert after.startswith(
        "<p>Test that now fails when its behaviour breaks: &quot;test report &lt;b&gt;&quot;</p>"
    )
    assert "test report <b>" not in html.stdout
    for absent in ("<svg", "<table", "Weekly trend", '<details class="day">'):
        assert absent not in html.stdout
    assert not default_dir.exists()


def test_progress_prints_structure_facts(tmp_project: Path, tmp_path: Path) -> None:
    repo = tmp_project
    data_dir = tmp_path / "data"
    now = int(time.time())
    _put(repo, "docs/architecture/map.toml", PART)
    base = _commit(repo, "Establish map", now - 200)
    _put(repo, "src/pkg/a.py", "pass\n")
    _put(repo, "pyproject.toml", '[project]\ndependencies = ["New_API>=1"]\n')
    head = _commit(repo, "Add source and dependency", now - 100)
    _put(repo, "pyproject.toml", "[project")
    bad = _commit(repo, "Break manifest", now - 50)
    with Ledger(data_dir / "helmraiser.db") as ledger:
        build = _task(ledger, repo, "build", "Build the report")
        fix = _task(ledger, repo, "edit", "Edit configuration")
        _seed_run(
            ledger, repo, "built", build, base_commit=base, head_commit=head, ended_at=now - 100
        )
        _seed_run(ledger, repo, "edited", fix, base_commit=head, head_commit=bad, ended_at=now - 50)

    args = ["progress", str(repo), "--data-dir", str(data_dir)]
    result = runner.invoke(app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    edited, built = json.loads(result.stdout)["landed"]
    assert edited["run_id"] == "edited"
    assert edited["structure"] == {"unavailable": "invalid committed pyproject.toml"}
    assert built["run_id"] == "built"
    assert built["structure"] == {
        "files_added": [{"path": "src/pkg/a.py", "part": {"id": "first", "name": "First"}}],
        "files_removed": [],
        "links_added": [],
        "links_removed": [],
        "dependencies_added": ["new-api"],
    }

    text = runner.invoke(app, args)
    assert text.exit_code == 0, text.output
    assert "[manual] Edit configuration (edited)" in text.stdout
    assert "[manual] Build the report (built)" in text.stdout
    assert "  Structure unavailable: invalid committed pyproject.toml" in text.stdout.splitlines()
    assert (
        "  Why: Make the report easier to use.\n"
        "  New dependency: new-api\n"
        "  New files: src/pkg/a.py [First]"
    ) in text.stdout


def test_progress_promote_command_quotes_full_task_id(tmp_path: Path, git_init) -> None:
    repo = tmp_path / "Owner's project"
    repo.mkdir()
    git_init(repo)
    data_dir = tmp_path / "data"
    with Ledger(data_dir / "helmraiser.db") as ledger:
        task_id = _task(
            ledger,
            repo,
            "follow-up",
            "Write a follow-up",
            source="scout abc",
            status="reported",
            reported_at=datetime.now(UTC).isoformat(),
            report_reason="Wait for owner input",
        )

    result = runner.invoke(app, ["progress", str(repo), "--data-dir", str(data_dir), "--json"])
    assert result.exit_code == 0, result.output
    (draft,) = json.loads(result.stdout)["drafts"]["reported"]
    assert shlex.split(draft["promote_command"]) == ["helmraiser", "drafts", "promote", task_id]


def test_progress_empty_sections(tmp_project: Path, tmp_path: Path) -> None:
    _commit(tmp_project, "Old commit", int(time.time()) - 2 * 86400, amend=True)
    data_dir = tmp_path / "empty"
    with Ledger(data_dir / "helmraiser.db"):
        pass

    args = ["progress", str(tmp_project), "--data-dir", str(data_dir)]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    (headline,) = result.stdout.splitlines()
    assert headline.startswith(f"{tmp_project} (24h:")
    assert "Runs: 0 landed, 0 in flight" in headline

    result = runner.invoke(app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["plan"] == {}
    assert data["headline"]["drafts_auto_closed"] == 0


@pytest.mark.parametrize("triaged_to_queue", [False, True])
def test_progress_prints_automatic_queue_refusals(
    tmp_project: Path, tmp_path: Path, triaged_to_queue: bool
) -> None:
    data_dir = tmp_path / "selected-data"
    ended_at = time.time() - 60
    title = "Improve the report"
    reason = "weekly task limit reached (1 of 1)"
    with Ledger(data_dir / "helmraiser.db") as ledger:
        task_id = _task(ledger, tmp_project, "report", title, source="scout tests", status="draft")
        path = _seed_scout_result_path(
            ledger, tmp_project, "scout", started_at=ended_at - 10, ended_at=ended_at
        )
        if triaged_to_queue:
            _record_scout_decisions(ledger, tmp_project, "scout", {task_id: "queue"}, at=ended_at)
        path.write_text(
            json.dumps([{"task_id": task_id, "queued": False, "reason": reason}]), encoding="utf-8"
        )

    args = ["progress", str(tmp_project), "--data-dir", str(data_dir)]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    row = {"task_id": task_id, "title": title, "reason": reason}
    if triaged_to_queue:
        assert f"\nWaiting for its turn\n- {title} — {reason}\n" in result.stdout
        assert "Left for a person" not in result.stdout
    else:
        assert f"\nLeft for a person\n- {title} — {reason}\n" in result.stdout
        assert "Waiting for its turn" not in result.stdout

    result = runner.invoke(app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    drafts = json.loads(result.stdout)["drafts"]
    assert drafts["waiting_for_a_turn"] == ([row] if triaged_to_queue else [])
    assert drafts["left_for_a_person"] == ([] if triaged_to_queue else [row])


def test_progress_rejects_html_and_json_together(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("COLUMNS", "120")
    missing = tmp_path / "absent-data"
    result = runner.invoke(
        app,
        ["progress", str(tmp_path), "--data-dir", str(missing), "--html", "--json"],
    )
    assert result.exit_code == 2, result.output
    output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert "Use either --html or --json, not both." in output
    assert not missing.exists()


def test_progress_invalid_input(tmp_project: Path, tmp_path: Path) -> None:
    missing = tmp_path / "absent-data"
    result = runner.invoke(
        app, ["progress", str(tmp_project), "--data-dir", str(missing), "--since", "week", "--json"]
    )
    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout) == {
        "error": "--since must look like 24h, 7d or 30d (got 'week')"
    }
    assert not missing.exists()

    result = runner.invoke(
        app,
        [
            "progress",
            str(tmp_project),
            "--data-dir",
            str(missing),
            "--since",
            "10000000000d",
            "--json",
        ],
    )
    assert result.exit_code == 2, result.output
    assert set(json.loads(result.stdout)) == {"error"}
    assert not missing.exists()

    result = runner.invoke(
        app, ["progress", str(tmp_project), "--data-dir", str(missing), "--json"]
    )
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout) == {"error": "unable to open database file"}
    assert not missing.exists()

    data_dir = tmp_path / "data"
    with Ledger(data_dir / "helmraiser.db"):
        pass
    result = runner.invoke(app, ["progress", str(tmp_path), "--data-dir", str(data_dir), "--json"])
    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout) == {
        "error": f"cannot use the primary Git checkout for {tmp_path}"
    }


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "Supply a project repository or use --write."),
        (["--write", "--html"], "--write cannot be combined with --html or --since."),
        (["--write", "--since", "24h"], "--write cannot be combined with --html or --since."),
    ],
)
def test_progress_write_validation(tmp_path, monkeypatch, args, message) -> None:
    monkeypatch.setenv("COLUMNS", "120")
    missing = tmp_path / "absent-data"
    result = runner.invoke(app, ["progress", "--data-dir", str(missing), *args])
    assert result.exit_code == 2, result.output
    output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert message in output
    assert not missing.exists()


def test_progress_write_empty_default_data_dir(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HELMRAISER_DATA_DIR", str(tmp_path))
    with Ledger(tmp_path / "helmraiser.db"):
        pass

    result = runner.invoke(app, ["progress", "--write", "--json"])
    assert result.exit_code == 0, result.output
    [overview] = json.loads(result.stdout)
    dated, index = map(Path, overview["written"])
    assert overview["project"] is None and overview["error"] is None and overview["skipped"] == []
    assert dated.parent == tmp_path / "reports" and dated.name.startswith("overview-")
    assert index == tmp_path / "reports/index.html"
    original = dated.read_bytes(), dated.stat().st_mtime_ns
    assert index.read_bytes() == original[0]
    text = runner.invoke(app, ["progress", "--write"])
    assert text.exit_code == 0, text.output
    assert text.stdout.splitlines() == ["Overview:", f"  Skipped: {dated}", f"  Skipped: {index}"]
    assert (dated.read_bytes(), dated.stat().st_mtime_ns) == original

    scoped = runner.invoke(app, ["progress", "--write", str(tmp_path / "absent")])
    assert scoped.exit_code == 0, scoped.output
    assert scoped.stdout.strip() == "No active projects."


def _monday_with_sunday_commits(monkeypatch: pytest.MonkeyPatch, *projects: Path) -> None:
    now = int(datetime(2026, 12, 28, 12, tzinfo=UTC).timestamp())
    monkeypatch.setattr(time, "time", lambda: now)
    for project in projects:
        _commit(project, "Work in both windows", now - 86400, amend=True)


def test_progress_write_compares_once_for_daily_weekly_and_overview(
    tmp_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_project
    data_dir = tmp_path / "data"
    _monday_with_sunday_commits(monkeypatch, repo)
    sunday = int(time.time()) - 86400
    _put(repo, "docs/architecture/map.toml", PART + SECOND)
    _put(repo, "src/pkg/a.py", "pass\n")
    _put(repo, "src/pkg/sub/b.py", "pass\n")
    before = _commit(repo, "Establish parts", sunday + 1)
    _put(repo, "src/pkg/a.py", "import src.pkg.sub.b\n")
    after = _commit(repo, "Connect the parts", sunday + 2)
    with Ledger(data_dir / "helmraiser.db") as ledger:
        task = _task(ledger, repo, "connect", "Connect the parts")
        _seed_run(
            ledger, repo, "sunday-run", task, base_commit=before, head_commit=after, delivery="pr"
        )
        _append_event_at(ledger, "sunday-run", sunday + 3, "land", result="merged")

    calls = []
    real_compare = structure_change.compare_structure

    def compare(repo: Path, base: str, tip: str) -> structure_change.StructureResult:
        calls.append((repo, base, tip))
        return real_compare(repo, base, tip)

    monkeypatch.setattr(structure_change, "compare_structure", compare)
    result = runner.invoke(app, ["progress", "--write", "--data-dir", str(data_dir), "--json"])
    assert result.exit_code == 0, result.output
    project, overview = json.loads(result.stdout)
    assert project["project"] == str(repo) and project["error"] is None
    assert overview["project"] is None and overview["error"] is None
    _, daily, weekly = map(Path, project["written"])
    dated, _ = map(Path, overview["written"])
    assert (daily.name, weekly.name, dated.name) == (
        "daily-2026-12-27.html",
        "weekly-2026-W52.html",
        "overview-2026-12-27.html",
    )
    for path in (daily, weekly, dated):
        assert (
            "run <code>sunday-run</code></p></div></details><p>New connection: First → Second</p>"
        ) in path.read_text(encoding="utf-8")
    assert calls == [(repo, before, after)]


def test_progress_write_selected_data_dir_and_project(
    tmp_project, tmp_path, git_init, monkeypatch
) -> None:
    other = tmp_path / "another-project"
    other.mkdir()
    git_init(other)
    _monday_with_sunday_commits(monkeypatch, tmp_project, other)
    data_dir = tmp_path / "data"
    default = tmp_path / "unused-default"
    monkeypatch.setenv("HELMRAISER_DATA_DIR", str(default))
    with Ledger(data_dir / "helmraiser.db") as ledger:
        _task(ledger, tmp_project, "one", "Project one")
        _task(ledger, other, "two", "Project two")

    args = ["progress", "--write", "--data-dir", str(data_dir)]
    result = runner.invoke(app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    entries = json.loads(result.stdout)
    assert [entry["project"] for entry in entries] == [str(other), str(tmp_project), None]
    for entry in entries[:2]:
        assert entry["error"] is None and entry["skipped"] == entry["quiet"] == []
        daily, weekly = map(Path, entry["written"])
        assert daily.parent.parent == weekly.parent.parent == data_dir / "reports"
        assert daily.name.startswith("daily-") and weekly.name.startswith("weekly-")
        assert "<!doctype html>" in daily.read_text(encoding="utf-8")
        assert "<details><summary>Weekly trend</summary>" in weekly.read_text(encoding="utf-8")
    overview = entries[-1]
    dated, index = map(Path, overview["written"])
    assert overview["error"] is None and overview["skipped"] == []
    assert dated.parent == data_dir / "reports" and dated.name.startswith("overview-")
    assert index == data_dir / "reports/index.html"
    assert dated.read_bytes() == index.read_bytes()
    assert not default.exists()

    def no_overview(*args, **kwargs):
        pytest.fail("a repository-scoped write must not attempt the overview")

    monkeypatch.setattr(progress_write, "write_progress_overview", no_overview)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, [*args, tmp_project.name, "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [
        {
            "project": str(tmp_project),
            "written": [],
            "skipped": entries[1]["written"],
            "quiet": [],
            "error": None,
        }
    ]
    text = runner.invoke(app, [*args, str(tmp_project)])
    assert text.exit_code == 0, text.output
    assert text.stdout.splitlines() == [
        f"{tmp_project}:",
        *(f"  Skipped: {path}" for path in entries[1]["written"]),
    ]


@pytest.mark.parametrize("relative", [False, True])
def test_progress_write_prefers_registered_symlink(tmp_project, tmp_path, monkeypatch, relative):
    link = tmp_path / "registered"
    link.symlink_to(tmp_project, target_is_directory=True)
    _monday_with_sunday_commits(monkeypatch, tmp_project)
    data_dir = tmp_path / "data"
    with Ledger(data_dir / "helmraiser.db") as ledger:
        _task(ledger, link, "registered-work", "Registered work")
        _task(ledger, tmp_project, "target-work", "Target work")

    monkeypatch.chdir(tmp_path)
    repo = link.name if relative else str(link)
    result = runner.invoke(
        app, ["progress", "--write", repo, "--data-dir", str(data_dir), "--json"]
    )

    assert result.exit_code == 0, result.output
    [entry] = json.loads(result.stdout)
    assert entry["project"] == str(link)
    assert len(entry["written"]) == 2
    assert set((data_dir / "reports").glob("*/*.html")) == set(map(Path, entry["written"]))
    assert not list((data_dir / "reports").glob("*.html"))


def test_progress_write_reports_quiet_window(
    tmp_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = int(datetime(2026, 12, 28, 12, tzinfo=UTC).timestamp())
    monkeypatch.setattr(time, "time", lambda: now)
    _commit(tmp_project, "Work on Saturday", now - 2 * 86400, amend=True)
    data_dir = tmp_path / "data"
    with Ledger(data_dir / "helmraiser.db") as ledger:
        _task(ledger, tmp_project, "work", "Recent task")
    daily = daily_progress_path(data_dir / "reports", str(tmp_project), date(2026, 12, 27))
    weekly = daily.with_name("weekly-2026-W52.html")
    args = ["progress", "--write", str(tmp_project), "--data-dir", str(data_dir)]

    result = runner.invoke(app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [
        {
            "project": str(tmp_project),
            "written": [str(weekly)],
            "skipped": [],
            "quiet": [str(daily)],
            "error": None,
        }
    ]
    assert weekly.is_file() and not daily.exists()

    text = runner.invoke(app, args)
    assert text.exit_code == 0, text.output
    assert text.stdout.splitlines() == [
        f"{tmp_project}:",
        f"  Skipped: {weekly}",
        f"  Nothing moved: {daily}",
    ]


@pytest.mark.parametrize("registered", [False, True])
def test_progress_write_only_resolves_unregistered_symlink(tmp_project, tmp_path, registered):
    link = tmp_path / "alias"
    link.symlink_to(tmp_project, target_is_directory=True)
    data_dir = tmp_path / "data"
    with Ledger(data_dir / "helmraiser.db") as ledger:
        _task(ledger, tmp_project, "target-work", "Target work")
        if registered:
            task_id = _task(ledger, link, "old-work", "Inactive project")
            with ledger._write() as conn:
                conn.execute("UPDATE tasks SET updated_at = 0 WHERE task_id = ?", (task_id,))

    result = runner.invoke(
        app, ["progress", "--write", str(link), "--data-dir", str(data_dir), "--json"]
    )

    assert result.exit_code == 0, result.output
    projects = [entry["project"] for entry in json.loads(result.stdout)]
    assert projects == ([] if registered else [str(tmp_project)])


def test_progress_write_prints_all_results_before_failing(
    tmp_project, tmp_path, monkeypatch
) -> None:
    missing = tmp_path / "a-missing"
    _monday_with_sunday_commits(monkeypatch, tmp_project)
    data_dir = tmp_path / "data"
    monkeypatch.setenv("HELMRAISER_DATA_DIR", str(data_dir))
    with Ledger(data_dir / "helmraiser.db") as ledger:
        _task(ledger, missing, "one", "Missing checkout")
        _task(ledger, tmp_project, "two", "Healthy checkout")

    result = runner.invoke(app, ["progress", "--write", "--json"])

    assert result.exit_code == 1, result.output
    failed, healthy, overview = json.loads(result.stdout)
    assert failed == {
        "project": str(missing),
        "written": [],
        "skipped": [],
        "quiet": [],
        "error": f"cannot use the primary Git checkout for {missing}",
    }
    assert healthy["project"] == str(tmp_project) and healthy["error"] is None
    assert len(healthy["written"]) == 2
    assert all(Path(path).is_file() for path in healthy["written"])
    assert overview["project"] is None and overview["error"] is None
    assert len(overview["written"]) == 2
    assert all(Path(path).is_file() for path in overview["written"])


def test_progress_write_overview_error_preserves_projects(tmp_project, tmp_path, monkeypatch):
    _monday_with_sunday_commits(monkeypatch, tmp_project)
    data_dir = tmp_path / "data"
    with Ledger(data_dir / "helmraiser.db") as ledger:
        _task(ledger, tmp_project, "work", "Healthy checkout")

    def fail(*args, **kwargs):
        raise RuntimeError("could not publish overview")

    monkeypatch.setattr(progress_write, "write_progress_overview", fail)
    args = ["progress", "--write", "--data-dir", str(data_dir)]
    result = runner.invoke(app, [*args, "--json"])
    assert result.exit_code == 1, result.output
    healthy, overview = json.loads(result.stdout)
    assert healthy["project"] == str(tmp_project) and healthy["error"] is None
    assert len(healthy["written"]) == 2
    assert all(Path(path).is_file() for path in healthy["written"])
    assert overview == {
        "project": None,
        "written": [],
        "skipped": [],
        "error": "could not publish overview",
    }

    text = runner.invoke(app, args)
    assert text.exit_code == 1, text.output
    assert text.stdout.splitlines() == [
        f"{tmp_project}:",
        *(f"  Skipped: {path}" for path in healthy["written"]),
        "Overview:",
        "  Error: could not publish overview",
    ]


def test_progress_write_keeps_project_updated_during_publication(
    tmp_project, tmp_path, monkeypatch
):
    now = int(datetime(2026, 12, 25, 12, tzinfo=UTC).timestamp())
    monkeypatch.setattr(time, "time", lambda: now)
    _commit(tmp_project, "Work on Thursday", now - 86400, amend=True)
    with Ledger(tmp_path / "helmraiser.db") as ledger:
        task = _task(ledger, tmp_project, "work", "Recent task")
        real_replace = Path.replace

        def replace(src: Path, dest: Path) -> Path:
            if dest.name == "daily-2026-12-24.html":
                with ledger._write() as conn:
                    conn.execute(
                        "UPDATE tasks SET updated_at = ? WHERE task_id = ?", (now + 1, task)
                    )
            return real_replace(src, dest)

        monkeypatch.setattr(Path, "replace", replace)
        result = runner.invoke(app, ["progress", "--write", "--data-dir", str(tmp_path), "--json"])
        assert ledger.get_task(task)["updated_at"] == now + 1

    assert result.exit_code == 0, result.output
    project, overview = json.loads(result.stdout)
    daily = Path(project["written"][0])
    reports = tmp_path / "reports"
    dated = reports / "overview-2026-12-24.html"
    assert project["project"] == str(tmp_project) and daily.is_file()
    assert overview["written"] == [str(dated), str(reports / "index.html")]
    assert f'href="{daily.relative_to(reports)}"' in dated.read_text(encoding="utf-8")


def test_progress_write_open_and_discovery_errors(tmp_path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    args = ["progress", "--write", "--data-dir", str(data_dir), "--json"]
    missing = runner.invoke(app, args)
    assert missing.exit_code == 1, missing.output
    assert json.loads(missing.stdout) == {"error": "unable to open database file"}
    assert not data_dir.exists()
    with Ledger(data_dir / "helmraiser.db"):
        pass

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("discovery failed")

    monkeypatch.setattr(progress_write, "write_progress_reports", fail)
    result = runner.invoke(app, args)
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout) == {"error": "discovery failed"}


def test_progress_write_interrupt(tmp_path, monkeypatch) -> None:
    with Ledger(tmp_path / "helmraiser.db"):
        pass
    original = signal.getsignal(signal.SIGTERM)

    def interrupt(ledger, *args, **kwargs):
        assert ledger.read_only
        assert signal.getsignal(signal.SIGTERM) is not original
        raise KeyboardInterrupt

    monkeypatch.setattr(progress_write, "write_progress_reports", interrupt)
    result = runner.invoke(app, ["progress", "--write", "--data-dir", str(tmp_path), "--json"])
    assert result.exit_code == 130, result.output
    assert json.loads(result.stdout) == {"error": "interrupted"}
    assert signal.getsignal(signal.SIGTERM) is original
