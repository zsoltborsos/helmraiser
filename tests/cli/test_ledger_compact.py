"""The manual compaction command and its maintenance guards."""

import json
import os
import re
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from helmraiser.cli import worker_commands
from helmraiser.cli.app import app
from helmraiser.ledger.db import LIVE_RUN_STATUSES, SCHEMA_VERSION, Ledger, default_db_path
from tests.cli.test_batch_commands import seed_job
from tests.ledger.test_db import make_spec, make_v12_ledger, run_row

_RUN_ID = "test-run"
_TOOL_PAYLOAD = {"result": {"content": [{"type": "text", "text": "some output"}]}}
_SUMMARY = {"result": {"omitted": True, "text_chars": 11, "images": 0}}


def invoke(data_dir: Path, *args: str, as_json: bool = True) -> Result:
    flags = ["--json"] if as_json else []
    return CliRunner().invoke(
        app, ["ledger", "compact", "--data-dir", str(data_dir), *flags, *args]
    )


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "data"


def seed_tool_result(data_dir: Path) -> Path:
    with Ledger(default_db_path(data_dir)) as ledger:
        task = ledger.upsert_task(make_spec(data_dir.parent), "snapshot")
        ledger.create_run(run_row(_RUN_ID, task, str(data_dir.parent), "landed"))
        ledger.append_event(_RUN_ID, "pi", "tool_execution_end", _TOOL_PAYLOAD)
    mirror = data_dir / "runs" / _RUN_ID / "events.jsonl"
    mirror.parent.mkdir(parents=True)
    mirror.write_text(
        json.dumps({"source": "pi", "event_type": "tool_execution_end", "payload": _TOOL_PAYLOAD})
        + "\n",
        encoding="utf-8",
    )
    return mirror


def test_ledger_compact_json(data_dir: Path):
    mirror = seed_tool_result(data_dir)
    db_path = default_db_path(data_dir)
    project = data_dir.parent
    with Ledger(db_path) as ledger:
        draft = ledger.upsert_task(make_spec(project, "draft", status="draft"), "draft snapshot")
        ledger.create_scout(
            {"id": "scout", "project": str(project), "model": "m/scout", "report_path": "/r"}
        )
        ledger.create_scout_draft(draft, "scout", {"title": "Draft"})
        ledger.create_triage_session(
            {
                "id": "triage",
                "scout_id": "scout",
                "project": str(project),
                "model": "m/triage",
                "started_at": 1.0,
            }
        )
        ledger.record_triage_decisions(
            "triage",
            [
                {
                    "task_id": draft,
                    "decision": "report",
                    "reason": "evidence changed",
                    "stale_files": ["tests/changed.py"],
                    "decided_at": 2.0,
                }
            ],
        )
        ledger.finish_triage_session(
            "triage", outcome="succeeded", cost_usd=0.125, tokens_in=10, tokens_out=5, error=None
        )
        session = ledger.get_triage_session("triage")
        decisions = ledger.triage_decisions()
    before = db_path.stat().st_size
    result = invoke(data_dir)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload == {
        "rows_examined": 1,
        "rows_slimmed": 1,
        "rows_unparseable": 0,
        "files_rewritten": 1,
        "bytes_before": before,
        "bytes_after": db_path.stat().st_size,
        "vacuum": "done",
    }
    with Ledger(db_path, read_only=True) as ledger:
        assert ledger.schema_version == 14
        assert ledger.events(_RUN_ID)[0]["payload"] == _SUMMARY
        assert ledger.get_triage_session("triage") == session
        assert ledger.triage_decisions() == decisions
    assert json.loads(mirror.read_bytes())["payload"] == _SUMMARY


@pytest.mark.parametrize(
    ("flags", "vacuum", "files_rewritten"),
    [
        (("--no-vacuum",), "off", 1),
        (("--no-run-files",), "done", 0),
        (("--no-vacuum", "--no-run-files"), "off", 0),
    ],
)
def test_ledger_compact_opt_outs(data_dir: Path, flags, vacuum, files_rewritten):
    mirror = seed_tool_result(data_dir)
    original = mirror.read_bytes()
    result = invoke(data_dir, *flags)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["vacuum"] == vacuum
    assert payload["files_rewritten"] == files_rewritten
    assert payload["rows_slimmed"] == 1
    if files_rewritten:
        assert json.loads(mirror.read_bytes())["payload"] == _SUMMARY
    else:
        assert mirror.read_bytes() == original


def test_ledger_compact_human(data_dir: Path):
    mirror = seed_tool_result(data_dir)
    db_path = default_db_path(data_dir)
    before = db_path.stat().st_size
    result = invoke(data_dir, as_json=False)
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == [
        "Rows examined: 1",
        "Rows slimmed: 1",
        "Rows unparseable: 0",
        "Files rewritten: 1",
        f"Size before: {before / 1_000_000:.2f} MB",
        f"Size after: {db_path.stat().st_size / 1_000_000:.2f} MB",
        "Vacuum: done",
    ]
    assert json.loads(mirror.read_bytes())["payload"] == _SUMMARY


def test_ledger_compact_operational_error(data_dir: Path, monkeypatch):
    def fail_compact(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr("helmraiser.ledger.compact.compact", fail_compact)
    result = invoke(data_dir)
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout) == {"error": "disk I/O error"}


@pytest.fixture
def forbid_compact(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("compaction must not run after a refusal")

    monkeypatch.setattr("helmraiser.ledger.compact.compact", unexpected)


def test_ledger_compact_refuses_running_worker_before_opening_ledger(data_dir: Path, monkeypatch):
    pid = os.getpid()
    worker_commands.write_record({"pid": pid}, data_dir)
    monkeypatch.setattr(worker_commands, "pid_alive", lambda candidate: candidate == pid)
    result = invoke(data_dir, as_json=False)
    assert result.exit_code == 2, result.output
    assert "stop it with helmraiser worker stop" in result.stdout
    assert not default_db_path(data_dir).exists()


@pytest.mark.parametrize("status", sorted(LIVE_RUN_STATUSES))
def test_ledger_compact_refuses_live_runs(data_dir: Path, status: str, forbid_compact):
    path = default_db_path(data_dir)
    with Ledger(path) as ledger:
        task = ledger.upsert_task(make_spec(data_dir.parent), "snapshot")
        ledger.create_run(run_row(_RUN_ID, task, str(data_dir.parent), status))
    result = invoke(data_dir)
    assert result.exit_code == 2, result.output
    assert "stop or wait for live runs" in json.loads(result.stdout)["error"]
    with Ledger(path, read_only=True) as ledger:
        assert ledger.get_run(_RUN_ID)["status"] == status


def test_ledger_compact_refuses_running_batch(data_dir: Path, forbid_compact):
    job = "batch-00000001"
    path = default_db_path(data_dir)
    with Ledger(path) as ledger:
        seed_job(ledger, job)
        assert ledger.claim_batch_job(job, pid=os.getpid())
    result = invoke(data_dir)
    assert result.exit_code == 2, result.output
    assert "stop or wait for running batch jobs" in json.loads(result.stdout)["error"]
    with Ledger(path, read_only=True) as ledger:
        assert ledger.get_batch_job(job)["status"] == "running"


def test_ledger_compact_refuses_pending_upgrade_first(data_dir: Path, forbid_compact):
    data_dir.mkdir()
    path = default_db_path(data_dir)
    make_v12_ledger(path, run_status="running")
    result = invoke(data_dir)
    assert result.exit_code == 2, result.output
    error = json.loads(result.stdout)["error"]
    assert f"ledger upgrade to version {SCHEMA_VERSION} pending: 1 run still running" in error
    assert "resolve the pending upgrade before retrying" in error
    with Ledger(path, read_only=True) as ledger:
        assert ledger.schema_version == 12


def test_ledger_compact_help(monkeypatch):
    monkeypatch.setenv("COLUMNS", "120")
    result = CliRunner().invoke(app, ["ledger", "compact", "--help"])
    assert result.exit_code == 0, result.output
    output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    for option in ("--no-vacuum", "--no-run-files", "--json", "--data-dir"):
        assert option in output
