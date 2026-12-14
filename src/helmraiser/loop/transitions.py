"""Settle a run and its task across the ledger, project state, and run directory."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from helmraiser.ledger.db import RESUMING_RUN_STATUS, Ledger
from helmraiser.ledger.rundir import RunDir, restamp_summary
from helmraiser.loop.pairs import auto_pick
from helmraiser.loop.status import write_status
from helmraiser.storage.state import StateManager

# Ledger status → per-project state.db status (the lease/abort anchor). A run that
# awaits approval has no process left to abort, so it is terminal there.
STATE_STATUS = {
    "landed": "succeeded",
    "failed": "failed",
    "aborted": "aborted",
    "awaiting_approval": "succeeded",
}


def settle_run(
    ledger: Ledger,
    run_id: str,
    status: str,
    failure_reason: str | None = None,
    *,
    state: StateManager | Path | None,
    data_dir: Path | None,
    lock_topic: str | None = None,
    pending_approval: str | None = None,
    active_minutes: float | None = None,
    ended_at: float | None = None,
    summary_note: str | None = None,
    pick: bool = True,
    publish: bool = True,
) -> None:
    """End or park a run; open a project state path only after closing the ledger run."""
    if not ledger.close_run(run_id, status, failure_reason, ended_at=ended_at):
        return

    # A pick by failure must see the parked run's pending merge approval.
    if pending_approval is not None and ledger.pending_approval(run_id) is None:
        ledger.record_approval(run_id, pending_approval, "pending")

    if isinstance(state, Path):
        state = StateManager(state)
    if state is not None:
        try:
            if state.get_run(run_id) is not None:
                state.update_run_status(run_id, STATE_STATUS.get(status, "failed"))
        finally:
            if lock_topic is not None:
                state.release_lock(run_id, lock_topic)

    payload: dict[str, Any] = {"status": status, "failure_reason": failure_reason}
    if active_minutes is not None:
        payload["active_minutes"] = active_minutes
    ledger.append_event(run_id, "helmraiser", "run_end", payload, stage=None)
    rundir = RunDir(run_id, data_dir)
    rundir.event_logger().log(
        "run_end", agent_id=None, source="helmraiser", stage=None, payload=payload
    )

    if pick:
        auto_pick(ledger, run_id)

    current = ledger.get_run(run_id) if status == "landed" else None
    pr_url = str(current["pr_url"]) if current and current.get("pr_url") else None
    try:
        restamp_summary(rundir, status, pr_url=pr_url, note=summary_note)
    except OSError:
        pass
    if publish:
        write_status(ledger, data_dir)


def park_run(
    ledger: Ledger,
    run_id: str,
    *,
    state: StateManager | None,
    data_dir: Path | None,
    lock_topic: str | None,
    head_commit: str | None,
    active_minutes: float,
    provider: str,
    until: float,
    reason: Literal["held", "quota"],
) -> None:
    """Hand review back to the worker without closing the run or asking for approval."""
    try:
        if not ledger.hand_back(run_id, "review"):
            return
        ledger.update_run(run_id, head_commit=head_commit)
        if state is not None and state.get_run(run_id) is not None:
            state.update_run_status(run_id, STATE_STATUS["awaiting_approval"])

        rundir = RunDir(run_id, data_dir)
        logger = rundir.event_logger()
        for event_type, stage, payload in (
            (
                "run_end",
                None,
                {
                    "status": RESUMING_RUN_STATUS,
                    "failure_reason": None,
                    "active_minutes": active_minutes,
                },
            ),
            (
                "run_parked",
                "review",
                {"stage": "review", "provider": provider, "until": until, "reason": reason},
            ),
        ):
            ledger.append_event(run_id, "helmraiser", event_type, payload, stage=stage)
            logger.log(event_type, agent_id=None, source="helmraiser", stage=stage, payload=payload)
        try:
            restamp_summary(rundir, RESUMING_RUN_STATUS)
        except OSError:
            pass
    finally:
        if state is not None and lock_topic is not None:
            state.release_lock(run_id, lock_topic)
    write_status(ledger, data_dir)
