"""``helmraiser probe``: compare commands on the recorded base and head of a run."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import typer
from typer.core import TyperCommand, TyperOption


class _ProbeCommand(TyperCommand):
    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        value_options = {
            name
            for param in self.params
            if isinstance(param, TyperOption) and not param.is_flag
            for name in param.opts
        }
        suffix = []
        tokens = iter(enumerate(args))
        for index, token in tokens:
            if token == "--":
                suffix = args[index + 1 :]
                break
            if token in value_options:
                next(tokens, None)  # A separate option value can itself be '--'.
        leftover = super().parse_args(ctx, args)
        parsed = list(ctx.params.get("command") or ())
        if parsed != suffix:
            from helmraiser.cli.preflight_commands import EXIT_VALIDATION, fail_check

            unexpected = parsed[: len(parsed) - len(suffix)] if len(parsed) > len(suffix) else []
            detail = f": {unexpected[0]!r}" if unexpected else ""
            fail_check(
                f"unexpected command arguments before --{detail}; pass commands with --run or after --",
                as_json=bool(ctx.params.get("as_json")),
                code=EXIT_VALIDATION,
            )
        return leftover


def _read_run(ref: str, data_dir: Path) -> tuple[dict[str, Any], list[str], set[str]]:
    from helmraiser.cli.monitor import _lookup_wait_ref, _WaitRefError
    from helmraiser.ledger.db import Ledger, default_db_path
    from helmraiser.ledger.rundir import RunDir
    from helmraiser.loop.probe import ProbeValidationError
    from helmraiser.utils.markdown import parse_frontmatter

    try:
        with Ledger(default_db_path(data_dir), read_only=True) as ledger:
            try:
                kind, canonical_id = _lookup_wait_ref(ledger, ref)
            except _WaitRefError as exc:
                raise ProbeValidationError(str(exc)) from exc
            if kind == "task":
                row = max(
                    ledger.list_runs(task_id=canonical_id),
                    key=lambda row: (row["started_at"], row["run_id"]),
                    default=None,
                )
            else:
                row = ledger.get_run(canonical_id)
            if row is None:
                message = f"task {ref} has no runs" if kind == "task" else f"unknown run: {ref}"
                raise ProbeValidationError(message)

            landed_heads = {
                str(other["head_commit"])
                for other in ledger.list_runs(project=row["project"], status="landed")
                if other["run_id"] != row["run_id"] and other["head_commit"]
            }
            snapshot = None
            try:
                text = RunDir(str(row["run_id"]), data_dir).task_md.read_text(encoding="utf-8")
                parsed = parse_frontmatter(text)
                if not parsed["error"]:
                    snapshot = parsed["frontmatter"]
            except (OSError, UnicodeError):
                pass
            if snapshot is None:
                task = ledger.get_task(str(row["task_id"]))
                snapshot = parse_frontmatter(str(task["snapshot"]))["frontmatter"] if task else {}
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise ProbeValidationError(f"cannot read ledger: {exc}") from exc

    ignored = [field for field in ("setup", "env") if snapshot.get(field)]
    warnings = []
    if ignored:
        warnings.append(f"Task {' and '.join(ignored)} not used; probe uses only project.toml.")
    return row, warnings, landed_heads


def _command_status(result: dict[str, Any] | None, incomplete: str | None) -> str:
    code = result["exit_code"] if result is not None else None
    seconds = result["seconds"] if result is not None else None
    exit_status = f"exit {code}" if code is not None else "exit -"
    duration = f"{seconds}s" if seconds is not None else "-"
    if incomplete:
        return f"{incomplete} ({exit_status}, {duration})"
    return f"{exit_status} in {duration}"


def _print_probe(payload: dict[str, Any]) -> None:
    from helmraiser.cli.preflight_commands import format_check_host, print_check_detail
    from helmraiser.loop.probe import ProbeOutcome, incomplete_reason

    typer.echo(f"probe {payload['run_id']} ({payload['task_id']}) in {payload['project']}")
    for side in ("base", "head"):
        result = payload[side]
        typer.echo(f"{side} {result['commit']}")
        if placement := format_check_host(result["host"]):
            typer.echo(f"{side}: {placement}")
        if result["error"] is not None:
            typer.echo(f"{side}: stopped: {result['error']}")
        setup = result["setup"]
        if setup is not None and not setup["ok"]:
            print_check_detail(setup, prefix=f"  {side} setup: ")
        for warning in result["warnings"]:
            typer.echo(f"{side}: [warn] {warning}")
    counts = dict.fromkeys(ProbeOutcome, 0)
    for command in payload["commands"]:
        outcome = command["result"]
        counts[outcome] += 1
        line = command["command"].replace("\r", r"\r").replace("\n", r"\n")
        incomplete = {side: incomplete_reason(command[side]) for side in ("base", "head")}
        base_status = _command_status(command["base"], incomplete["base"])
        head_status = _command_status(command["head"], incomplete["head"])
        typer.echo(f"$ {line}: {outcome} (base: {base_status}; head: {head_status})")
        for side in ("base", "head"):
            result = command[side]
            if result is None:
                continue
            if result["error"] is not None:
                typer.echo(f"  {side}: {result['error']}")
            if not result["passed"] or incomplete[side]:
                print_check_detail(result, prefix=f"  {side}: ")
    for warning in payload["warnings"]:
        typer.echo(f"[warn] {warning}")
    for outcome, count in counts.items():
        typer.echo(f"{outcome}: {count}")


def probe(
    ref: str = typer.Argument(
        ...,
        metavar="RUN",
        help="Run id, task id (short id or <project-key>:<id>), or unique run prefix",
    ),
    command: list[str] | None = typer.Argument(
        None, help="After --: one command (a single argument is a shell command line)"
    ),
    run: list[str] = typer.Option([], "--run", help="A shell command to run; repeatable"),
    file: list[str] = typer.Option(
        [], "--file", metavar="PATH[=LOCAL]", help="Put a file on both sides; repeatable"
    ),
    timeout: int = typer.Option(600, "--timeout", help="Seconds per command"),
    tail: int = typer.Option(40, "--tail", help="Output lines to show per command"),
    no_wait: bool = typer.Option(False, "--no-wait", help="Exit 4 if a check slot is busy"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Compare commands on a run's recorded base and head using preflight checks."""
    from helmraiser.cli.preflight_commands import (
        EXIT_ERROR,
        EXIT_INTERRUPTED,
        EXIT_VALIDATION,
        clean_check_environment,
        collect_commands,
        fail_check,
        fail_preflight_busy,
        print_preflight_wait,
    )
    from helmraiser.config import load_config
    from helmraiser.ledger.db import default_data_dir
    from helmraiser.loop.preflight import PreflightBusy, PreflightError, interrupt_on_sigterm
    from helmraiser.loop.probe import ProbeValidationError, run_probe

    def progress(message: str) -> None:
        if not as_json and sys.stderr.isatty():
            typer.echo(message, err=True)

    try:
        with interrupt_on_sigterm():
            if not ref.strip():
                raise ProbeValidationError("run reference must not be blank")
            if any(not line.strip() for line in run) or (command and not command[0].strip()):
                raise ProbeValidationError("command must not be blank")
            commands = collect_commands(run, command, as_json=as_json)
            try:
                data_dir = data_dir.expanduser() if data_dir is not None else default_data_dir()
            except (OSError, RuntimeError) as exc:
                raise ProbeValidationError(str(exc)) from exc
            row, warnings, landed_heads = _read_run(ref, data_dir)
            with clean_check_environment(without_pythonpath=True):
                payload = run_probe(
                    Path(row["project"]),
                    row,
                    commands,
                    files=file,
                    config=load_config(),
                    data_dir=data_dir,
                    timeout=timeout,
                    tail=tail,
                    wait=not no_wait,
                    progress=progress,
                    on_wait=print_preflight_wait,
                    warnings=warnings,
                    landed_heads=landed_heads,
                )
    except ProbeValidationError as exc:
        fail_check(str(exc), as_json=as_json, code=EXIT_VALIDATION)
    except PreflightBusy as exc:
        fail_preflight_busy(exc, as_json=as_json)
    except (PreflightError, OSError, ValueError) as exc:
        fail_check(str(exc), as_json=as_json, code=EXIT_ERROR)
    except KeyboardInterrupt:
        fail_check("interrupted; cleaned up", as_json=as_json, code=EXIT_INTERRUPTED)

    if as_json:
        typer.echo(json.dumps(payload))
    else:
        _print_probe(payload)
    if not payload["ok"]:
        raise typer.Exit(code=EXIT_ERROR)
