"""Idle availability sampled by the watch worker, without dispatching scouts."""

import pytest

from helmraiser.cli import supervisor
from helmraiser.ledger.db import Ledger
from helmraiser.loop.scout_state import ScoutError
from tests.cli.test_scout_idle_worker import idle_config, idle_worker, worker_options
from tests.cli.test_supervisor import Harness, supervise
from tests.ledger.test_db import make_spec


@pytest.fixture
def idle_project(tmp_path, monkeypatch):
    harness = Harness(Ledger(tmp_path / "data" / "helmraiser.db"))
    harness.now = 100000.0
    project = tmp_path / "project"
    harness.ledger.observe_head(str(project), "head-1", 96000.0)
    monkeypatch.setattr(supervisor, "head_commit", lambda repo: "head-1")

    def no_lens(*args, **kwargs):
        raise ScoutError("no idle scout lens is due")

    monkeypatch.setattr(supervisor, "pick_idle_lens", no_lens)
    return harness, project


@pytest.mark.parametrize("poll, before_gap, after_gap", [(30, 60.0, 180.0), (200, 400.0, 800.0)])
def test_maintenance_stats_idle_accrual_cap(idle_project, poll, before_gap, after_gap):
    harness, project = idle_project
    ledger = harness.ledger
    worker = idle_worker(harness, idle_config(project), poll_s=poll)

    worker._fill()
    assert ledger.idle_seconds(None, now=harness.now) == {}
    for _ in range(2):
        harness.now += poll
        worker._fill()
    assert ledger.idle_seconds(None, now=harness.now) == {str(project): before_gap}
    harness.now += 1000
    worker._fill()
    assert ledger.idle_seconds(None, now=harness.now) == {str(project): after_gap}


def test_maintenance_stats_idle_accrual_resets(idle_project, monkeypatch):
    harness, project = idle_project
    ledger = harness.ledger
    config = idle_config(project)
    idle = config["routing"]["scout"]["idle"]
    worker = idle_worker(harness, config, max_parallel=0)

    def sample(seconds=30):
        harness.now += seconds
        worker._fill()
        return ledger.idle_seconds(None, now=harness.now)

    assert sample() == {}
    assert sample() == {str(project): 30.0}

    task = ledger.upsert_task(make_spec(project), "")
    assert sample() == {str(project): 30.0}
    ledger.set_task_status(task, "landed")
    assert sample() == {str(project): 30.0}
    assert sample() == {str(project): 60.0}

    monkeypatch.setattr(supervisor, "head_commit", lambda repo: "head-2")
    assert sample() == {str(project): 60.0}
    assert sample(3599) == {str(project): 60.0}
    assert sample(1) == {str(project): 60.0}
    assert sample() == {str(project): 90.0}

    ledger.pause_queue("test pause")
    assert sample() == {str(project): 90.0}
    ledger.resume_queue()
    assert sample(1000) == {str(project): 90.0}
    assert sample() == {str(project): 120.0}

    idle["enabled"] = False
    assert sample() == {str(project): 120.0}
    assert sample() == {str(project): 120.0}
    idle["enabled"] = True
    assert sample() == {str(project): 120.0}
    assert sample() == {str(project): 150.0}
    assert harness.scout_spawned == []


def test_maintenance_stats_idle_accrual_watch(idle_project):
    harness, project = idle_project
    ledger = harness.ledger
    data_dir = ledger.db_path.parent
    harness.hooks[65] = lambda: (data_dir / "worker.stop").touch()

    result, _ = supervise(
        ledger, data_dir, harness, **worker_options(harness, idle_config(project))
    )

    assert result.stopped
    assert harness.scout_spawned == []
    assert ledger.idle_seconds(None, now=harness.now) == {str(project): 60.0}
