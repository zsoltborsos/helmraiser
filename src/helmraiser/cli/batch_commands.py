"""Submit, execute and manage batch jobs."""

from __future__ import annotations

import asyncio
import fcntl
import json
import math
import os
import shutil
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer
from click.exceptions import UsageError
from typer.core import TyperCommand

from helmraiser.config import load_config
from helmraiser.ledger.db import BATCH_TRANSITIONS, Ledger, default_data_dir, default_db_path
from helmraiser.loop import batch, spend
from helmraiser.loop.batch import JOB_ID_PATTERN, UnknownBatchJob, batch_payload
from helmraiser.pi.protocol import PiAdapter
from helmraiser.task.model import PRIORITY_RANK, ModelSpec

try:
    from typer._click.exceptions import UsageError as TyperUsageError
except ImportError:  # Older Typer versions use external Click.
    _USAGE_ERRORS: tuple[type[UsageError] | type[TyperUsageError], ...] = (UsageError,)
else:
    _USAGE_ERRORS = (UsageError, TyperUsageError)

batch_app = typer.Typer(help="Submit, execute and manage batch jobs.")


def get_batch_adapter(config: dict[str, Any]) -> PiAdapter:
    from helmraiser.loop.batch_run import BatchPiJsonAdapter

    return BatchPiJsonAdapter(pi_bin=str(config.get("pi_bin") or "pi"))


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    try:
        text = json.dumps(
            payload,
            allow_nan=False,
            separators=(",", ":") if as_json else None,
            indent=None if as_json else 2,
        )
    except ValueError as exc:
        _fail(str(exc), as_json=as_json)
    typer.echo(text)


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
    except (OSError, sqlite3.Error, ValueError, OverflowError) as exc:
        _fail(str(exc), as_json=as_json)
    except UnknownBatchJob as exc:
        _fail(str(exc), as_json=as_json, code=4)


def _get_job(ledger: Ledger | None, job_id: str) -> dict[str, Any]:
    if ledger is not None and JOB_ID_PATTERN.fullmatch(job_id):
        job = ledger.get_batch_job(job_id)
        if job is not None:
            return job
    raise UnknownBatchJob(job_id)


def _validate_limits(max_calls: int | None, max_cost: float | None, *, as_json: bool) -> None:
    if max_calls is not None and max_calls < 0:
        _fail("--max-calls must be nonnegative", as_json=as_json, code=2)
    if max_cost is not None and (not math.isfinite(max_cost) or max_cost < 0):
        _fail("--max-cost must be finite and nonnegative", as_json=as_json, code=2)


@batch_app.command("submit", cls=_BatchCommand)
def batch_submit(
    source: Path = typer.Argument(..., metavar="ITEMS.jsonl"),
    model: str = typer.Option(..., "--model", help="Exact provider/id[:thinking]"),
    expect: str | None = typer.Option(None, "--expect"),
    system_file: Path | None = typer.Option(None, "--system-file"),
    max_output: int = typer.Option(batch.DEFAULT_OUTPUT_TOKENS, "--max-output"),
    concurrency: int = typer.Option(batch.DEFAULT_CONCURRENCY, "--concurrency"),
    max_calls: int | None = typer.Option(None, "--max-calls"),
    max_cost: float | None = typer.Option(None, "--max-cost"),
    out: Path | None = typer.Option(None, "--out"),
    priority: str = typer.Option("normal", "--priority"),
    force: bool = typer.Option(False, "--force", help="Skip the subscription stop_at check"),
    as_json: bool = typer.Option(False, "--json"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    """Validate, estimate and queue a snapshot of a JSONL file."""
    base = _base_dir(data_dir, as_json=as_json)
    with _batch_ledger(base, as_json=as_json, create=True) as ledger:
        assert ledger is not None  # create=True opens or fails.
        spec = ModelSpec.parse(model)
        provider, _, model_id = spec.model.partition("/")
        if (
            not provider
            or not model_id
            or any(char.isspace() for char in model)
            or (":" in model and spec.thinking is None)
        ):
            _fail("--model must be an exact provider/id[:thinking]", as_json=as_json, code=2)
        model = spec.render()
        if expect not in (None, "json"):
            _fail("--expect must be json", as_json=as_json, code=2)
        if priority not in PRIORITY_RANK:
            _fail(f"--priority must be one of {', '.join(PRIORITY_RANK)}", as_json=as_json, code=2)
        if max_output < 1:
            _fail("--max-output must be positive", as_json=as_json, code=2)
        _validate_limits(max_calls, max_cost, as_json=as_json)
        config = load_config()
        concurrency_cap = config["batch_max_concurrency"]
        if (
            not isinstance(concurrency_cap, int)
            or isinstance(concurrency_cap, bool)
            or concurrency_cap < 1
        ):
            _fail("batch_max_concurrency must be a positive integer", as_json=as_json, code=2)
        if not 1 <= concurrency <= concurrency_cap:
            _fail(f"--concurrency must be between 1 and {concurrency_cap}", as_json=as_json, code=2)

        options: dict[str, Any] = {"max_output": max_output}
        try:
            if out is not None:
                options["out"] = str(out.expanduser().absolute())
            items = batch.read_items(source.expanduser())
            system_text = (
                system_file.expanduser().read_bytes().decode("utf-8")
                if system_file is not None
                else None
            )
        except (batch.BatchInputError, OSError, UnicodeError, RuntimeError) as exc:
            _fail(str(exc), as_json=as_json, code=2)
        if force:
            options["forced"] = True

        estimate = batch.estimate(
            items, system_text, max_output=max_output, prices=batch.model_prices(model)
        )
        now = time.time()
        subs = config.get("subscriptions")
        if not isinstance(subs, dict) or not all(isinstance(sub, dict) for sub in subs.values()):
            _fail("subscriptions must map provider names to objects", as_json=as_json)
        try:
            live = spend.live_for(ledger, config, now)
            usage = spend.usage(ledger, config, now, live=live)
            cost = estimate["cost_usd"]
            if spend.caps_enforcement(ledger, config)[0] and not force:
                block = batch.refusal(config, usage, provider, model, cost)
                if block is not None:
                    _fail(
                        f"batch job refused by stop_at ({block['reason']}); use --force to submit",
                        as_json=as_json,
                        code=3,
                        block=block,
                    )
            notes, warnings = batch.notes_for(
                config, usage, provider, unpriced_model=model if cost is None else None
            )
            sub = subs.get(provider)
            if sub is not None and sub.get("stop_at") is not None and spend.is_live_only(sub):
                notes = [
                    f"{provider} is live-only: no submit-time cost projection; "
                    "stop_at applies at runtime when caps are on"
                ]
        except (AttributeError, TypeError) as exc:
            _fail(f"invalid subscription configuration: {exc}", as_json=as_json)
        except ZeroDivisionError:
            _fail(
                "invalid subscription allowance: monthly limits and window shares must be positive",
                as_json=as_json,
            )
        job_id = batch.new_job_id()
        items_path = batch.snapshot_items(base, job_id, items, system_text)
        try:
            ledger.create_batch_job(
                {
                    "job_id": job_id,
                    "priority": PRIORITY_RANK[priority],
                    "model": model,
                    "provider": provider,
                    "items_total": len(items),
                    "concurrency": concurrency,
                    "expect": expect,
                    "max_calls": max_calls,
                    "max_cost_usd": max_cost,
                    "estimate": estimate,
                    "options": options,
                }
            )
        except Exception as exc:
            shutil.rmtree(items_path.parent, ignore_errors=True)
            _fail(str(exc), as_json=as_json)
        with ledger.read_snapshot():
            payload = batch_payload(ledger, base, job_id)
    _emit({**payload, "notes": notes, "warnings": warnings}, as_json)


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


def _move(
    job_id: str,
    to: str,
    data_dir: Path | None,
    *,
    as_json: bool,
    max_calls: int | None = None,
    max_cost: float | None = None,
) -> None:
    base = _base_dir(data_dir, as_json=as_json)
    with _batch_ledger(base, as_json=as_json) as ledger:
        if ledger is None:
            raise UnknownBatchJob(job_id)
        # The limits and transition are separate ledger writes. Serialize owner actions
        # from before the status check; never unlink the lock while waiters may exist.
        with (base / "batch-move.lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            source = _get_job(ledger, job_id)["status"]
            if to not in BATCH_TRANSITIONS[source]:
                _fail(f"cannot move {job_id} from {source} to {to}", as_json=as_json, code=5)
            _validate_limits(max_calls, max_cost, as_json=as_json)
            if max_calls is not None or max_cost is not None:
                ledger.set_batch_limits(job_id, max_calls=max_calls, max_cost_usd=max_cost)
            owner = "owner" if to == "paused" else None
            if not ledger.move_batch_job(
                job_id, to, from_=(source,), pause_kind=owner, pause_reason=owner
            ):
                _fail(f"status changed: could not move {job_id} to {to}", as_json=as_json, code=5)
            with ledger.read_snapshot():
                payload = batch_payload(ledger, base, job_id)
    _emit(payload, as_json)


@batch_app.command("pause", cls=_BatchCommand)
def batch_pause(
    job_id: str = typer.Argument(..., metavar="JOB"),
    as_json: bool = typer.Option(False, "--json"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    """Pause a queued or running batch job."""
    _move(job_id, "paused", data_dir, as_json=as_json)


@batch_app.command("resume", cls=_BatchCommand)
def batch_resume(
    job_id: str = typer.Argument(..., metavar="JOB"),
    max_calls: int | None = typer.Option(None, "--max-calls"),
    max_cost: float | None = typer.Option(None, "--max-cost"),
    as_json: bool = typer.Option(False, "--json"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    """Queue a paused batch job again, optionally replacing its limits."""
    _move(job_id, "queued", data_dir, as_json=as_json, max_calls=max_calls, max_cost=max_cost)


@batch_app.command("cancel", cls=_BatchCommand)
def batch_cancel(
    job_id: str = typer.Argument(..., metavar="JOB"),
    as_json: bool = typer.Option(False, "--json"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    """Cancel a queued, running or paused batch job."""
    _move(job_id, "cancelled", data_dir, as_json=as_json)


def _result_rows(raw: bytes) -> list[dict[str, Any]]:
    rows = []
    for number, line in enumerate(raw.split(b"\n"), 1):
        if not line.strip():
            continue
        try:
            row = batch.load_batch_json(line.decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"results.jsonl line {number}: invalid JSON: {exc}") from exc
        if not isinstance(row, dict):
            raise ValueError(f"results.jsonl line {number}: expected an object")
        rows.append(row)
    return rows


def _show_run(ledger: Ledger, outcome: dict[str, Any]) -> None:
    path = Path(outcome["results_path"])
    failed = outcome["outcome"] == "failed"
    try:
        rows = _result_rows(path.read_bytes())
    except FileNotFoundError:
        rows = []
    except (OSError, ValueError):
        if not failed:
            raise
        rows = []  # The executor may have failed because it could not read the results.
    for row in rows:
        try:
            item_id = row.get("id")
            if not isinstance(item_id, str):
                raise ValueError("result is missing a string item ID")
            display_id = item_id if item_id.isprintable() else repr(item_id)
            line = f"done {display_id} ${row.get('cost', 0):.6f} {row.get('latency_ms', 0)} ms"
        except (TypeError, ValueError, OverflowError):
            if not failed:
                raise
            continue  # Preserve the executor's diagnosis of the results file.
        typer.echo(line)
    job_id = outcome["job_id"]
    typer.echo(
        f"{job_id} {outcome['outcome']}: {outcome['items_done']} items done, "
        f"{outcome['items_failed']} failed, ${outcome['cost_usd']:.6f}"
    )
    if failed:
        error = _get_job(ledger, job_id)["error"]
        if error:
            typer.echo(f"Error: {error}")


@batch_app.command("run", cls=_BatchCommand)
def batch_run(
    job_id: str = typer.Argument(..., metavar="JOB"),
    as_json: bool = typer.Option(False, "--json"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
    no_caps: Annotated[
        bool,
        typer.Option("--no-caps", help="Skip subscription stop_at checks for this invocation."),
    ] = False,
) -> None:
    """Claim and execute a queued batch job."""
    from helmraiser.loop.batch_run import pause_interrupted_job, run_job

    base = _base_dir(data_dir, as_json=as_json)
    with _batch_ledger(base, as_json=as_json) as ledger:
        if ledger is None:
            raise UnknownBatchJob(job_id)
        _get_job(ledger, job_id)
        # A paused invocation may still be draining even after the owner requeues it.
        # Keep the lock file stable so no new claimant can get a different inode.
        with (base / f".{job_id}.run.lock").open("ab") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                _fail(f"{job_id} already has an active invocation", as_json=as_json, code=5)
            status = _get_job(ledger, job_id)["status"]
            if status != "queued":
                _fail(f"cannot run {job_id} from {status}", as_json=as_json, code=5)
            try:
                config = load_config()
                adapter = get_batch_adapter(config)
            except TypeError as exc:
                _fail(f"invalid configuration: {exc}", as_json=as_json)
            except Exception as exc:
                _fail(str(exc), as_json=as_json)
            try:
                if not ledger.claim_batch_job(job_id, os.getpid()):
                    _fail(f"could not claim {job_id}: not queued", as_json=as_json, code=5)
                # If startup is interrupted before the coroutine runs, close it here.
                with closing(
                    run_job(ledger, config, base, job_id, adapter=adapter, no_caps=no_caps)
                ) as execution:
                    outcome = asyncio.run(execution)
            except (KeyboardInterrupt, asyncio.CancelledError) as exc:
                pause_interrupted_job(ledger, job_id, exc)
                raise
            except typer.Exit:
                raise
            except Exception as exc:
                _fail(str(exc), as_json=as_json)
            if as_json:
                _emit(outcome, as_json)
            else:
                _show_run(ledger, outcome)
            if outcome["outcome"] == "failed":
                raise typer.Exit(code=1)


@batch_app.command("results", cls=_BatchCommand)
def batch_results(
    job_id: str = typer.Argument(..., metavar="JOB"),
    as_json: bool = typer.Option(False, "--json"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    """Read a batch job's result rows, if any have been written."""
    base = _base_dir(data_dir, as_json=as_json)
    with _batch_ledger(base, as_json=as_json, read_only=True) as ledger:
        job = _get_job(ledger, job_id)
        path = batch.batch_dir(base, job_id) / "results.jsonl"
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            raw = b""
        if as_json:
            rows = _result_rows(raw)
            payload = {
                "job_id": job_id,
                "status": job["status"],
                "results_path": str(path),
                "count": len(rows),
                "rows": rows,
            }
    if as_json:
        _emit(payload, as_json)
    elif raw:
        typer.echo(raw, nl=False)
