"""``helmraiser abort`` wiring: ``loop.abort.abort_run`` over the project state."""

import json
import os
from uuid import uuid4

import pytest

from helmraiser.config import save_config
from helmraiser.ledger.db import Ledger
from helmraiser.ledger.rundir import RunDir
from helmraiser.loop.abort import abort_run, abort_runs
from helmraiser.runner.process_control import ProcessIdentity
from helmraiser.storage.state import ProcessLease, StateManager
from helmraiser.task.loader import render_task
from tests.ledger.test_db import make_spec, run_row
from tests.loop.test_experiment_forking import start
from tests.loop.test_pairs import claim_pair, park
from tests.loop.test_reconcile import _dead_pid
from tests.runner.test_abort import FakeProcessController


def _state(project_dir):
    return StateManager(project_dir / ".helmraiser" / "state.db")


def test_unknown_run_returns_false(tmp_path):
    assert abort_run(tmp_path, str(uuid4()), FakeProcessController()) is False


def test_non_canonical_run_id_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="UUID"):
        abort_run(tmp_path, "not-a-uuid", FakeProcessController())


def test_abort_signals_the_leased_process_and_marks_the_run_aborted(tmp_path):
    run_id = str(uuid4())
    (tmp_path / ".helmraiser").mkdir()
    state = _state(tmp_path)
    state.create_run(run_id, "task")
    state.register_process(ProcessLease(run_id, "attempt", 42, 42, "token"))
    controller = FakeProcessController(running=False)

    assert abort_run(tmp_path, run_id, controller) is True

    assert controller.terminated == [ProcessIdentity(42, 42, "token")]
    assert _state(tmp_path).get_run(run_id)["status"] == "aborted"


@pytest.fixture
def _ledger_abort_case(tmp_path, monkeypatch):
    project = tmp_path / "project"
    (project / ".helmraiser").mkdir(parents=True)
    data = tmp_path / "data"
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setenv("HELMRAISER_DATA_DIR", str(data))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    ledger = Ledger(data / "helmraiser.db")
    task = make_spec(project)
    ledger.upsert_task(task, "snapshot")
    run_id = str(uuid4())
    ledger.create_run(run_row(run_id, task.task_id, str(project), "awaiting_approval"))
    ledger.set_task_status(task.task_id, "awaiting_approval")
    state = _state(project)
    state.create_run(run_id, task.id)
    summary = RunDir(run_id, data).create().summary_md
    summary.write_text("## Task — awaiting_approval\n\n- worktree: keep\n")
    return project, ledger, task, run_id, state, summary, runtime


def test_abort_restamps_summary(_ledger_abort_case):
    project, ledger, task, run_id, state, summary, _ = _ledger_abort_case
    assert abort_run(project, run_id, FakeProcessController()) is True
    assert ledger.get_run(run_id)["status"] == "aborted"
    assert ledger.get_task(task.task_id)["status"] == "aborted"
    assert state.get_run(run_id)["status"] == "aborted"
    assert summary.read_text() == "## Task — aborted\n\n- worktree: keep\n"
    (event,) = ledger.events(run_id, types=("run_end",))
    assert event["payload"] == {
        "status": "aborted",
        "failure_reason": "aborted: no worker alive",
        "active_minutes": 0.0,
    }


def test_abort_ignores_summary_oserror(_ledger_abort_case, monkeypatch):
    project, ledger, task, run_id, state, summary, runtime = _ledger_abort_case
    before = summary.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("summary unavailable")

    monkeypatch.setattr("helmraiser.loop.transitions.restamp_summary", fail)
    assert abort_run(project, run_id, FakeProcessController()) is True
    assert ledger.get_run(run_id)["status"] == "aborted"
    assert ledger.get_task(task.task_id)["status"] == "aborted"
    assert state.get_run(run_id)["status"] == "aborted"
    assert summary.read_bytes() == before
    status = json.loads((runtime / "helmraiser" / "status.json").read_text())
    assert status["awaiting_count"] == 0


def test_abort_releases_dead_worker_lock(_ledger_abort_case):
    project, _, task, run_id, state, _, _ = _ledger_abort_case
    state.update_run_status(run_id, "succeeded")
    assert state.acquire_lock(run_id, task.id, _dead_pid())

    assert abort_run(project, run_id, FakeProcessController()) is True

    assert state.get_run(run_id)["status"] == "aborted"
    assert state.get_lock(task.id) is None


def test_abort_ignores_another_runs_lock(_ledger_abort_case):
    project, ledger, task, run_id, state, _, _ = _ledger_abort_case
    ledger.update_run(run_id, status="running")
    other_run_id = str(uuid4())
    ledger.create_run(run_row(other_run_id, task.task_id, str(project), "running"))
    state.create_run(other_run_id, task.id)
    assert state.acquire_lock(other_run_id, task.id, os.getpid())
    other_lease = ProcessLease(other_run_id, "attempt", 42, 42, "token")
    assert state.register_process(other_lease)
    assert state.get_run_lock(run_id) is None
    controller = FakeProcessController(running=False)

    assert abort_run(project, run_id, controller) is True

    assert ledger.get_run(run_id)["status"] == "aborted"
    assert ledger.get_run(other_run_id)["status"] == "running"
    assert state.get_lock(task.id)["run_id"] == other_run_id
    assert state.get_process_lease(other_run_id) == other_lease
    assert controller.terminated == []


@pytest.fixture
def live_pair(tmp_project, tmp_path, configured_config, monkeypatch):
    data_dir = tmp_path / "data"
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("HELMRAISER_DATA_DIR", str(data_dir))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    runtime.mkdir()
    ledger = Ledger(data_dir / "helmraiser.db")
    task = make_spec(tmp_project)
    snapshot = render_task(task)
    task.source_path.parent.mkdir()
    task.source_path.write_text(snapshot, encoding="utf-8")
    ledger.upsert_task(task, snapshot)
    start(ledger)
    pair = claim_pair(ledger, task, configured_config)
    live, unstarted = pair["run_x"], pair["run_y"]
    state = _state(tmp_project)
    topic = f"{task.id}/{live}"
    state.create_run(live, topic)
    assert state.acquire_lock(live, topic, os.getpid())
    state.register_process(ProcessLease(live, "attempt", 42, 42, "token"))
    return ledger, live, unstarted, state, runtime / "helmraiser" / "status.json"


@pytest.mark.parametrize("status_recovers", [False, True])
def test_pair_abort_signals_live_arm_even_when_status_cannot_be_written(
    tmp_project, live_pair, monkeypatch, status_recovers
):
    ledger, live, unstarted, state, status_file = live_pair
    # An atomic status-file replacement fails against a directory, even as root.
    status_file.mkdir(parents=True)
    controller = FakeProcessController(running=False)
    if status_recovers:
        terminate = controller.terminate

        def restore_status_path(identity):
            status_file.rmdir()
            return terminate(identity)

        monkeypatch.setattr(controller, "terminate", restore_status_path)

        assert abort_runs(tmp_project, live, controller) == [unstarted, live]
    else:
        with pytest.raises(IsADirectoryError, match="status.json"):
            abort_runs(tmp_project, live, controller)

    assert controller.terminated == [ProcessIdentity(42, 42, "token")]
    assert state.get_run(live)["status"] == "aborted"
    assert ledger.get_run(live)["status"] == "starting"  # the live worker settles itself
    assert ledger.get_run(unstarted)["status"] == "aborted"
    assert ledger.pair_for_run(live)["pick"] is None
    assert status_file.is_file() == status_recovers


@pytest.mark.parametrize("parked", [False, True], ids=["unstarted-arm", "parked-arm"])
def test_pair_abort_signals_live_arm_before_reporting_invalid_status_config(
    tmp_project, live_pair, parked
):
    ledger, live, other, state, _ = live_pair
    if parked:
        park(ledger, other)
        state.create_run(other, f"other/{other}")
        state.update_run_status(other, "succeeded")
    save_config({"max_runs_per_project": 0})
    controller = FakeProcessController(running=False)

    with pytest.raises(ValueError, match="max_runs_per_project"):
        abort_runs(tmp_project, live, controller)

    assert ledger.get_run(other)["status"] == "aborted"
    assert controller.terminated == [ProcessIdentity(42, 42, "token")]
    assert state.get_run(live)["status"] == "aborted"
    assert ledger.pair_for_run(live)["pick"] is None


@pytest.mark.parametrize("landed", [False, True])
def test_abort_does_not_restamp_without_ledger_transition(_ledger_abort_case, monkeypatch, landed):
    project, ledger, task, run_id, state, summary, _ = _ledger_abort_case
    if landed:
        ledger.finish_run(run_id, "landed")
        ledger.set_task_status(task.task_id, "landed")
        summary.write_text("## Task — landed\n\n- worktree: keep\n")
    else:
        assert state.acquire_lock(run_id, task.id, os.getpid())
    monkeypatch.setattr("helmraiser.storage.state.is_process_alive", lambda pid, token: not landed)
    before_run = ledger.get_run(run_id)
    before = summary.read_bytes()
    assert abort_run(project, run_id, FakeProcessController()) is True
    assert ledger.get_run(run_id) == before_run
    assert summary.read_bytes() == before
