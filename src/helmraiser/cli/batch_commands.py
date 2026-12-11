"""Submit and manage batch jobs without executing them."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NoReturn

import typer
from click.exceptions import UsageError
from typer.core import TyperCommand

from helmraiser.ledger.db import Ledger, default_data_dir, default_db_path
from helmraiser.loop.batch import JOB_ID_PATTERN, UnknownBatchJob, batch_payload

try:
    from typer._click.exceptions import UsageError as TyperUsageError
except ImportError:  # Older Typer versions use external Click.
    _USAGE_ERRORS: tuple[type[UsageError] | type[TyperUsageError], ...] = (UsageError,)
else:
    _USAGE_ERRORS = (UsageError, TyperUsageError)

batch_app = typer.Typer(help="Submit and manage batch jobs.")


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(payload, separators=(",", ":")))
    else:
        typer.echo(json.dumps(payload, indent=2))


def _fail(
    message: str, *, as_json: bool, code: int = 1, block: dict[str, Any] | None = None
) -> NoReturn:
    if as_json:
        payload: dict[str, Any] = {"error": message}
        if block is not None:
            payload["block"] = block
        _emit(payload, as_json)
    else:
        typer.echo(f"Error: {message}")
    raise typer.Exit(code=code)


class _BatchCommand(TyperCommand):
    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        end = args.index("--") if "--" in args else len(args)
        as_json = "--json" in args[:end]
        try:
            return super().parse_args(ctx, args)
        except _USAGE_ERRORS as exc:
            _fail(exc.format_message(), as_json=as_json, code=2)


def _base_dir(data_dir: Path | None, *, as_json: bool) -> Path:
    try:
        return data_dir.expanduser() if data_dir is not None else default_data_dir()
    except (OSError, RuntimeError) as exc:
        _fail(str(exc), as_json=as_json)


@contextmanager
def _batch_ledger(
    base: Path, *, as_json: bool, read_only: bool = False, create: bool = False
) -> Iterator[Ledger | None]:
    path = default_db_path(base)
    try:
        if not create:
            try:
                path.stat()
            except FileNotFoundError:
                yield None
                return
        with Ledger(path, read_only=read_only) as ledger:
            if not ledger.batches_available:
                _fail(f"upgrade_pending: {ledger.upgrade_pending}", as_json=as_json, code=2)
            yield ledger
    except (OSError, sqlite3.Error, ValueError) as exc:
        _fail(str(exc), as_json=as_json)
    except UnknownBatchJob as exc:
        _fail(str(exc), as_json=as_json, code=4)


def _get_job(ledger: Ledger | None, job_id: str) -> dict[str, Any]:
    if ledger is not None and JOB_ID_PATTERN.fullmatch(job_id):
        job = ledger.get_batch_job(job_id)
        if job is not None:
            return job
    raise UnknownBatchJob(job_id)


@batch_app.command("status", cls=_BatchCommand)
def batch_status(
    job_id: str | None = typer.Argument(None, metavar="JOB"),
    as_json: bool = typer.Option(False, "--json"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    """Show one exact batch job, or list all jobs newest first."""
    base = _base_dir(data_dir, as_json=as_json)
    with _batch_ledger(base, as_json=as_json, read_only=True) as ledger:
        if ledger is None:
            if job_id is not None:
                raise UnknownBatchJob(job_id)
            payload: dict[str, Any] = {"jobs": []}
        else:
            with ledger.read_snapshot():
                if job_id is not None:
                    _get_job(ledger, job_id)
                    payload = batch_payload(ledger, base, job_id)
                else:
                    jobs = sorted(
                        ledger.list_batch_jobs(),
                        key=lambda job: (job["queued_at"], job["job_id"]),
                        reverse=True,
                    )
                    payload = {"jobs": [batch_payload(ledger, base, job["job_id"]) for job in jobs]}
    _emit(payload, as_json)
