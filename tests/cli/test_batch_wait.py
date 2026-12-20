"""Wait on ledger-backed batch jobs without a worker, model calls or job files."""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from helmraiser.cli import app, monitor
from helmraiser.ledger.db import SCHEMA_VERSION, Ledger
from tests.cli.test_wait import seed_run, seed_task
from tests.ledger.test_db import make_v12_ledger

runner = CliRunner()
JOB_ID = "batch-1234abcd"
PAUSE_REASON = "[bold]check the results[/bold]"
ERROR = "[red]invalid input[/red]"


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "data"


@pytest.fixture
def ledger(data_dir: Path):
    with Ledger(data_dir / "helmraiser.db") as db:
        yield db


def invoke(ref: str, data_dir: Path, *args: str, human: bool = False):
    return runner.invoke(
        app, ["wait", ref, "--data-dir", str(data_dir), *([] if human else ["--json"]), *args]
    )


def seed_job(ledger: Ledger, status: str, pause_kind: str | None = None) -> None:
    ledger.create_batch_job(
        {
            "job_id": JOB_ID,
            "priority": 1,
            "model": "openai-codex/judge",
            "provider": "openai-codex",
            "items_total": 2,
            "concurrency": 1,
            "estimate": {"cost_usd": 0.5},
            "options": {},
        }
    )
    if status != "queued":
        assert ledger.claim_batch_job(JOB_ID, 3456)
    ledger.set_batch_items(JOB_ID, done=1, failed=0)
    ledger.record_batch_call(
        JOB_ID, "item-1", "openai-codex/judge", tokens_in=30, tokens_out=5, cost_usd=0.25, ok=True
    )
    if status not in ("queued", "running"):
        assert ledger.move_batch_job(
            JOB_ID,
            status,
            pause_kind=pause_kind,
            pause_reason=PAUSE_REASON if status == "paused" else None,
            error=ERROR if status == "failed" else None,
        )


@pytest.mark.parametrize("until", ["attention", "end"])
@pytest.mark.parametrize(
    "status,pause_kind,attention_code,end_code",
    [
        ("done", None, 0, 0),
        ("failed", None, 1, 1),
        ("cancelled", None, 1, 1),
        ("queued", None, 124, 124),
        ("running", None, 124, 124),
        ("paused", "owner", 0, 124),
        ("paused", "limit", 0, 124),
        ("paused", "system", 0, 124),
        ("paused", "quota", 124, 124),
        ("paused", "usage", 124, 124),
    ],
)
def test_batch_wait_outcomes(ledger, data_dir, status, pause_kind, attention_code, end_code, until):
    seed_job(ledger, status, pause_kind)
    code = attention_code if until == "attention" else end_code

    result = invoke(JOB_ID, data_dir, "--until", until, "--timeout", "0")

    assert result.exit_code == code, result.output
    row = json.loads(result.stdout)
    assert not result.stderr
    assert row["job_id"] == JOB_ID
    assert row["status"] == status
    assert row["model"] == "openai-codex/judge"
    assert row["estimate"] == {"cost_usd": 0.5}
    assert (row["items_done"], row["items_total"], row["calls"], row["cost_usd"]) == (1, 2, 1, 0.25)
    assert row["pause_kind"] == pause_kind
    assert row["pause_reason"] == (PAUSE_REASON if pause_kind else None)
    assert row["error"] == (ERROR if status == "failed" else None)
    assert row["timed_out"] is (code == 124)


@pytest.mark.parametrize(
    "status,pause_kind,code,details",
    [
        (
            "paused",
            "owner",
            0,
            [f"  reason: {PAUSE_REASON}", f"  next: helmraiser batch resume {JOB_ID}"],
        ),
        ("paused", "usage", 124, [f"  reason: {PAUSE_REASON}"]),
        ("failed", None, 1, [f"  reason: {ERROR}"]),
    ],
)
def test_batch_wait_human_result(ledger, data_dir, status, pause_kind, code, details):
    seed_job(ledger, status, pause_kind)

    result = invoke(JOB_ID, data_dir, "--timeout", "0", human=True)

    assert result.exit_code == code, result.output
    lines = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout).splitlines()
    assert lines == [f"{status} {JOB_ID} — 1/2 items, $0.2500", *details]


def test_batch_wait_finishes_after_first_poll(ledger, data_dir, monkeypatch):
    seed_job(ledger, "running")
    first_poll = Event()

    def finish_job():
        assert first_poll.wait(5), "wait never reached its first sleep"
        with Ledger(ledger.db_path) as writer:
            writer.set_batch_items(JOB_ID, done=2, failed=0)
            assert writer.move_batch_job(JOB_ID, "done")

    with ThreadPoolExecutor(max_workers=1) as pool:
        finished = pool.submit(finish_job)

        def sleep(seconds):
            assert not first_poll.is_set(), "expected to sleep only once"
            assert seconds == 1
            first_poll.set()
            finished.result(timeout=5)

        monkeypatch.setattr(monitor, "time", SimpleNamespace(monotonic=lambda: 0, sleep=sleep))
        result = invoke(JOB_ID, data_dir, "--until", "end", "--interval", "1", "--timeout", "10")
        finished.result(timeout=5)

    assert first_poll.is_set()
    assert result.exit_code == 0, result.output
    row = json.loads(result.stdout)
    assert row["status"] == "done"
    assert row["items_done"] == 2
    assert row["timed_out"] is False


@pytest.mark.parametrize("pause_kind,until", [("quota", "attention"), ("owner", "end")])
def test_batch_wait_deadline(ledger, data_dir, monkeypatch, pause_kind, until):
    seed_job(ledger, "paused", pause_kind)
    sleeps = []

    def sleep(seconds):
        assert len(sleeps) < 3, "wait went past its deadline"
        sleeps.append(seconds)

    monkeypatch.setattr(
        monitor, "time", SimpleNamespace(monotonic=lambda: sum(sleeps), sleep=sleep)
    )
    result = invoke(JOB_ID, data_dir, "--until", until, "--interval", "1", "--timeout", "2.5")

    assert result.exit_code == 124, result.output
    assert json.loads(result.stdout)["timed_out"] is True
    assert sleeps == [1, 1, 0.5]


def test_batch_wait_interrupt(ledger, data_dir, monkeypatch):
    seed_job(ledger, "queued")

    def interrupt(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(monitor, "time", SimpleNamespace(sleep=interrupt))
    result = invoke(JOB_ID, data_dir)

    assert result.exit_code == 130
    assert result.stdout == result.stderr == ""


def test_batch_wait_resolution(ledger, data_dir, tmp_path):
    result = invoke(JOB_ID, data_dir, "--timeout", "0")
    assert result.exit_code == 2
    assert json.loads(result.stdout) == {
        "error": f"unknown ref: {JOB_ID}; expected run id, task id (short id or <project-key>:<id>), "
        "or unique run prefix"
    }

    task_id = seed_task(ledger, tmp_path, status="landed")
    run_id = seed_run(ledger, task_id, run_id=f"{JOB_ID}-synthetic-run", status="landed")
    for ref in ("widget", JOB_ID):
        result = invoke(ref, data_dir, "--timeout", "0")
        assert result.exit_code == 0, result.output
        row = json.loads(result.stdout)
        assert row["task_id"] == task_id
        assert row["run_id"] == run_id

    seed_job(ledger, "done")
    result = invoke(JOB_ID, data_dir, "--timeout", "0")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["job_id"] == JOB_ID


@pytest.mark.parametrize(
    "option,value,error",
    [
        ("--until", "complete", "--until must be attention or end"),
        ("--interval", "0", "--interval must be finite and at least 1 seconds"),
        ("--timeout", "nan", "--timeout must be finite and at least 0 seconds"),
    ],
)
def test_batch_wait_validation(ledger, data_dir, option, value, error):
    seed_job(ledger, "done")
    result = invoke(JOB_ID, data_dir, option, value)
    assert result.exit_code == 2
    assert json.loads(result.stdout) == {"error": f"{JOB_ID}: {error}"}


@pytest.mark.parametrize("corrupt", [False, True])
def test_batch_wait_unreadable_ledger(data_dir, corrupt):
    path = data_dir / "helmraiser.db"
    if corrupt:
        data_dir.mkdir()
        path.write_text("not a database")
    result = invoke(JOB_ID, data_dir)
    assert result.exit_code == 2
    assert json.loads(result.stdout)["error"].startswith(f"{JOB_ID}: cannot read ledger:")
    assert path.exists() is corrupt


def test_batch_wait_version_pending(data_dir):
    data_dir.mkdir()
    path = data_dir / "helmraiser.db"
    make_v12_ledger(path, run_status="running")

    result = invoke(JOB_ID, data_dir)

    assert result.exit_code == 2
    assert json.loads(result.stdout) == {
        "error": (
            f"{JOB_ID}: upgrade_pending: ledger upgrade to version {SCHEMA_VERSION} "
            "pending: opened read-only"
        )
    }
    with Ledger(path, read_only=True) as ledger:
        assert ledger.schema_version == 12
