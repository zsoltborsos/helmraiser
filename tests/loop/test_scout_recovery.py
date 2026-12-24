"""Ledger settlement and lock-based recovery of scouts."""

from pathlib import Path
from uuid import uuid4

import pytest

from helmraiser.ledger.db import Ledger
from tests.ledger.test_db import make_spec


@pytest.fixture
def ledger(tmp_path):
    with Ledger(tmp_path / "ledger.db") as ledger:
        yield ledger


def seed_scout(
    ledger: Ledger, data_dir: Path, project: Path, started_at: float, **fields
) -> tuple[str, Path]:
    scout_id = str(uuid4())
    report = data_dir / "runs" / scout_id / "scout.md"
    ledger.create_scout(
        {
            "id": scout_id,
            "project": str(project),
            "model": "a/scout:medium",
            "head_commit": "abc",
            "report_path": str(report),
            "started_at": started_at,
            **fields,
        }
    )
    return scout_id, report


def seed_draft(ledger: Ledger, project: Path, scout_id: str, name: str) -> str:
    task_id = ledger.upsert_task(make_spec(project, name, status="draft"), f"draft {name}")
    ledger.create_scout_draft(task_id, scout_id, {"id": name})
    return task_id


def test_fail_running_scout_preserves_usage_and_uses_its_draft_rows(ledger, tmp_path):
    scout_id, _ = seed_scout(
        ledger,
        tmp_path,
        tmp_path,
        20,
        cost_usd=1.25,
        tokens_in=30,
        tokens_out=7,
        drafts_written=["stale"],
    )
    other_id, _ = seed_scout(ledger, tmp_path, tmp_path, 10)
    second = seed_draft(ledger, tmp_path, scout_id, "second")
    first = seed_draft(ledger, tmp_path, scout_id, "first")
    unrelated = seed_draft(ledger, tmp_path, other_id, "unrelated")
    tasks = ledger.list_tasks()
    drafts = [ledger.get_scout_draft(task_id) for task_id in (second, first, unrelated)]
    before = ledger.get_scout(scout_id)
    other_before = ledger.get_scout(other_id)
    assert ledger.list_running_scouts() == [
        {"id": scout_id, "project": str(tmp_path)},
        {"id": other_id, "project": str(tmp_path)},
    ]

    assert ledger.fail_running_scout(scout_id, ended_at=30, error="dead scout") is True

    assert ledger.get_scout(scout_id) == {
        **before,
        "outcome": "failed",
        "ended_at": 30,
        "error": "dead scout",
        "drafts_written": [first, second],
    }
    assert ledger.get_scout(other_id) == other_before
    assert ledger.list_tasks() == tasks
    assert [ledger.get_scout_draft(task_id) for task_id in (second, first, unrelated)] == drafts


def test_fail_running_scout_cannot_replace_terminal_result(ledger, tmp_path):
    scout_id, _ = seed_scout(ledger, tmp_path, tmp_path, 10)
    assert ledger.finish_scout(
        scout_id,
        outcome="succeeded",
        cost_usd=0.25,
        tokens_in=30,
        tokens_out=7,
        drafts_written=["earlier-result"],
        ended_at=20,
    )
    finished = ledger.get_scout(scout_id)

    assert ledger.fail_running_scout(scout_id, ended_at=30, error="dead scout") is False
    assert ledger.get_scout(scout_id) == finished
    assert ledger.list_running_scouts() == []
