"""Settle a run and its task across the ledger, project state, and run directory."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from helmraiser.ledger.db import Ledger
from helmraiser.ledger.rundir import RunDir, restamp_summary
from helmraiser.loop.budget import completed_active_minutes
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
    status_errors: list[OSError] | None = None,
) -> None:
    """End or park a run, releasing its lock and publishing the outcome in order.

    If supplied, collect status publication errors for the caller to report after
    processing the rest of its batch. Other error handling is unchanged.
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

    # Record-landed preserves the old end time. Legacy abort/reconcile could leave
    # an open segment; a minutes-free end today would count the entire wait to land.
    if active_minutes is None and ended_at is not None:
        segments = ledger.events(run_id, types=("run_start", "run_resume", "run_end"))
        if segments and segments[-1]["type"] != "run_end":
            run = ledger.get_run(run_id)
            if run is not None:
                started_at = float(run["started_at"])
                previously_counted = completed_active_minutes(
                    segments, started_at=started_at, ended_at=ended_at
                )
                completed_minutes = completed_active_minutes(
                    segments, started_at=started_at, ended_at=None
                )
                active_minutes = previously_counted - completed_minutes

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
    except OSError as exc:
        if status_errors is None:
            raise
        status_errors.append(exc)
