"""The stdin/stdout adapter for the host-side batch protocol."""

from __future__ import annotations

import json
import os
import signal
from contextlib import suppress
from pathlib import Path
from threading import Lock, Thread, current_thread, main_thread
from typing import TextIO

import typer

host_exec_app = typer.Typer(help="Run a step batch or manage its files on a remote host.")


def _fileno(stream: TextIO) -> int | None:
    try:
        return stream.fileno()
    except (OSError, ValueError):
        return None  # In-memory Typer streams have no descriptor.


def _emit_json(event: dict) -> None:
    out = typer.get_text_stream("stdout")
    try:
        out.write(json.dumps(event) + "\n")
        out.flush()
    except BrokenPipeError:
        fd = _fileno(out)
        if fd is not None:
            # Don't let the interpreter try flushing the same broken fd again at exit.
            with suppress(OSError), open(os.devnull, "wb") as sink:
                os.dup2(sink.fileno(), fd)
        raise


class _StdinWatch:
    def __init__(self) -> None:
        self._lock = Lock()
        self._active = True
        self._eof = False

    def start(self, fd: int) -> None:
        Thread(target=self._watch_stdin, args=(fd,), daemon=True).start()

    def _watch_stdin(self, fd: int) -> None:
        # Bypass Python's buffered stream so a blocked reader holds no lock at shutdown.
        with suppress(OSError):
            while os.read(fd, 4096):
                pass
        with self._lock:
            if self._active:
                self._eof = True
                os.kill(os.getpid(), signal.SIGTERM)

    def disarm(self) -> bool:
        with self._lock:
            self._active = False
            return self._eof


@host_exec_app.command()
def run(root: Path = typer.Option(..., "--root", help="Absolute host state directory")) -> None:
    """Read one batch request and emit JSON lines."""
    stdin = typer.get_text_stream("stdin")
    try:
        request = json.loads(stdin.readline())
        if not isinstance(request, dict):
            raise ValueError("request must be a JSON object")
    except (ValueError, RecursionError) as exc:
        try:
            _emit_json({"event": "result", "ok": False, "error": f"bad_request: {exc}"})
        except BrokenPipeError:
            raise typer.Exit(130) from None
        raise typer.Exit(2) from None

    from helmraiser.loop.host_exec import run_batch
    from helmraiser.loop.shell import ShellCancelled

    fd = _fileno(stdin) if current_thread() is main_thread() else None
    watch: _StdinWatch | None = None

    def emit(event: dict) -> None:
        nonlocal watch
        if event["event"] == "result" and watch is not None and watch.disarm():
            # EOF can race with the final cleanup and the result decision. It wins
            # if the watcher recorded it before this terminal emission.
            if event.get("error") != "disconnected":
                raise ShellCancelled
        _emit_json(event)
        if event["event"] == "phase" and watch is None and fd is not None:
            # The batch's SIGTERM handler and cleanup are active by the first phase.
            watch = _StdinWatch()
            watch.start(fd)

    try:
        code = run_batch(request, root, emit)
    finally:
        if watch is not None:
            watch.disarm()
    raise typer.Exit(code)


@host_exec_app.command()
def fetch(
    run_id: str, root: Path = typer.Option(..., "--root", help="Absolute host state directory")
) -> None:
    """Stream the run's evidence and logs as a gzip tar archive."""
    from helmraiser.loop.host_exec import fetch as fetch_run

    raise typer.Exit(fetch_run(run_id, root, typer.get_binary_stream("stdout")))


@host_exec_app.command()
def drop(
    project: str,
    run_id: str,
    root: Path = typer.Option(..., "--root", help="Absolute host state directory"),
) -> None:
    """Remove an exact run's worktree, run directory and services."""
    from helmraiser.loop.host_exec import drop as drop_run

    raise typer.Exit(drop_run(project, run_id, root))


@host_exec_app.command()
def version() -> None:
    """Print the supported batch protocol version."""
    from helmraiser.loop.host_exec import PROTOCOL

    _emit_json({"protocol": PROTOCOL})
