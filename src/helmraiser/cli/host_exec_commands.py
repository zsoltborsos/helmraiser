"""The stdin/stdout adapter for the host-side batch protocol."""

from __future__ import annotations

import json
from pathlib import Path

import typer

from helmraiser.loop.host_exec import PROTOCOL, run_batch
from helmraiser.loop.host_exec import drop as drop_run
from helmraiser.loop.host_exec import fetch as fetch_run

host_exec_app = typer.Typer(help="Run a step batch or manage its files on a remote host.")


def _emit_json(event: dict) -> None:
    out = typer.get_text_stream("stdout")
    out.write(json.dumps(event) + "\n")
    out.flush()


@host_exec_app.command()
def run(root: Path = typer.Option(..., "--root", help="Absolute host state directory")) -> None:
    """Read one batch request and emit JSON lines."""
    stdin = typer.get_text_stream("stdin")
    try:
        request = json.loads(stdin.readline())
        if not isinstance(request, dict):
            raise ValueError("request must be a JSON object")
    except (ValueError, RecursionError) as exc:
        _emit_json({"event": "result", "ok": False, "error": f"bad_request: {exc}"})
        raise typer.Exit(2) from None
    raise typer.Exit(run_batch(request, root, _emit_json))


@host_exec_app.command()
def fetch(
    run_id: str, root: Path = typer.Option(..., "--root", help="Absolute host state directory")
) -> None:
    """Stream the run's evidence and logs as a gzip tar archive."""
    raise typer.Exit(fetch_run(run_id, root, typer.get_binary_stream("stdout")))


@host_exec_app.command()
def drop(
    project: str,
    run_id: str,
    root: Path = typer.Option(..., "--root", help="Absolute host state directory"),
) -> None:
    """Remove an exact run's worktree, run directory and services."""
    raise typer.Exit(drop_run(project, run_id, root))


@host_exec_app.command()
def version() -> None:
    """Print the supported batch protocol version."""
    _emit_json({"protocol": PROTOCOL})
