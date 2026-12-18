"""Serialize preflight checks that share a data directory and report slot occupancy."""

from __future__ import annotations

import fcntl
import json
import math
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from helmraiser.utils.process import is_process_alive, process_start_token

CHECK_SLOT_WAIT = "waiting for another preflight check"
_ACTIVE_CHECK = "preflight.active.json"


class PreflightError(Exception):
    """Preflight cannot start."""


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


@contextmanager
def _check_slot(data_dir: Path, repo: Path, progress: Callable[[str], None]) -> Iterator[None]:
    lock_path = data_dir / "preflight.lock"
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        lock = lock_path.open("a")
    except OSError as exc:
        raise PreflightError(f"cannot open preflight lock {lock_path}: {exc}") from exc

    # Close to release; never unlink the lock file, as waiters are using the same inode.
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = active_check(data_dir)
            message = CHECK_SLOT_WAIT
            if holder:
                message += f" (pid {holder['pid']}, {holder['repo']})"
            progress(message)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX)
            except OSError as exc:
                raise PreflightError(f"cannot acquire preflight lock {lock_path}: {exc}") from exc
        except OSError as exc:
            raise PreflightError(f"cannot acquire preflight lock {lock_path}: {exc}") from exc

        active = data_dir / _ACTIVE_CHECK
        pending = data_dir / f".{_ACTIVE_CHECK}.tmp"
        completed = False
        try:
            try:
                pid = os.getpid()
                record = {
                    "pid": pid,
                    "process_start_token": process_start_token(pid),
                    "repo": str(repo),
                    "started_at": time.time(),
                }
                pending.write_text(json.dumps(record), encoding="utf-8")
                pending.replace(active)
            except (OSError, IndexError, UnicodeDecodeError) as exc:
                raise PreflightError(f"cannot publish preflight check {active}: {exc}") from exc
            yield
            completed = True
        finally:
            # The replace may have succeeded even if publication was interrupted.
            try:
                active.unlink(missing_ok=True)
            except OSError:
                if completed:
                    raise  # Don't hide cleanup failure unless another error is already in flight.
            finally:
                with suppress(OSError):
                    pending.unlink(missing_ok=True)
