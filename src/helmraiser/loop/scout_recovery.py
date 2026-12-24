"""Recover scouts whose lifetime locks are no longer held."""

from __future__ import annotations

import fcntl
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from helmraiser.ledger.db import Ledger
from helmraiser.ledger.rundir import RunDir

SCOUT_LOCK_NAME = "scout.lock"
_LEGACY_GRACE_S = 86_400
_FAILURE_REASON = "scout process ended without recording a result"


def recover_dead_scouts(
    ledger: Ledger,
    data_dir: Path,
    *,
    now: float | None = None,
    scope: Callable[[str], bool] | None = None,
) -> list[dict[str, Any]]:
    """Close dead scouts in scope, leaving live and already-settled scouts alone."""
    from helmraiser.cli.commands import WorkerTerminated

    timestamp = time.time() if now is None else now
    entries: list[dict[str, Any]] = []
    for scout in ledger.list_running_scouts():
        scout_id, project = scout["id"], scout["project"]
        entry = {"scout_id": scout_id, "project": project, "action": "error"}
        try:
            if scope is not None and not scope(project):
                continue
            directory = RunDir(scout_id, data_dir).path
            with ExitStack() as stack:
                try:
                    lock = (directory / SCOUT_LOCK_NAME).open("r+b")
                except FileNotFoundError:
                    lock = None
                if lock is not None:
                    stack.enter_context(lock)
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue

                # The scout may have finished between discovery and the lock probe.
                row = ledger.get_scout(scout_id)
                if row is None or row["outcome"] != "running":
                    continue
                if lock is None and timestamp - row["started_at"] <= _LEGACY_GRACE_S:
                    continue
                if not ledger.fail_running_scout(
                    scout_id, ended_at=timestamp, error=_FAILURE_REASON
                ):
                    continue

                entry["action"] = "closed"
                _write_failure_report(directory / "scout.md", scout_id, row["lens"])
        except WorkerTerminated:
            raise
        except Exception as exc:
            entry["error"] = str(exc) or type(exc).__name__
        entries.append(entry)
    return entries


def _write_failure_report(report: Path, scout_id: str, lens: str) -> None:
    report.parent.parent.mkdir(parents=True, exist_ok=True)
    report.parent.mkdir(mode=0o700, exist_ok=True)
    try:
        handle = report.open("x", encoding="utf-8")
    except FileExistsError:
        return
    with handle:
        handle.write(f"# Scout {scout_id}\n\nLens: {lens}\n\n## Failure\n\n{_FAILURE_REASON}\n")
