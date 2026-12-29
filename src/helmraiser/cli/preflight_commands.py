"""``helmraiser preflight``: try a project's commands in the real sandbox before queueing."""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import FrameType
from typing import Any, NoReturn

import typer

from helmraiser.config import load_config
from helmraiser.ledger.db import default_data_dir
from helmraiser.loop.preflight import PreflightBusy, PreflightError, run_preflight

EXIT_ERROR = 1
EXIT_VALIDATION = 2
EXIT_BUSY = 4
EXIT_INTERRUPTED = 130


def fail_check(message: str, *, as_json: bool, code: int) -> NoReturn:
    typer.echo(json.dumps({"error": message}) if as_json else f"Error: {message}")
    raise typer.Exit(code=code)


def collect_commands(run: list[str], command: list[str] | None, *, as_json: bool) -> list[str]:
    commands = list(run)
    if command:
        commands.append(command[0] if len(command) == 1 else shlex.join(command))
    if not commands:
        fail_check(
            "no command: pass --run <cmd> or -- <command…>", as_json=as_json, code=EXIT_VALIDATION
        )
    return commands


def print_preflight_wait(notice: dict[str, Any]) -> None:
    typer.echo(notice["message"], err=True)


def fail_preflight_busy(exc: PreflightBusy, *, as_json: bool) -> NoReturn:
    print_preflight_wait(exc.notice)
    message = str(exc)
    typer.echo(
        json.dumps({"error": message, "busy": exc.notice}) if as_json else f"Error: {message}"
    )
    raise typer.Exit(code=EXIT_BUSY)


@contextmanager
def clean_check_environment(*, without_pythonpath: bool = False) -> Iterator[None]:
    """Keep a caller's Git hook or alias from redirecting worktree commands."""
    try:
        git = subprocess.run(
            ["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True, check=True
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise PreflightError(
            f"could not identify Git's repository-local environment: {exc}"
        ) from exc
    names = git.stdout.splitlines()
    if without_pythonpath:
        names.append("PYTHONPATH")
    saved = {name: os.environ.get(name) for name in names}
    try:
        for name in saved:
            os.environ.pop(name, None)
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _interrupt(_signum: int, _frame: FrameType | None) -> None:
    raise KeyboardInterrupt


def format_check_host(host: dict[str, Any] | None) -> str | None:
    if not host:
        return None
    if host["name"] is None:
        return f"ran locally: {host['fallback']}"
    timings = host["timings"]
    phases = ", ".join(
        f"{phase} {timings[phase]:.1f}s" for phase in ("sync", "setup", "services", "steps")
    )
    return f"ran on {host['name']} in {host['seconds']:.1f}s ({phases})"


def print_check_detail(result: dict[str, Any], *, prefix: str = "  ") -> None:
    for line in result["tail"].splitlines():
        typer.echo(f"{prefix}| {line}")
    for hint in result.get("hints", []):
        typer.echo(f"{prefix}hint: {hint}")


def _print(payload: dict[str, Any]) -> None:
    typer.echo(f"preflight {payload['repo']} at {payload['head'][:12]} in {payload['worktree']}")
    host = payload.get("host")
    if placement := format_check_host(host):
        typer.echo(placement)
    setup = payload["setup"]
    if setup is not None:
        state = "ok" if setup["ok"] else f"exit {setup['exit_code']}"
        typer.echo(f"setup: {state} in {setup['seconds']}s")
        if not setup["ok"]:
            print_check_detail(setup)
    for service in payload["services"]:
        provides = ", ".join(service["provides"])
        typer.echo(f"service: {service['name']} 127.0.0.1:{service['host_port']} ({provides})")
    for command in payload["commands"]:
        typer.echo(f"$ {command['command']}")
        exit_code = command["exit_code"]
        state = "timed out" if exit_code is None else f"exit {exit_code}"
        typer.echo(f"  {state} in {command['seconds']}s ({command['sandbox']})")
        print_check_detail(command)
    for warning in payload["warnings"]:
        typer.echo(f"[warn] {warning}")
    cleanup = ""
    if not host or host["name"] is None:
        cleanup = "; worktree left" if Path(payload["worktree"]).exists() else "; worktree removed"
        if payload["services"]:
            cleanup += ", services stopped"
    total = len(payload["commands"])
    failed = sum(not command["passed"] for command in payload["commands"])
    if payload["error"]:
        typer.echo(f"stopped: {payload['error']}{cleanup}")
    elif failed:
        typer.echo(f"{failed} of {total} commands failed{cleanup}")
    else:
        typer.echo(f"{total} of {total} commands passed{cleanup}")


def preflight(
    repo: Path = typer.Argument(..., help="Repository whose HEAD to try"),
    command: list[str] | None = typer.Argument(
        None, help="After --: one command (a single argument is a shell command line)"
    ),
    run: list[str] = typer.Option([], "--run", help="A shell command to run; repeatable"),
    timeout: int = typer.Option(600, "--timeout", help="Seconds per command"),
    tail: int = typer.Option(40, "--tail", help="Output lines to show per command"),
    no_wait: bool = typer.Option(False, "--no-wait", help="Exit 4 if a check slot is busy"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Run commands as verify would (setup, services, verify sandbox settings) in a throwaway
    worktree of HEAD, with hints for known sandbox failures. Writes nothing to the ledger."""
    commands = collect_commands(run, command, as_json=as_json)
    base = data_dir.expanduser() if data_dir is not None else default_data_dir()

    def progress(message: str) -> None:
        if not as_json and sys.stderr.isatty():
            typer.echo(message, err=True)

    previous = signal.signal(signal.SIGTERM, _interrupt)
    try:
        with clean_check_environment():
            payload = run_preflight(
                repo.expanduser().resolve(),
                commands,
                config=load_config(),
                data_dir=base,
                timeout=timeout,
                tail=tail,
                progress=progress,
                wait=not no_wait,
                on_wait=print_preflight_wait,
            )
    except PreflightBusy as exc:
        fail_preflight_busy(exc, as_json=as_json)
    except PreflightError as exc:
        fail_check(str(exc), as_json=as_json, code=EXIT_ERROR)
    except KeyboardInterrupt:
        fail_check("interrupted; cleaned up", as_json=as_json, code=EXIT_INTERRUPTED)
    finally:
        signal.signal(signal.SIGTERM, previous)
    if as_json:
        typer.echo(json.dumps(payload))
    else:
        _print(payload)
    if not payload["ok"]:
        raise typer.Exit(code=EXIT_ERROR)
