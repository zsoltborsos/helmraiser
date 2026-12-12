"""Manual ledger maintenance commands."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import typer

from helmraiser.cli import commands, worker_commands
from helmraiser.ledger.db import LIVE_RUN_STATUSES, Ledger, default_db_path

ledger_app = typer.Typer(help="Maintain the local ledger with the worker stopped.")


@ledger_app.callback()
def ledger_group() -> None:
    """Maintain the local ledger with the worker stopped."""


@ledger_app.command("compact")
def ledger_compact(
    no_vacuum: bool = typer.Option(False, "--no-vacuum", help="Skip SQLite VACUUM"),
    no_run_files: bool = typer.Option(
        False, "--no-run-files", help="Leave run event mirrors alone"
    ),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Replace historical tool output with summaries and vacuum the ledger."""
    try:
        base = commands._data_dir(data_dir)
        if worker_commands.worker_state(base) == "running":
            commands._fail(
                "worker is running; stop it with helmraiser worker stop",
                as_json=as_json,
                code=commands.EXIT_VALIDATION,
            )
        with Ledger(default_db_path(base)) as ledger:
            if ledger.upgrade_pending:
                commands._fail(
                    f"{ledger.upgrade_pending}; resolve the pending upgrade before retrying",
                    as_json=as_json,
                    code=commands.EXIT_VALIDATION,
                )
            if any(ledger.list_runs(status=status) for status in LIVE_RUN_STATUSES):
                commands._fail(
                    "stop or wait for live runs before compacting the ledger",
                    as_json=as_json,
                    code=commands.EXIT_VALIDATION,
                )
            if ledger.list_batch_jobs(status="running"):
                commands._fail(
                    "stop or wait for running batch jobs before compacting the ledger",
                    as_json=as_json,
                    code=commands.EXIT_VALIDATION,
                )

            from helmraiser.ledger.compact import compact

            result = compact(ledger, base, vacuum=not no_vacuum, run_files=not no_run_files)
    except typer.Exit:  # Typer's Exit can inherit from RuntimeError.
        raise
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        commands._fail(str(exc), as_json=as_json, code=commands.EXIT_ERROR)

    if as_json:
        typer.echo(json.dumps(result))
        return
    typer.echo(
        f"Rows examined: {result['rows_examined']}\n"
        f"Rows slimmed: {result['rows_slimmed']}\n"
        f"Rows unparseable: {result['rows_unparseable']}\n"
        f"Files rewritten: {result['files_rewritten']}\n"
        f"Size before: {result['bytes_before'] / 1_000_000:.2f} MB\n"
        f"Size after: {result['bytes_after'] / 1_000_000:.2f} MB\n"
        f"Vacuum: {result['vacuum']}"
    )
