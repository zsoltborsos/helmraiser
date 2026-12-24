"""Ledger settlement and lock-based recovery of scouts."""

import select
import signal
import stat
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from helmraiser.ledger.db import Ledger
from helmraiser.loop import scout_recovery
from tests.ledger.test_db import make_spec

DEAD_SCOUT_ERROR = "scout process ended without recording a result"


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


def make_scout_lock(report: Path) -> Path:
    report.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    lock = report.with_name("scout.lock")
    lock.touch()
    return lock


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


def test_recover_after_lock_holder_is_killed(ledger, tmp_path):
    scout_id, report = seed_scout(ledger, tmp_path, tmp_path, 100, lens="docs")
    task_id = seed_draft(ledger, tmp_path, scout_id, "partial-draft")
    before = ledger.get_scout(scout_id)
    draft_before = ledger.get_scout_draft(task_id)
    lock = make_scout_lock(report)
    script = """
import fcntl
import sys

with open(sys.argv[1], 'r+b') as handle:
    fcntl.flock(handle, fcntl.LOCK_EX)
    print('locked', flush=True)
    sys.stdin.buffer.read()
"""
    with subprocess.Popen(
        [sys.executable, "-c", script, str(lock)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as child:
        try:
            assert child.stdout is not None
            assert select.select([child.stdout], [], [], 10)[0], "lock holder never became ready"
            assert child.stdout.readline() == b"locked\n"

            assert scout_recovery.recover_dead_scouts(ledger, tmp_path, now=101) == []
            assert ledger.get_scout(scout_id) == before
            assert not report.exists()
        finally:
            child.kill()
            exit_code = child.wait(timeout=10)
    assert exit_code == -signal.SIGKILL

    assert scout_recovery.recover_dead_scouts(ledger, tmp_path, now=102) == [
        {"scout_id": scout_id, "project": str(tmp_path), "action": "closed"}
    ]
    assert ledger.get_scout(scout_id) == {
        **before,
        "outcome": "failed",
        "ended_at": 102,
        "error": DEAD_SCOUT_ERROR,
        "drafts_written": [task_id],
    }
    assert ledger.get_scout_draft(task_id) == draft_before
    assert ledger.get_task(task_id)["status"] == "draft"
    assert report.read_text(encoding="utf-8") == (
        f"# Scout {scout_id}\n\nLens: docs\n\n## Failure\n\n{DEAD_SCOUT_ERROR}\n"
    )
    assert lock.is_file()
    assert scout_recovery.recover_dead_scouts(ledger, tmp_path, now=103) == []


def test_recover_legacy_scouts_only_after_24_hours_and_in_scope(ledger, tmp_path):
    included, excluded = tmp_path / "included", tmp_path / "excluded"
    young, young_report = seed_scout(ledger, tmp_path, included, 100)
    old, old_report = seed_scout(ledger, tmp_path, included, 99)
    outside, outside_report = seed_scout(ledger, tmp_path, excluded, 98)

    assert scout_recovery.recover_dead_scouts(
        ledger, tmp_path, now=100 + 86_400, scope=lambda project: project == str(included)
    ) == [{"scout_id": old, "project": str(included), "action": "closed"}]

    assert ledger.get_scout(young)["outcome"] == "running"
    assert ledger.get_scout(outside)["outcome"] == "running"
    assert not young_report.parent.exists()
    assert not outside_report.parent.exists()
    assert ledger.get_scout(old)["outcome"] == "failed"
    assert old_report.is_file()
    assert stat.S_IMODE(old_report.parent.stat().st_mode) == 0o700
    assert not old_report.with_name("scout.lock").exists()


def test_recovery_keeps_an_existing_report(ledger, tmp_path):
    scout_id, report = seed_scout(ledger, tmp_path, tmp_path, 100)
    make_scout_lock(report)
    content = b"Existing report\r\n"
    report.write_bytes(content)

    assert scout_recovery.recover_dead_scouts(ledger, tmp_path, now=101) == [
        {"scout_id": scout_id, "project": str(tmp_path), "action": "closed"}
    ]
    assert ledger.get_scout(scout_id)["error"] == DEAD_SCOUT_ERROR
    assert report.read_bytes() == content


def test_recovery_keeps_result_recorded_after_discovery(ledger, tmp_path, monkeypatch):
    scout_id, report = seed_scout(ledger, tmp_path, tmp_path, 100)
    make_scout_lock(report)
    list_running_scouts = ledger.list_running_scouts
    finished = []

    def list_then_finish():
        snapshot = list_running_scouts()
        assert ledger.finish_scout(
            scout_id,
            outcome="succeeded",
            cost_usd=1.5,
            tokens_in=50,
            tokens_out=10,
            drafts_written=[],
            ended_at=101,
        )
        finished.append(ledger.get_scout(scout_id))
        return snapshot

    monkeypatch.setattr(ledger, "list_running_scouts", list_then_finish)
    monkeypatch.setattr(
        ledger, "fail_running_scout", lambda *a, **k: pytest.fail("must reread before closing")
    )

    assert scout_recovery.recover_dead_scouts(ledger, tmp_path, now=102) == []
    assert [ledger.get_scout(scout_id)] == finished
    assert ledger.get_scout(scout_id)["outcome"] == "succeeded"
    assert not report.exists()


def test_lock_error_does_not_stop_recovery_of_other_scouts(ledger, tmp_path):
    broken, broken_report = seed_scout(ledger, tmp_path, tmp_path, 100)
    lock = broken_report.with_name("scout.lock")
    lock.mkdir(parents=True)
    dead, dead_report = seed_scout(ledger, tmp_path, tmp_path, 99)
    make_scout_lock(dead_report)

    error, closed = scout_recovery.recover_dead_scouts(ledger, tmp_path, now=101)

    assert error == {
        "scout_id": broken,
        "project": str(tmp_path),
        "action": "error",
        "error": error["error"],
    }
    assert str(lock) in error["error"]
    assert closed == {"scout_id": dead, "project": str(tmp_path), "action": "closed"}
    assert ledger.get_scout(broken)["outcome"] == "running"
    assert not broken_report.exists()
    assert ledger.get_scout(dead)["outcome"] == "failed"
    assert dead_report.is_file()


def test_report_write_error_is_returned_even_when_row_closed(ledger, tmp_path, monkeypatch):
    scout_id, report = seed_scout(ledger, tmp_path, tmp_path, 100)
    make_scout_lock(report)
    open_path = Path.open

    def open_except_report(path, *args, **kwargs):
        if path == report:
            raise PermissionError("cannot write report")
        return open_path(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_except_report)

    assert scout_recovery.recover_dead_scouts(ledger, tmp_path, now=101) == [
        {
            "scout_id": scout_id,
            "project": str(tmp_path),
            "action": "closed",
            "error": "cannot write report",
        }
    ]
    assert ledger.get_scout(scout_id)["error"] == DEAD_SCOUT_ERROR
    assert not report.exists()
