"""Execute a claimed batch job and persist its results and per-call spend."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from helmraiser.ledger.db import Ledger
from helmraiser.loop.batch import UnknownBatchJob, batch_dir, read_items
from helmraiser.pi.events import is_assistant_message_end
from helmraiser.pi.protocol import PiAdapter, PiEvent, PiRequest, PiSessionResult
from helmraiser.task.model import ModelSpec

BATCH_OUTCOME_KEYS = frozenset(
    {"job_id", "outcome", "items_done", "items_failed", "cost_usd", "results_path"}
)
PARSE_RETRY_NOTE = "Your previous reply was not valid JSON. Reply again with only the JSON value."


async def _attempt(
    adapter: PiAdapter,
    model: ModelSpec,
    session_id: str,
    prompt: str,
    system: str | None,
) -> tuple[PiSessionResult, dict[str, Any] | None]:
    message: dict[str, Any] | None = None

    async def on_event(event: PiEvent) -> None:
        nonlocal message
        if is_assistant_message_end(event):
            message = event.raw["message"]

    with TemporaryDirectory(prefix="helmraiser-batch-") as directory:
        root = Path(directory)
        cwd = root / "cwd"
        cwd.mkdir()
        sessions = root / "run" / "sessions"
        sessions.mkdir(parents=True)
        system_path = None
        if system is not None:
            system_path = sessions.parent / "system.md"
            system_path.write_bytes(system.encode("utf-8"))
        request = PiRequest(
            prompt=prompt,
            session_id=session_id,
            model=model,
            cwd=cwd,
            session_dir=sessions,
            tools=(),
            context_files=False,
            no_session=True,
            system_prompt_replace=system_path,
            extra_args=("--no-skills",),
            timeout_s=900,
            stage="batch",
        )
        result = await adapter.run(request, on_event, str(uuid.uuid4()))
    return result, message


async def _run_item(
    ledger: Ledger,
    job: dict[str, Any],
    item: dict[str, Any],
    ordinal: int,
    system: str | None,
    adapter: PiAdapter,
    clock: Callable[[], float],
) -> dict[str, Any]:
    job_id = job["job_id"]
    model = ModelSpec.parse(job["model"])
    started_at = datetime.fromtimestamp(clock(), UTC).isoformat()
    start = time.monotonic()
    result, message = await _attempt(
        adapter, model, f"{job_id}-{ordinal}", item["prompt"], item.get("system", system)
    )
    latency_ms = int((time.monotonic() - start) * 1000)
    usage = result.usage
    ledger.record_batch_call(
        job_id,
        item["id"],
        job["model"],
        tokens_in=usage.tokens_in,
        tokens_out=usage.tokens_out,
        cost_usd=usage.cost_usd,
        ok=result.ok,
        ts=clock(),
    )
    message = message or {}
    row = {
        "id": item["id"],
        "model": job["model"],
        "response_model": message.get("responseModel"),
        "thinking": message.get("thinkingLevel") or model.thinking,
        "raw_text": result.final_text,
        "usage": {"tokens_in": usage.tokens_in, "tokens_out": usage.tokens_out},
        "cost": usage.cost_usd,
        "latency_ms": latency_ms,
        "started_at": started_at,
        "error": (
            None
            if result.ok
            else f"{result.error_kind or 'protocol'}: {result.error_message or 'pi call failed'}"
        ),
        "retries": 0,
        "parse_retries": 0,
    }
    if "metadata" in item:
        row["metadata"] = item["metadata"]
    return row


def _get_job(ledger: Ledger, job_id: str) -> dict[str, Any]:
    job = ledger.get_batch_job(job_id)
    if job is None:
        raise UnknownBatchJob(job_id)
    return job


def _outcome(ledger: Ledger, job_id: str, results_path: Path) -> dict[str, Any]:
    job = _get_job(ledger, job_id)
    return {
        "job_id": job_id,
        "outcome": job["status"],
        "items_done": job["items_done"],
        "items_failed": job["items_failed"],
        "cost_usd": ledger.batch_progress(job_id)["cost_usd"],
        "results_path": str(results_path),
    }


async def run_job(
    ledger: Ledger,
    config: dict[str, Any],
    data_dir: Path,
    job_id: str,
    *,
    adapter: PiAdapter,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Run a job already claimed by the caller."""
    job = _get_job(ledger, job_id)
    directory = batch_dir(data_dir, job_id)
    items_path = directory / "items.jsonl"
    system_path = directory / "system.txt"
    results_path = directory / "results.jsonl"
    path = items_path
    try:
        items = read_items(path)
        path = system_path
        try:
            system = path.read_bytes().decode("utf-8")
        except FileNotFoundError:
            system = None
        path = results_path
        done = failed = 0
        ledger.set_batch_items(job_id, done, failed)
        with path.open("a", encoding="utf-8") as output:
            for ordinal, item in enumerate(items, 1):
                row = await _run_item(ledger, job, item, ordinal, system, adapter, clock)
                output.write(json.dumps(row, allow_nan=False) + "\n")
                output.flush()
                done += 1
                failed += bool(row["error"])
                ledger.set_batch_items(job_id, done, failed)
    except (OSError, ValueError, RecursionError) as exc:
        ledger.move_batch_job(job_id, "failed", from_=["running"], error=f"{path}: {exc}")
    else:
        ledger.move_batch_job(job_id, "done", from_=["running"])
    return _outcome(ledger, job_id, results_path)
