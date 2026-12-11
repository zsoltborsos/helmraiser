"""Batch commands manage snapshots and ledger rows, without calling a model."""

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner, Result

from helmraiser.cli import app
from helmraiser.ledger import db
from helmraiser.ledger.db import Ledger, default_db_path
from helmraiser.pi.adapter import PiJsonAdapter

runner = CliRunner()


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "data"


@pytest.fixture(autouse=True)
def agent_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "pi-agent"
    directory.mkdir()
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(directory))
    return directory


@pytest.fixture(autouse=True)
def forbid_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(*args, **kwargs):
        pytest.fail("a batch management command constructed a model adapter")

    monkeypatch.setattr(PiJsonAdapter, "__init__", unexpected)


def invoke(data_dir: Path, command: str, *args: str, as_json: bool = True) -> Result:
    flags = ["--json"] if as_json else []
    return runner.invoke(app, ["batch", command, "--data-dir", str(data_dir), *flags, *args])


def seed_job(ledger: Ledger, job_id: str, *, priority: int = 2) -> None:
    ledger.create_batch_job(
        {
            "job_id": job_id,
            "priority": priority,
            "model": "provider/id",
            "provider": "provider",
            "items_total": 1,
            "concurrency": 2,
            "estimate": {
                "items": 1,
                "input_tokens": 2,
                "output_tokens": 500,
                "cost_usd": None,
                "price_basis": None,
            },
            "options": {"max_output": 500},
        }
    )


def test_batch_status_missing_ledger(data_dir: Path) -> None:
    result = invoke(data_dir, "status")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"jobs": []}
    result = invoke(data_dir, "status", "batch-00000001")
    assert result.exit_code == 4, result.output
    assert json.loads(result.stdout) == {"error": "unknown batch job: batch-00000001"}
    assert not data_dir.exists()


def test_batch_status_exact_and_newest_first(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Ledger(default_db_path(data_dir)) as ledger:
        times = iter((10, 20, 20))
        monkeypatch.setattr(db, "time", SimpleNamespace(time=lambda: next(times)))
        seed_job(ledger, "batch-00000001", priority=0)
        seed_job(ledger, "batch-00000002", priority=1)
        seed_job(ledger, "batch-00000003", priority=3)
    result = invoke(data_dir, "status")
    assert result.exit_code == 0, result.output
    jobs = json.loads(result.stdout)["jobs"]
    assert [job["job_id"] for job in jobs] == ["batch-00000003", "batch-00000002", "batch-00000001"]
    assert [job["priority"] for job in jobs] == ["low", "high", "critical"]
    exact = invoke(data_dir, "status", "batch-00000002")
    assert exact.exit_code == 0, exact.output
    assert json.loads(exact.stdout) == jobs[1]
    for unknown in ("batch-0000000", "../batch-00000002", "batch-00000004"):
        result = invoke(data_dir, "status", unknown)
        assert result.exit_code == 4, result.output
        assert json.loads(result.stdout) == {"error": f"unknown batch job: {unknown}"}


def test_batch_status_reports_ledger_failure(data_dir: Path) -> None:
    data_dir.mkdir()
    default_db_path(data_dir).write_bytes(b"not a database" * 100)
    result = invoke(data_dir, "status")
    assert result.exit_code == 1, result.output
    assert set(json.loads(result.stdout)) == {"error"}


def test_batch_status_help(data_dir: Path) -> None:
    result = runner.invoke(app, ["batch", "status", "--help"], env={"COLUMNS": "120"})
    assert result.exit_code == 0, result.output
    output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert "--json" in output
    assert "--data-dir" in output
    assert not data_dir.exists()
