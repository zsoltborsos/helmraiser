"""Run settlement across the ledger, project state, and run directory."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest

from helmraiser.ledger.rundir import RunDir
from helmraiser.loop.budget import completed_active_minutes
from helmraiser.loop.runner import run_record
from helmraiser.loop.transitions import park_run, settle_run
from helmraiser.storage.state import StateManager


def _record_run(ledger, task, run_id: str, status: str = "running", **fields) -> None:
    ledger.create_run(
        {
            "run_id": run_id,
            "task_id": task.task_id,
            "project": str(task.project),
            "status": status,
            "policy": "review",
            "isolation": "none",
            "model_implement": "a/impl:medium",
            "model_review": "a/review:high",
            "pi_version": "0.87.1",
            **fields,
        }
    )
    ledger.set_task_status(task.task_id, status)


@pytest.mark.parametrize(
    "initial_status, status, state_status, reason, release_lock, options",
    [
        pytest.param(
            "running",
            "awaiting_approval",
            "succeeded",
            None,
            True,
            {"pending_approval": "merge", "active_minutes": 3.0},
            id="runner-park",
        ),
        pytest.param(
            "running",
            "landed",
            "succeeded",
            None,
            True,
            {"active_minutes": 2.5},
            id="runner-land",
        ),
        pytest.param(
            "running",
            "failed",
            "failed",
            "verify_exhausted",
            True,
            {"active_minutes": 4.0},
            id="runner-fail",
        ),
        pytest.param(
            "awaiting_approval",
            "landed",
            "succeeded",
            None,
            False,
            {"pick": False},
            id="approve",
        ),
        pytest.param(
            "awaiting_approval",
            "failed",
            "failed",
            "rejected",
            False,
            {"pick": False},
            id="reject",
        ),
        pytest.param(
            "failed",
            "landed",
            "succeeded",
            None,
            False,
            {
                "ended_at": 1_700_000_060.0,
                "active_minutes": 0.0,
                "summary_note": "Recorded after an outside merge",
                "pick": False,
            },
            id="record-landed",
        ),
        pytest.param(
            "running",
            "aborted",
            "aborted",
            "aborted: no worker alive",
            True,
            {"active_minutes": 0.0},
            id="abort",
        ),
        pytest.param(
            "running",
            "failed",
            "failed",
            "orphaned: worker 42 is gone",
            True,
            {"active_minutes": 0.0},
            id="reconcile",
        ),
    ],
)
def test_settle_run(
    ledger,
    data_dir,
    make_task,
    runtime_dir,
    initial_status,
    status,
    state_status,
    reason,
    release_lock,
    options,
):
    task = make_task()
    run_id = str(uuid4())
    pr_url = "https://github.com/example/project/pull/42"
    _record_run(
        ledger,
        task,
        run_id,
        initial_status,
        started_at=1_700_000_000.0,
        ended_at=options.get("ended_at"),
        pr_url=pr_url,
    )
    state = StateManager(task.project / ".helmraiser" / "state.db")
    state.create_run(run_id, task.id)
    state.update_run_status(
        run_id, {"awaiting_approval": "succeeded"}.get(initial_status, initial_status)
    )
    assert state.acquire_lock(run_id, task.id, os.getpid())
    lock = state.get_lock(task.id)
    rundir = RunDir(run_id, data_dir).create()
    rundir.summary_md.write_text("## Task — old\n\n- worktree: keep\n", encoding="utf-8")
    status_file = runtime_dir / "helmraiser" / "status.json"
    status_file.parent.mkdir()
    status_file.write_text("sentinel", encoding="utf-8")

    settle_run(
        ledger,
        run_id,
        status,
        reason,
        state=state,
        data_dir=data_dir,
        lock_topic=task.id if release_lock else None,
        **options,
    )

    run = ledger.get_run(run_id)
    assert run["status"] == ledger.get_task(task.task_id)["status"] == status
    assert run["failure_reason"] == reason
    assert run["ended_at"] is not None
    if "ended_at" in options:
        assert run["ended_at"] == options["ended_at"]
    assert state.get_run(run_id)["status"] == state_status
    assert state.get_lock(task.id) == (None if release_lock else lock)

    payload = {"status": status, "failure_reason": reason}
    if "active_minutes" in options:
        payload["active_minutes"] = options["active_minutes"]
    (event,) = ledger.events(run_id)
    assert (event["type"], event["source"], event["stage"], event["payload"]) == (
        "run_end",
        "helmraiser",
        None,
        payload,
    )
    (line,) = rundir.events_jsonl.read_text(encoding="utf-8").splitlines()
    mirror = json.loads(line)
    assert (
        mirror["event_type"],
        mirror["agent_id"],
        mirror["source"],
        mirror["stage"],
        mirror["payload"],
    ) == (
        "run_end",
        None,
        "helmraiser",
        None,
        payload,
    )
    summary = rundir.summary_md.read_text(encoding="utf-8").splitlines()
    assert summary[0] == f"## Task — {status}"
    assert "- worktree: keep" in summary
    assert (f"- pr: {pr_url}" in summary) == (status == "landed")
    if "summary_note" in options:
        assert f"- {options['summary_note']}" in summary
    status_json = json.loads(status_file.read_text(encoding="utf-8"))
    assert status_json["awaiting_count"] == (1 if status == "awaiting_approval" else 0)


def test_reviewer_park_transition(ledger, data_dir, make_task, runtime_dir):
    task = make_task()
    run_id = str(uuid4())
    _record_run(ledger, task, run_id, stage="review", started_at=1000.0)
    state = StateManager(task.project / ".helmraiser" / "state.db")
    state.create_run(run_id, task.id)
    state.update_run_status(run_id, "running")
    assert state.acquire_lock(run_id, task.id, os.getpid())
    rundir = RunDir(run_id, data_dir).create()
    rundir.summary_md.write_text("## Task — old\n\n- worktree: keep\n", encoding="utf-8")

    park_run(
        ledger,
        run_id,
        state=state,
        data_dir=data_dir,
        lock_topic=task.id,
        head_commit="saved-head",
        active_minutes=2.5,
        provider="a",
        until=4_000_000_000.0,
        reason="quota",
    )

    run = ledger.get_run(run_id)
    assert run["status"] == ledger.get_task(task.task_id)["status"] == "resuming"
    assert run["stage"] == "review"
    assert run["ended_at"] is run["failure_reason"] is None
    assert run["head_commit"] == "saved-head"
    assert state.get_run(run_id)["status"] == "succeeded"
    assert state.get_lock(task.id) is None
    assert ledger.pending_approval(run_id) is None
    expected = [
        ("run_end", None, {"status": "resuming", "failure_reason": None, "active_minutes": 2.5}),
        (
            "run_parked",
            "review",
            {"stage": "review", "provider": "a", "until": 4e9, "reason": "quota"},
        ),
    ]
    events = ledger.events(run_id)
    assert [(e["type"], e["stage"], e["payload"]) for e in events] == expected
    mirrors = [json.loads(line) for line in rundir.events_jsonl.read_text().splitlines()]
    assert [(e["event_type"], e["stage"], e["payload"]) for e in mirrors] == expected
    assert completed_active_minutes(events, started_at=run["started_at"], ended_at=None) == 2.5
    assert rundir.summary_md.read_text() == "## Task — resuming\n\n- worktree: keep\n"
    status_json = json.loads((runtime_dir / "helmraiser" / "status.json").read_text())
    assert status_json["awaiting_count"] == 0


@pytest.mark.parametrize("existing", [False, True])
def test_settle_run_preserves_pending_approval(ledger, data_dir, make_task, existing):
    task = make_task()
    run_id = str(uuid4())
    _record_run(ledger, task, run_id, "awaiting_approval" if existing else "running")
    if existing:
        ledger.record_approval(run_id, "plan", "pending")
    before = ledger.approvals(run_id)

    settle_run(
        ledger, run_id, "awaiting_approval", state=None, data_dir=data_dir, pending_approval="merge"
    )

    approvals = ledger.approvals(run_id)
    if existing:
        assert approvals == before
    else:
        (approval,) = approvals
        assert (approval["kind"], approval["decision"]) == ("merge", "pending")


def _claim_pair(ledger, task, config):
    experiment_id = ledger.start_experiment(
        "e",
        {"A": {}, "B": {"models": {"implement": {"model": "test/arm-b", "thinking": "high"}}}},
        quota_brake=0.85,
    )
    run_x, run_y = str(uuid4()), str(uuid4())
    ledger.claim_queued_run(
        run_record(task, run_x, pi_version="0.87.1", started_at=1000.0),
        snapshot=task.source_path.read_text(encoding="utf-8"),
        config=config,
        pair={
            "experiment_id": experiment_id,
            "arm_x": "B",
            "arm_y": "A",
            "run": run_record(task, run_y, pi_version="0.87.1", started_at=1000.0),
            "events": [],
        },
    )
    return run_x, run_y


@pytest.mark.parametrize("pick", [True, False])
def test_settle_run_picks_only_when_enabled(ledger, data_dir, make_task, config, pick):
    run_x, run_y = _claim_pair(ledger, make_task(), config)
    ledger.close_run(run_x, "failed", "verify_exhausted")
    ledger.append_event(run_y, "helmraiser", "merge_decision", {"action": "keep"})

    settle_run(
        ledger,
        run_y,
        "awaiting_approval",
        state=None,
        data_dir=data_dir,
        pending_approval="merge",
        pick=pick,
    )

    assert ledger.get_run(run_y)["status"] == "awaiting_approval"
    (approval,) = ledger.approvals(run_y)
    assert (approval["kind"], approval["decision"]) == ("merge", "pending")
    pair = ledger.pair_for_run(run_y)
    events = ledger.events(run_y, types=("run_end", "pair_pick"))
    if pick:
        assert (pair["pick"], pair["decided_by"]) == ("Y", "failure")
        assert [event["type"] for event in events] == ["run_end", "pair_pick"]
    else:
        assert pair["pick"] is None
        assert [event["type"] for event in events] == ["run_end"]


@pytest.mark.parametrize(
    "previous_end, active_minutes, expected",
    [
        pytest.param(True, None, 0.5, id="no-open-segment"),
        pytest.param(False, None, 120.0, id="elapsed-open-segment"),
        pytest.param(False, 0.0, 0.0, id="zero-minute-segment"),
    ],
)
def test_completed_active_minutes_from_settle_events(
    ledger, data_dir, make_task, monkeypatch, previous_end, active_minutes, expected
):
    task = make_task()
    run_id = str(uuid4())
    now = 1000.0
    monkeypatch.setattr("helmraiser.ledger.db.time", SimpleNamespace(time=lambda: now))
    _record_run(ledger, task, run_id)
    ledger.append_event(run_id, "helmraiser", "run_start", {})
    if previous_end:
        now = 1030.0
        settle_run(
            ledger, run_id, "awaiting_approval", state=None, data_dir=data_dir, active_minutes=0.5
        )
    now = 8200.0

    settle_run(
        ledger, run_id, "failed", state=None, data_dir=data_dir, active_minutes=active_minutes
    )

    events = ledger.events(run_id)
    if active_minutes is None:
        assert "active_minutes" not in events[-1]["payload"]
    else:
        assert events[-1]["payload"]["active_minutes"] == 0.0
    run = ledger.get_run(run_id)
    assert (
        completed_active_minutes(events, started_at=run["started_at"], ended_at=run["ended_at"])
        == expected
    )


def test_settle_run_tolerates_summary_oserror(
    ledger, data_dir, make_task, runtime_dir, monkeypatch
):
    task = make_task()
    run_id = str(uuid4())
    _record_run(ledger, task, run_id, "awaiting_approval")
    summary = RunDir(run_id, data_dir).create().summary_md
    before = "## Task — awaiting_approval\n".encode()
    summary.write_bytes(before)

    def fail(*args, **kwargs):
        raise OSError("summary unavailable")

    monkeypatch.setattr("helmraiser.loop.transitions.restamp_summary", fail)
    settle_run(ledger, run_id, "failed", "rejected", state=None, data_dir=data_dir)

    assert ledger.get_run(run_id)["status"] == ledger.get_task(task.task_id)["status"] == "failed"
    assert summary.read_bytes() == before
    status = json.loads((runtime_dir / "helmraiser" / "status.json").read_text(encoding="utf-8"))
    assert status["awaiting_count"] == 0


def test_settle_run_releases_lock_when_state_write_raises(
    ledger, data_dir, make_task, runtime_dir, monkeypatch
):
    task = make_task()
    run_id = str(uuid4())
    _record_run(ledger, task, run_id)
    state = StateManager(task.project / ".helmraiser" / "state.db")
    state.create_run(run_id, task.id)
    assert state.acquire_lock(run_id, task.id, os.getpid())

    def fail(self, run_id, status):
        raise RuntimeError("state write failed")

    monkeypatch.setattr(StateManager, "update_run_status", fail)
    with pytest.raises(RuntimeError, match="state write failed"):
        settle_run(
            ledger,
            run_id,
            "landed",
            state=state,
            data_dir=data_dir,
            lock_topic=task.id,
        )

    assert ledger.get_run(run_id)["status"] == ledger.get_task(task.task_id)["status"] == "landed"
    assert state.get_lock(task.id) is None
    assert ledger.events(run_id) == []
    assert not RunDir(run_id, data_dir).events_jsonl.exists()
    assert not (runtime_dir / "helmraiser" / "status.json").exists()


def test_settle_run_does_not_update_missing_state_row(ledger, data_dir, make_task, monkeypatch):
    task = make_task()
    run_id = str(uuid4())
    _record_run(ledger, task, run_id)
    state_path = task.project / ".helmraiser" / "state.db"

    def fail_update(self, run_id, status):
        pytest.fail("no project state row to update")

    monkeypatch.setattr(StateManager, "update_run_status", fail_update)
    settle_run(ledger, run_id, "landed", state=state_path, data_dir=data_dir, pick=False)

    assert state_path.is_file()
    assert ledger.get_run(run_id)["status"] == "landed"
    (event,) = ledger.events(run_id)
    assert event["type"] == "run_end" and event["payload"]["status"] == "landed"


def test_settle_run_without_state(ledger, data_dir, make_task, runtime_dir):
    task = make_task()
    run_id = str(uuid4())
    _record_run(ledger, task, run_id, "resuming")

    settle_run(
        ledger,
        run_id,
        "aborted",
        "aborted: before it started",
        state=None,
        data_dir=data_dir,
        active_minutes=0.0,
        pick=False,
    )

    assert ledger.get_run(run_id)["status"] == ledger.get_task(task.task_id)["status"] == "aborted"
    (event,) = ledger.events(run_id)
    assert event["type"] == "run_end"
    assert event["payload"] == {
        "status": "aborted",
        "failure_reason": "aborted: before it started",
        "active_minutes": 0.0,
    }
    rundir = RunDir(run_id, data_dir)
    (line,) = rundir.events_jsonl.read_text(encoding="utf-8").splitlines()
    assert json.loads(line)["payload"] == event["payload"]
    assert not rundir.summary_md.exists()
    assert not (task.project / ".helmraiser" / "state.db").exists()
    status = json.loads((runtime_dir / "helmraiser" / "status.json").read_text(encoding="utf-8"))
    assert status["awaiting_count"] == 0


def test_settle_run_can_skip_status_publication(ledger, data_dir, make_task, runtime_dir):
    task = make_task()
    run_id = str(uuid4())
    _record_run(ledger, task, run_id)

    settle_run(ledger, run_id, "aborted", state=None, data_dir=data_dir, publish=False)

    assert ledger.get_run(run_id)["status"] == ledger.get_task(task.task_id)["status"] == "aborted"
    (event,) = ledger.events(run_id)
    assert event["type"] == "run_end"
    assert not (runtime_dir / "helmraiser" / "status.json").exists()


def test_settle_run_unknown_run_is_noop(ledger, data_dir, make_task, runtime_dir):
    task = make_task()
    run_id = str(uuid4())
    state = StateManager(task.project / ".helmraiser" / "state.db")
    state.create_run(run_id, task.id)
    assert state.acquire_lock(run_id, task.id, os.getpid())
    before_run = state.get_run(run_id)
    before_lock = state.get_lock(task.id)
    before_task = ledger.get_task(task.task_id)

    settle_run(
        ledger,
        run_id,
        "awaiting_approval",
        state=state,
        data_dir=data_dir,
        lock_topic=task.id,
        pending_approval="merge",
    )

    assert state.get_run(run_id) == before_run
    assert state.get_lock(task.id) == before_lock
    assert ledger.get_task(task.task_id) == before_task
    assert ledger.get_run(run_id) is None
    assert ledger.events(run_id) == ledger.approvals(run_id) == []
    assert not RunDir(run_id, data_dir).path.exists()
    assert not (runtime_dir / "helmraiser" / "status.json").exists()
