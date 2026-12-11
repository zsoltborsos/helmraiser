"""Settle a run and its task across the ledger, project state, and run directory."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from helmraiser.ledger.db import Ledger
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
    state: StateManager | None,
    data_dir: Path | None,
    lock_topic: str | None = None,
    pending_approval: str | None = None,
    active_minutes: float | None = None,
    ended_at: float | None = None,
    summary_note: str | None = None,
    pick: bool = True,
    status_errors: list[Exception] | None = None,
) -> None:
    """End or park a run, releasing its lock and publishing the outcome in order.

    Batch callers can collect errors building or writing status.json and finish
    their required actions. Errors from settlement itself are not deferred.
    """
    if not ledger.close_run(run_id, status, failure_reason, ended_at=ended_at):
        return

    # A pick by failure must see the parked run's pending merge approval.
    if pending_approval is not None and ledger.pending_approval(run_id) is None:
        ledger.record_approval(run_id, pending_approval, "pending")

    if state is not None:
        try:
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
    try:
        write_status(ledger, data_dir)
    except Exception as exc:
        if status_errors is None:
            raise
        status_errors.append(exc)
