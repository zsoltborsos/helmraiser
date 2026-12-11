"""Run settlement across the ledger, project state, and run directory."""

from __future__ import annotations

import json
import os
from uuid import uuid4

import pytest

from helmraiser.ledger.rundir import RunDir
from helmraiser.loop.transitions import settle_run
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
