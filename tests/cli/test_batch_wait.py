"""Wait on ledger-backed batch jobs without a worker, model calls or job files."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from helmraiser.cli import app
from helmraiser.ledger.db import Ledger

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
