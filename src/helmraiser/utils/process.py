"""Process-related utilities."""

import os
from pathlib import Path


def process_start_token(pid: int, proc_root: Path = Path("/proc")) -> str:
    """The kernel start time of ``pid``, which tells it from a later process with the
    same PID. Raises ``OSError`` or ``IndexError`` when it cannot be read."""
    stat = (proc_root / str(pid) / "stat").read_text(encoding="utf-8")
    # The comm field is parenthesized and may contain spaces. Fields after
    # the final ')' begin at field 3; starttime is field 22, index 19 here.
    return stat.rsplit(")", 1)[1].split()[19]


def is_process_alive(pid: int | None, start_token: str | None = None) -> bool:
    """Check if a process is still running by PID and, when ``start_token`` was recorded,
    that the PID has not been reused since. An unreadable start time counts as alive."""
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    if start_token is None:
        return True
    try:
        return process_start_token(pid) == start_token
    except (FileNotFoundError, ProcessLookupError):
        return False
    except (OSError, IndexError):
        return True
