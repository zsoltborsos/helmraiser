"""Admit preflight checks and report slot occupancy within a data directory."""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO
from uuid import uuid4

from helmraiser.utils.process import is_process_alive, process_start_token

CHECK_POLL_SECONDS = 1.0
_LEGACY_ACTIVE_CHECK = "preflight.active.json"


class PreflightError(Exception):
    """Preflight cannot start."""


class PreflightBusy(Exception):
    """Preflight could not get a slot without waiting."""

    def __init__(self, notice: dict[str, Any]) -> None:
        self.notice = notice
        super().__init__(notice["message"])


def _read_live_check(path: Path) -> dict[str, Any] | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(record, dict):
        return None
    pid = record.get("pid")
    token = record.get("process_start_token")
    repo = record.get("repo")
    started_at = record.get("started_at")
    if (
        type(pid) is not int
        or not 0 < pid < 2**22  # Linux's maximum pid_max is 2**22, exclusive.
        or not isinstance(token, str)
        or not token
        or not isinstance(repo, str)
        or not repo
        or type(started_at) not in (int, float)
        or (isinstance(started_at, float) and not math.isfinite(started_at))
    ):
        return None
    try:
        if not is_process_alive(pid, token):
            return None
    except UnicodeDecodeError:
        return None  # A process name need not be UTF-8; the token could not be verified.
    # An unreaped process retains its PID and start token, but has released the lock.
    try:
        stat = (Path("/proc") / str(pid) / "stat").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError:
        return record  # As with the liveness helper, unreadable metadata is not proof of exit.
    state = stat.rpartition(b")")[2].split(maxsplit=1)
    return None if state and state[0] in (b"Z", b"X") else record


def active_checks(data_dir: Path) -> list[dict[str, Any]]:
    """Read all live checks, oldest first, without taking a lock or changing files."""
    checks = [
        record
        for path in sorted(data_dir.glob("preflight.active*.json"))
        if (record := _read_live_check(path)) is not None
    ]
    return sorted(checks, key=lambda record: record["started_at"])


def active_check(data_dir: Path) -> dict[str, Any] | None:
    """Return the earliest live check, if any."""
    checks = active_checks(data_dir)
    return checks[0] if checks else None


def _open_lock(path: Path) -> TextIO:
    try:
        return path.open("a")
    except OSError as exc:
        raise PreflightError(f"cannot open preflight lock {path}: {exc}") from exc


def _try_lock(lock: TextIO) -> bool:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    except OSError as exc:
        raise PreflightError(f"cannot acquire preflight lock {lock.name}: {exc}") from exc
    return True


def _wait_notice(reason: str, record: dict[str, Any] | None, why: str) -> dict[str, Any]:
    holder = None
    details = ""
    if record is not None:
        # Old records are read as-is; a corrupt timestamp need not prevent a check from waiting.
        try:
            started = datetime.fromtimestamp(record["started_at"], UTC)
        except (OverflowError, OSError, ValueError):
            pass
        else:
            iso = started.isoformat().removesuffix("+00:00") + "Z"
            holder = {
                "pid": record["pid"],
                "project": record["repo"],
                "task": record.get("task"),
                "started_at": iso,
            }
            minutes = max(0, int((time.time() - record["started_at"]) // 60))
            details = f"project {holder['project']}, task {holder['task'] or '-'}, "
            details += f"started {iso} ({minutes}m ago); "
    return {
        "reason": reason,
        "holder": holder,
        "message": f"waiting for another preflight check: {details}{why}",
    }


@contextmanager
def _check_slot(
    data_dir: Path,
    repo: Path,
    *,
    max_checks: int,
    task: str | None = None,
    wait: bool = True,
    on_wait: Callable[[dict[str, Any]], None] | None = None,
) -> Iterator[dict[str, Any] | None]:
    repo = repo.resolve()
    # Match the remote project key without importing the remote execution stack.
    basename = re.sub(r"[^A-Za-z0-9._-]", "-", repo.name) or "project"
    if not basename[0].isalnum():
        basename = f"project-{basename}"
    digest = hashlib.sha1(str(repo).encode()).hexdigest()[:10]
    project_lock = data_dir / f"preflight-{basename}-{digest}.lock"
    admission_lock = data_dir / "preflight.lock"
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PreflightError(f"cannot open preflight lock {project_lock}: {exc}") from exc

    notice: dict[str, Any] | None = None
    wait_started = 0.0

    def report_wait(reason: str, record: dict[str, Any] | None, why: str) -> None:
        nonlocal notice, wait_started
        wait_started = time.monotonic()
        notice = _wait_notice(reason, record, why)
        if not wait:
            raise PreflightBusy(notice)
        if on_wait is not None:
            on_wait(notice)

    # Lock order is always project, then admission. Close to release; never unlink lock files.
    with _open_lock(project_lock) as lock:
        while not _try_lock(lock):
            if notice is None:
                holder = next((c for c in active_checks(data_dir) if c["repo"] == str(repo)), None)
                why = (
                    "another check is running for this project"
                    if holder is not None
                    else "the other check for this project is still waiting for a slot"
                )
                report_wait("project", holder, why)
            time.sleep(CHECK_POLL_SECONDS)

        active = pending = None
        completed = False
        try:
            while True:
                with _open_lock(admission_lock) as admission:
                    acquired = _try_lock(admission)
                    if acquired:
                        checks = active_checks(data_dir)
                        if len(checks) < max_checks:
                            pid = os.getpid()
                            active = data_dir / f"preflight.active.{pid}-{uuid4().hex}.json"
                            pending = active.with_name(f".{active.name}.tmp")
                            try:
                                record = {
                                    "pid": pid,
                                    "process_start_token": process_start_token(pid),
                                    "repo": str(repo),
                                    "started_at": time.time(),
                                    "task": task,
                                }
                                pending.write_text(json.dumps(record), encoding="utf-8")
                                pending.replace(active)
                            except (OSError, IndexError, UnicodeDecodeError) as exc:
                                raise PreflightError(
                                    f"cannot publish preflight check {active}: {exc}"
                                ) from exc
                            break
                if notice is None:
                    # An older snapshot can hold the admission lock for its whole check.
                    legacy = None
                    if not acquired:
                        checks = active_checks(data_dir)
                        legacy = _read_live_check(data_dir / _LEGACY_ACTIVE_CHECK)
                    holder = legacy or (checks[0] if checks else None)
                    why = f"{len(checks)} running, cap {max_checks}"
                    if not acquired:
                        why = f"machine admission lock is held ({why})"
                    report_wait("machine", holder, why)
                time.sleep(CHECK_POLL_SECONDS)

            yield (
                {
                    "seconds": time.monotonic() - wait_started,
                    "reason": notice["reason"],
                    "holder": notice["holder"],
                }
                if notice is not None
                else None
            )
            completed = True
        finally:
            # The replace may have succeeded even if publication was interrupted.
            try:
                if active is not None:
                    active.unlink(missing_ok=True)
            except OSError:
                if completed:
                    raise  # Don't hide cleanup failure unless another error is already in flight.
            finally:
                if pending is not None:
                    with suppress(OSError):
                        pending.unlink(missing_ok=True)
