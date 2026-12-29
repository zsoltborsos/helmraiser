"""``/bin/bash -o pipefail -c`` runner shared by setup, verify and evidence steps.

With a ``wrap`` (process isolation's command sandbox settings) the bash argv runs inside srt
with stdin on ``/dev/null``: an inherited descriptor is outside srt's socket filter.

A command longer than ``SCRIPT_THRESHOLD`` bytes runs from a script file in ``/tmp``
(writable and readable in the command sandbox) instead of ``-c``: srt and the service relay
quote the command into one shell argument, which Linux caps at 128 KiB.

Each command leads its own process group. A timeout or an interrupt stops the whole group,
SIGTERM first: srt killed outright leaves its host-side socat bridge running.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from helmraiser.isolation.placeholders import PlaceholderCleanupError, remove_placeholders
from helmraiser.isolation.retry import SandboxLaunch
from helmraiser.ledger.event_logger import EventLogger
from helmraiser.runner.process_control import PosixProcessController, ProcessController

# Turns the bash argv into the sandboxed argv (``srt --settings <file> -- ...``).
Wrap = Callable[[list[str]], list[str]]

# Where a verify / evidence step ran: inside srt, unsandboxed (``isolation: none``),
# or unconfined because the step says ``sandbox: host``.
SANDBOX_SRT = "srt"
SANDBOX_NONE = "none"
SANDBOX_HOST = "host"
UNCONFINED_NOTE = "ran unconfined (sandbox: host)"
SCRIPT_THRESHOLD = 4096
# How long a stopped command gets between SIGTERM and SIGKILL.
STOP_GRACE_SECONDS = 5.0
_CONTROLLER: ProcessController = PosixProcessController()
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


class ShellCancelled(BaseException):
    """An opt-in interruption, not a failed shell command."""


class ShellCancellation:
    """Defer a signal-triggered cancellation except while waiting for a child."""

    def __init__(self) -> None:
        self.cancelled = self._waiting = False

    def request(self) -> None:
        if not self.cancelled:
            self.cancelled = True
            if self._waiting:
                raise ShellCancelled

    def check(self) -> None:
        if self.cancelled:
            raise ShellCancelled

    @contextmanager
    def activate(self) -> Iterator[None]:
        token = _CANCELLATION.set(self)
        try:
            yield
        finally:
            _CANCELLATION.reset(token)

    def _wait(self, proc: subprocess.Popen[str], timeout: float) -> tuple[str, str]:
        try:
            self._waiting = True
            self.check()  # Handles a request that arrived in Popen or __enter__.
            return proc.communicate(timeout=timeout)
        finally:
            self._waiting = False


_CANCELLATION: ContextVar[ShellCancellation | None] = ContextVar("shell_cancellation", default=None)


@dataclass(frozen=True)
class ShellResult:
    exit_code: int | None  # None when the command timed out or could not start
    seconds: float
    output: str  # stdout + stderr
    timed_out: bool = False
    error: str | None = None


def _strip_ansi(text: str) -> str:
    return _ANSI_ESCAPE.sub("", text)


def tail_lines(text: str, lines: int) -> str:
    return "\n".join(text.rstrip().splitlines()[-lines:]) if lines > 0 else ""


def step_sandbox(step_sandbox: str | None, wrap: Wrap | None) -> str:
    """``host`` for a ``sandbox: host`` step, else ``srt`` with a wrap, else ``none``."""
    if step_sandbox == SANDBOX_HOST:
        return SANDBOX_HOST
    return SANDBOX_SRT if wrap is not None else SANDBOX_NONE


def run_shell(
    command: str, cwd: Path, timeout: int, env: dict[str, str], wrap: Wrap | None = None
) -> ShellResult:
    started = time.monotonic()
    script: str | None = None
    if len(command.encode("utf-8")) > SCRIPT_THRESHOLD:
        fd, script = tempfile.mkstemp(prefix="helmraiser-step-", suffix=".sh", dir="/tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(command)
        argv = ["/bin/bash", "-o", "pipefail", script]
    else:
        argv = ["/bin/bash", "-o", "pipefail", "-c", command]
    try:
        return _run(argv, cwd, timeout, env, wrap, started)
    finally:
        if script is not None:
            os.unlink(script)


def _stop_group(proc: subprocess.Popen[str]) -> None:
    """Stop the command's process group. The leader is reaped only after the SIGKILL, so
    its PID cannot be reused in between."""
    if proc.returncode is not None:
        return
    identity = _CONTROLLER.identify(proc.pid)
    _CONTROLLER.terminate(identity)
    deadline = time.monotonic() + STOP_GRACE_SECONDS
    while time.monotonic() < deadline:
        if os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None:
            break
        time.sleep(0.02)
    _CONTROLLER.kill(identity)
    proc.wait()


def _communicate(
    argv: list[str], cwd: Path, timeout: float, env: dict[str, str], stdin: int | None
) -> subprocess.CompletedProcess[str]:
    """``subprocess.run`` with captured output, but stopping the whole process group."""
    cancellation = _CANCELLATION.get()
    if cancellation is not None:
        cancellation.check()
    try:
        with subprocess.Popen(
            argv,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            stdin=stdin,
            start_new_session=True,
        ) as proc:
            try:
                if cancellation is None:
                    stdout, stderr = proc.communicate(timeout=timeout)
                else:
                    stdout, stderr = cancellation._wait(proc, timeout)
            except BaseException:
                if cancellation is not None:
                    cancellation._waiting = False
                _stop_group(proc)
                raise
        return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)
    finally:
        # A timeout and a disconnect may race; honor the latter only after reaping.
        if cancellation is not None:
            cancellation.check()


def _wrap_step(argv: list[str], wrap: Wrap | None) -> tuple[list[str], SandboxLaunch | None]:
    if wrap is None:
        return argv, None
    launch = wrap(argv)
    if isinstance(launch, SandboxLaunch):
        start = launch.index("--") + 1
        if launch[start:] != argv:
            # With services the sandbox starts the relay bootstrap, not the step.
            # Put this guard around the step and wrap it again so the outer guard
            # still protects mount retries. Neither exit 125 nor stderr proves
            # whether the bootstrap reached the command.
            launch[start:] = argv
            guarded_step = launch.guarded_argv()[start:]
            return wrap(guarded_step), launch
    return launch, None


def _run(
    argv: list[str],
    cwd: Path,
    timeout: int,
    env: dict[str, str],
    wrap: Wrap | None,
    started: float,
) -> ShellResult:
    for attempt in range(2):
        launch: list[str] | None = None
        step_guard: SandboxLaunch | None = None
        try:
            launch, step_guard = _wrap_step(argv, wrap)
            remaining = timeout if attempt == 0 else timeout - (time.monotonic() - started)
            if remaining <= 0:
                return ShellResult(None, round(time.monotonic() - started, 3), "", timed_out=True)
            proc = _communicate(
                launch.guarded_argv() if isinstance(launch, SandboxLaunch) else launch,
                cwd,
                remaining,
                env,
                subprocess.DEVNULL if wrap is not None else None,
            )
            if attempt == 0 and isinstance(launch, SandboxLaunch):
                path = launch.retry_path(proc.returncode, proc.stdout, proc.stderr)
                if path is not None:
                    launch.record_retry(path)
                    continue
            error = None
            if proc.returncode != 0:
                if isinstance(launch, SandboxLaunch) and not launch.marker.exists():
                    error = "the sandbox did not start"
                elif step_guard is not None and not step_guard.marker.exists():
                    error = "the service relay did not start"
            return ShellResult(
                proc.returncode,
                round(time.monotonic() - started, 3),
                _strip_ansi(proc.stdout + proc.stderr),
                error=error,
            )
        except subprocess.TimeoutExpired as exc:
            output = (exc.stdout or b"").decode("utf-8", errors="replace") if exc.stdout else ""
            output += (exc.stderr or b"").decode("utf-8", errors="replace") if exc.stderr else ""
            return ShellResult(
                None, round(time.monotonic() - started, 3), _strip_ansi(output), timed_out=True
            )
        except OSError as exc:
            return ShellResult(None, round(time.monotonic() - started, 3), str(exc), error=str(exc))
        finally:
            if step_guard is not None:
                step_guard.cleanup()
            if isinstance(launch, SandboxLaunch):
                launch.cleanup()
                names = []
                try:
                    names = remove_placeholders(cwd)
                except PlaceholderCleanupError as exc:
                    names = exc.removed_names
                except (OSError, subprocess.SubprocessError):
                    pass  # Cleanup must not replace the command's result.
                if names:
                    EventLogger(launch.settings_path.parent).log(
                        "sandbox_placeholders_removed",
                        kind=launch.kind,
                        cwd=str(cwd),
                        names=names,
                    )
    raise AssertionError("sandbox launch attempts exhausted")
