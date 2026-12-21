import json
import os
import re
import shlex
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from helmraiser.cli.app import app
from helmraiser.ledger.db import Ledger
from helmraiser.task.loader import parse_task
from helmraiser.utils.markdown import serialize_frontmatter
from tests.ledger.test_db import run_row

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
        manual = _task(ledger, repo, "docs", "Document the report")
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
        _task(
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
        _task(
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
        "drafts_reported": 1,
        "drafts_dropped": 1,
        "drafts_auto_closed": 1,
        "runs_landed": 2,
        "runs_in_flight": 1,
        "cost_by_source_usd": {"manual": 0.1, "scout": 0.2},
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
                "title": "Write a follow-up",
                "reason": "Wait for owner input",
                "promote_command": promote,
            }
        ],
        "dropped": [
            {
                "title": "Duplicate idea",
                "class": "duplicate",
                "reason": "Already done",
                "auto_closed": False,
            },
            {
                "title": "Unwanted idea",
                "class": "unwanted",
                "reason": "Closed by triage",
                "auto_closed": True,
            },
        ],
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
    assert "<strong>Build the report</strong>" in html.stdout
    assert f'<a href="{url}">{url}</a>' in html.stdout
    assert "(unwanted) (closed automatically) — Closed by triage" in html.stdout
    assert not default_dir.exists()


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
