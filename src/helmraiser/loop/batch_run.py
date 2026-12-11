"""Execute a claimed batch job and persist its results and per-call spend."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shutil
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any, BinaryIO, Literal

from helmraiser.ledger.db import Ledger
from helmraiser.loop import spend
from helmraiser.loop.batch import UnknownBatchJob, batch_dir, load_batch_json, read_items
from helmraiser.loop.budget import PAUSE_SECONDS
from helmraiser.pi.adapter import PiJsonAdapter
from helmraiser.pi.events import is_assistant_message_end
from helmraiser.pi.protocol import PiAdapter, PiEvent, PiRequest, PiSessionResult
from helmraiser.task.model import ModelSpec

BATCH_OUTCOME_KEYS = frozenset(
    {"job_id", "outcome", "items_done", "items_failed", "cost_usd", "results_path"}
)
PARSE_RETRY_NOTE = "Your previous reply was not valid JSON. Reply again with only the JSON value."
USAGE_LIMIT_PATTERN = re.compile(r"usage.?limit|quota|insufficient|exceeded your", re.I)
TRANSIENT_PATTERN = re.compile(r"429|rate.?limit|overloaded|529|too many requests", re.I)
_RETRY_HINT = re.compile(
    r"\b(?:retry after|try again in)\s+(?P<amount>\d+(?:\.\d+)?)\s+(?P<unit>seconds?|minutes?)\b"
    r"|\bretry-after:\s*(?P<seconds>\d+(?:\.\d+)?)(?!\w|\.\d)",
    re.I,
)
DEFAULT_RETRY_WAIT_S = 60.0
RETRY_STATUS_CHECK_S = 5.0
MAX_TRANSIENT_RETRIES = 5
MAX_CONSECUTIVE_ERRORS = 10
USAGE_CHECK_S = 30.0


class BatchPiJsonAdapter(PiJsonAdapter):
    def _prompt_needs_file(self, req: PiRequest) -> bool:
        # pi interprets a positional @path as a host file, and argv cannot contain NUL.
        return req.prompt.startswith("@") or "\x00" in req.prompt or super()._prompt_needs_file(req)


def classify_error(res: PiSessionResult) -> Literal["ok", "transient", "usage_limit", "error"]:
    if res.ok:
        return "ok"
    if res.error_kind != "quota":
        return "error"
    message = res.error_message or ""
    if TRANSIENT_PATTERN.search(message) and not USAGE_LIMIT_PATTERN.search(message):
        return "transient"
    return "usage_limit"


def retry_hint_seconds(message: str) -> float | None:
    hint = _RETRY_HINT.search(message)
    if hint is None:
        return None
    wait = float(hint["seconds"] or hint["amount"])
    if hint["unit"] and hint["unit"].lower().startswith("minute"):
        wait *= 60
    return wait if math.isfinite(wait) else None


def unwrap_fence(text: str) -> tuple[str, bool]:
    """Remove one surrounding plain or JSON code fence, never prose or nested fences."""
    lines = text.strip().replace("\r\n", "\n").split("\n")
    if (
        len(lines) >= 2
        and lines[0] in ("```", "```json")
        and lines[-1] == "```"
        and not any(line.lstrip().startswith("```") for line in lines[1:-1])
    ):
        return "\n".join(lines[1:-1]), True
    return text, False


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
    wait_to_retry: Callable[[float], Awaitable[None]],
    stop_before_call: Callable[[], bool],
) -> tuple[dict[str, Any] | None, Literal["quota", "contract"] | None, str | None]:
    job_id = job["job_id"]
    model = ModelSpec.parse(job["model"])
    started_at = datetime.fromtimestamp(clock(), UTC).isoformat()
    prompt = item["prompt"]
    system = item.get("system", system)
    expect_json = job["expect"] == "json"
    parse_fields: dict[str, Any] = {"fenced": False} if expect_json else {}
    raw_texts: list[str] = []
    tokens_in = tokens_out = 0
    cost = 0.0
    retries = parse_retries = 0
    while True:
        start = time.monotonic()
        result, message = await _attempt(adapter, model, f"{job_id}-{ordinal}", prompt, system)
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
        tokens_in += usage.tokens_in
        tokens_out += usage.tokens_out
        cost += usage.cost_usd
        classification = classify_error(result)
        if classification == "usage_limit":
            return None, "quota", result.error_message
        if classification == "transient" and retries < MAX_TRANSIENT_RETRIES:
            if stop_before_call():
                return None, None, None
            retries += 1
            await wait_to_retry(
                retry_hint_seconds(result.error_message or "") or DEFAULT_RETRY_WAIT_S
            )
            if stop_before_call():
                return None, None, None
            continue
        if not (expect_json and result.ok):
            break
        raw_texts.append(result.final_text)
        candidate, fenced = unwrap_fence(result.final_text)
        try:
            parsed = load_batch_json(candidate)
        except (ValueError, RecursionError) as exc:
            if parse_retries:
                parse_fields["parse_error"] = {"message": str(exc), "raw_texts": raw_texts}
                break
            if stop_before_call():
                return None, None, None
            parse_retries += 1
            prompt += "\n\n" + PARSE_RETRY_NOTE
        else:
            parse_fields.update(parsed_json=parsed, fenced=fenced)
            break
    message = message or {}
    row = {
        "id": item["id"],
        "model": job["model"],
        "response_model": message.get("responseModel"),
        "thinking": message.get("thinkingLevel") or model.thinking,
        "raw_text": result.final_text,
        "usage": {"tokens_in": tokens_in, "tokens_out": tokens_out},
        "cost": cost,
        "latency_ms": latency_ms,
        "started_at": started_at,
        "error": (
            None
            if result.ok
            else f"{result.error_kind or 'protocol'}: {result.error_message or 'pi call failed'}"
        ),
        "retries": retries,
        "parse_retries": parse_retries,
        **parse_fields,
    }
    if "metadata" in item:
        row["metadata"] = item["metadata"]
    if not result.ok and result.error_kind == "contract":
        return row, "contract", result.error_message or "pi call failed"
    return row, None, None


def _get_job(ledger: Ledger, job_id: str) -> dict[str, Any]:
    job = ledger.get_batch_job(job_id)
    if job is None:
        raise UnknownBatchJob(job_id)
    return job


def _stop_reason(
    job_id: str, ledger: Ledger, refresh_stop_reason: Callable[[str], str | None]
) -> str | None:
    job = _get_job(ledger, job_id)
    if job["status"] != "running":
        return "owner"
    max_calls, max_cost = job["max_calls"], job["max_cost_usd"]
    if max_calls is not None or max_cost is not None:
        progress = ledger.batch_progress(job_id)
        if max_calls is not None and progress["calls"] >= max_calls:
            return "max_calls"
        if max_cost is not None and progress["cost_usd"] >= max_cost:
            return "max_cost"
    return refresh_stop_reason(job["provider"])


def _outcome(ledger: Ledger, job_id: str, results_path: Path) -> dict[str, Any]:
    job = _get_job(ledger, job_id)
    return {
        "job_id": job_id,
        # The owner can resume while the previous invocation is still draining.
        "outcome": "paused" if job["status"] == "queued" else job["status"],
        "items_done": job["items_done"],
        "items_failed": job["items_failed"],
        "cost_usd": ledger.batch_progress(job_id)["cost_usd"],
        "results_path": str(results_path),
    }


def _recover_results(output: BinaryIO, item_ids: set[str]) -> tuple[set[str], int, bool]:
    """Read complete rows and trim a torn tail, keeping valid rows byte-for-byte."""
    seen: set[str] = set()
    failed = offset = 0
    needs_separator = False
    output.seek(0)
    for number, raw in enumerate(output, 1):
        needs_separator = not raw.endswith(b"\n")
        if raw.strip():
            try:
                row = load_batch_json(raw.decode("utf-8"))
            except (ValueError, RecursionError) as exc:
                if not needs_separator or not isinstance(
                    exc, (json.JSONDecodeError, UnicodeDecodeError)
                ):
                    raise ValueError(f"line {number}: invalid JSON: {exc}") from exc
                output.truncate(offset)
                needs_separator = False
                break
            item_id = row.get("id") if isinstance(row, dict) else None
            if not isinstance(item_id, str) or item_id not in item_ids:
                raise ValueError(f"line {number}: expected a result with a snapshot item ID")
            if item_id in seen:
                raise ValueError(f"line {number}: duplicate result ID {item_id!r}")
            seen.add(item_id)
            failed += bool(row.get("error") or row.get("parse_error"))
        offset += len(raw)
    return seen, failed, needs_separator


def _copy_out(results_path: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    output = NamedTemporaryFile(dir=destination.parent, delete=False)
    temp_path = Path(output.name)
    try:
        with output, results_path.open("rb") as source:
            shutil.copyfileobj(source, output)
        os.replace(temp_path, destination)
    finally:
        temp_path.unlink(missing_ok=True)


def pause_interrupted_job(
    ledger: Ledger, job_id: str, interrupt: KeyboardInterrupt | asyncio.CancelledError
) -> None:
    """Best-effort settlement of a claim, without replacing the interruption or an owner stop."""
    try:
        ledger.move_batch_job(
            job_id, "paused", from_=["running"], pause_kind="system", pause_reason="interrupted"
        )
    except sqlite3.Error as exc:
        interrupt.add_note(f"could not pause {job_id} after interruption: {exc}")


async def run_job(
    ledger: Ledger,
    config: dict[str, Any],
    data_dir: Path,
    job_id: str,
    *,
    adapter: PiAdapter,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    no_caps: bool = False,
) -> dict[str, Any]:
    """Run a job already claimed by the caller."""
    executor = asyncio.current_task()
    directory = batch_dir(data_dir, job_id)
    items_path = directory / "items.jsonl"
    system_path = directory / "system.txt"
    results_path = directory / "results.jsonl"
    stopping = asyncio.Event()
    queue_pause_error: Exception | None = None
    result_write_error: OSError | None = None
    interrupt: KeyboardInterrupt | asyncio.CancelledError | None = None
    destination = None
    path = items_path
    last_usage_check: float | None = None

    def refresh_stop_reason(provider: str) -> str | None:
        nonlocal last_usage_check
        if no_caps or not spend.caps_enforcement(ledger, config)[0]:
            return None
        if spend.subscriptions(config).get(provider, {}).get("stop_at") is None:
            return None
        now = clock()
        if last_usage_check is not None and now - last_usage_check < USAGE_CHECK_S:
            return None
        last_usage_check = now
        payload = spend.usage(ledger, config, now, live=spend.live_for(ledger, config, now))
        block = spend.batch_stop_block(payload, config, provider)
        # The live fetch can block while another invocation pauses or cancels this job.
        if _get_job(ledger, job_id)["status"] != "running":
            return "owner"
        return str(block["reason"]) if block is not None else None

    try:
        job = _get_job(ledger, job_id)
        items = read_items(path)
        if len(items) != job["items_total"]:
            raise ValueError(f"expected {job['items_total']} items, found {len(items)}")
        path = system_path
        try:
            system = path.read_bytes().decode("utf-8")
        except FileNotFoundError:
            system = None
        path = results_path
        with path.open("a+b") as output:
            seen, failed, needs_separator = _recover_results(output, {item["id"] for item in items})
            done = len(seen)
            ledger.set_batch_items(job_id, done, failed)
            slots = asyncio.Semaphore(job["concurrency"])
            append_lock = asyncio.Lock()
            contract_broken = False
            consecutive_errors = 0

            def stop_before_call() -> bool:
                if stopping.is_set():
                    return True
                # Recovery can be interrupted before the caller reaches the shield.
                if executor is not None and executor.cancelling():
                    raise asyncio.CancelledError
                reason = _stop_reason(job_id, ledger, refresh_stop_reason)
                # A synchronous usage refresh may have been interrupted before returning.
                if executor is not None and executor.cancelling():
                    raise asyncio.CancelledError
                if reason is None:
                    return False
                stopping.set()
                if reason != "owner":
                    ledger.move_batch_job(
                        job_id,
                        "paused",
                        from_=["running"],
                        pause_reason=reason,
                        pause_kind="usage" if reason.startswith("usage:") else "limit",
                    )
                return True

            async def sleep_until_retry(remaining: float) -> None:
                while remaining > 0 and not stopping.is_set():
                    interval = min(remaining, RETRY_STATUS_CHECK_S)
                    await sleep(interval)
                    # An external pause or cancel cannot signal this invocation's event.
                    if not stopping.is_set() and _get_job(ledger, job_id)["status"] != "running":
                        stopping.set()
                    remaining -= interval

            async def wait_to_retry(seconds: float) -> None:
                # Race only the retry sleep against the stop, never a provider call.
                delay = asyncio.create_task(sleep_until_retry(seconds))
                stopped = asyncio.create_task(stopping.wait())
                try:
                    await asyncio.wait((delay, stopped), return_when=asyncio.FIRST_COMPLETED)
                    if delay.done():
                        delay.result()
                finally:
                    delay.cancel()
                    stopped.cancel()
                    await asyncio.gather(delay, stopped, return_exceptions=True)

            async def run_item(ordinal: int, item: dict[str, Any]) -> KeyboardInterrupt | None:
                nonlocal done, failed, needs_separator, consecutive_errors
                nonlocal contract_broken, queue_pause_error, result_write_error
                async with slots:
                    try:
                        if stop_before_call():
                            return None
                        row, signal, detail = await _run_item(
                            ledger,
                            job,
                            item,
                            ordinal,
                            system,
                            adapter,
                            clock,
                            wait_to_retry,
                            stop_before_call,
                        )
                        if signal == "quota":
                            provider = job["provider"]
                            reason = f"quota:{provider}"
                            stopping.set()
                            ledger.hold_provider(provider, clock() + PAUSE_SECONDS, detail)
                            ledger.move_batch_job(
                                job_id,
                                "paused",
                                from_=["running"],
                                pause_reason=reason,
                                pause_kind="quota",
                            )
                        if row is None:
                            return None
                        if signal == "contract" and not contract_broken:
                            contract_broken = True
                            stopping.set()
                            try:
                                ledger.pause_queue(
                                    f"pi broke the JSON usage contract (batch job {job_id}); "
                                    "fix Helmraiser, then run helmraiser queue resume"
                                )
                            except Exception as exc:
                                queue_pause_error = exc
                                raise
                            ledger.move_batch_job(
                                job_id,
                                "failed",
                                from_=["running"],
                                error=f"pi_contract: {detail}",
                            )
                        async with append_lock:
                            if result_write_error is not None:
                                # The last write may have left a torn tail. Do not append to it.
                                return None
                            line = json.dumps(row, allow_nan=False).encode("utf-8") + b"\n"
                            try:
                                output.write(b"\n" + line if needs_separator else line)
                                output.flush()
                            except OSError as exc:
                                result_write_error = exc
                                raise
                            needs_separator = False
                            done += 1
                            failed += bool(row["error"] or row.get("parse_error"))
                            ledger.set_batch_items(job_id, done, failed)
                            if row["error"] is not None:
                                consecutive_errors += 1
                                if (
                                    consecutive_errors == MAX_CONSECUTIVE_ERRORS
                                    and not stopping.is_set()
                                ):
                                    stopping.set()
                                    ledger.move_batch_job(
                                        job_id,
                                        "failed",
                                        from_=["running"],
                                        error=f"{consecutive_errors} consecutive errors: {row['error']}",
                                    )
                            elif "parse_error" not in row:
                                consecutive_errors = 0
                    except KeyboardInterrupt as exc:
                        # Raise in the caller only after the siblings have drained.
                        stopping.set()
                        return exc
                    except (Exception, asyncio.CancelledError):
                        stopping.set()
                        raise
                    return None

            # The first Ctrl-C under asyncio.run cancels the caller, not this group.
            pending = asyncio.gather(
                *(run_item(n, item) for n, item in enumerate(items, 1) if item["id"] not in seen),
                return_exceptions=True,
            )
            try:
                errors = await asyncio.shield(pending)
            except (KeyboardInterrupt, asyncio.CancelledError) as exc:
                interrupt = exc
                stopping.set()
                # Keep the output open until admitted calls have recorded usage and results.
                while not pending.done():
                    try:
                        await asyncio.shield(pending)
                    except asyncio.CancelledError:
                        continue
                errors = pending.result()
            # An interruption or another child error must not hide a failed ledger write.
            if queue_pause_error is not None:
                raise queue_pause_error
            for error in errors:
                if isinstance(error, sqlite3.Error):
                    raise error
            if result_write_error is not None:
                raise result_write_error
            if interrupt is not None:
                raise interrupt
            for error in errors:
                if isinstance(error, BaseException):
                    raise error
        if not stopping.is_set() and done == len(items):
            if ledger.move_batch_job(job_id, "done", from_=["running"]):
                destination = job["options"].get("out")
    except (KeyboardInterrupt, asyncio.CancelledError) as exc:
        pause_interrupted_job(ledger, job_id, exc)
        raise
    except Exception as exc:
        ledger_error = exc is queue_pause_error or isinstance(exc, sqlite3.Error)
        if not ledger_error and isinstance(exc, (OSError, ValueError, RecursionError)):
            if result_write_error is not None and interrupt is not None:
                # Keep the job resumable, but don't hide the error that lost the row.
                pause_interrupted_job(ledger, job_id, interrupt)
                raise result_write_error from interrupt
            settled = ledger.move_batch_job(
                job_id, "failed", from_=["running"], error=f"{path}: {exc}"
            )
            if not settled and result_write_error is not None:
                # A paused job stays paused, but a charged call lost its row.
                raise result_write_error from None
        else:
            # Settle a live claim without replacing a pause or owner decision made during drain.
            source = "ledger" if ledger_error else "executor"
            try:
                settled = ledger.move_batch_job(
                    job_id, "failed", from_=["running"], error=f"{source}: {exc}"
                )
            except sqlite3.Error as transition_error:
                exc.add_note(f"could not mark {job_id} failed: {transition_error}")
                raise exc from transition_error
            if settled or ledger_error:
                raise
    if destination is not None:
        _copy_out(results_path, Path(destination))
    return _outcome(ledger, job_id, results_path)
