"""Input snapshots, estimates and ledger-backed status for batch jobs."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from itertools import islice
from pathlib import Path
from typing import Any, NoReturn, cast

from helmraiser.ledger.db import Ledger
from helmraiser.loop import spend
from helmraiser.task.model import PRIORITIES, ModelSpec

JOB_ID_PATTERN = re.compile(r"^batch-[0-9a-f]{8}$")
DEFAULT_CONCURRENCY = 2
DEFAULT_OUTPUT_TOKENS = 500
_MAX_INPUT_ERRORS = 20
_ITEM_KEYS = {"id", "prompt", "system", "metadata"}


class BatchInputError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("\n".join(errors))


class _ValidatedItems(list[dict[str, Any]]):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[bytes] = []


def new_job_id() -> str:
    return f"batch-{uuid.uuid4().hex[:8]}"


def batch_dir(data_dir: Path, job_id: str) -> Path:
    if not JOB_ID_PATTERN.fullmatch(job_id):
        raise ValueError(f"invalid batch job ID: {job_id!r}")
    return data_dir / "batches" / job_id


def _invalid_constant(value: str) -> NoReturn:
    raise ValueError(f"non-JSON constant {value}")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"number outside finite float range: {value}")
    return number


def load_batch_json(text: str) -> Any:
    """Decode a batch value without accepting or producing NaN or infinities."""
    return json.loads(text, parse_constant=_invalid_constant, parse_float=_finite_float)


def _item_errors(item: dict[str, Any], seen: set[str]) -> Iterator[str]:
    item_id = item.get("id")
    if not isinstance(item_id, str) or not item_id.strip():
        yield "id must be a non-blank string"
    elif item_id in seen:
        yield f"duplicate id {item_id!r}"
    else:
        seen.add(item_id)
    prompt = item.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        yield "prompt must be a non-blank string"
    if "system" in item and not isinstance(item["system"], str):
        yield "system must be a string"
    for field in ("id", "prompt", "system"):
        text = item.get(field)
        if isinstance(text, str):
            try:
                text.encode("utf-8")
            except UnicodeEncodeError:
                yield f"{field} must be valid UTF-8"
    for key in item:
        if key not in _ITEM_KEYS:
            yield f"unknown key {key!r}"


def read_items(path: Path) -> list[dict[str, Any]]:
    """Validate physical JSONL lines and retain the bytes that passed validation."""
    items = _ValidatedItems()
    seen: set[str] = set()
    errors: list[str] = []
    with path.open("rb") as source:
        for number, raw in enumerate(source, 1):
            if not raw.strip():
                continue
            try:
                item = load_batch_json(raw.decode("utf-8"))
            except (ValueError, RecursionError) as exc:
                problems = [f"invalid JSON: {exc}"]
            else:
                problems = (
                    list(islice(_item_errors(item, seen), _MAX_INPUT_ERRORS - len(errors)))
                    if isinstance(item, dict)
                    else ["expected an object"]
                )
                if not problems:
                    items.append(item)
                    items.lines.append(raw)
            errors.extend(f"line {number}: {problem}" for problem in problems)
            if len(errors) == _MAX_INPUT_ERRORS:
                break
    if errors:
        raise BatchInputError(errors)
    if not items:
        raise BatchInputError(["line 1: no items"])
    return items


def snapshot_items(
    data_dir: Path, job_id: str, items: list[dict[str, Any]], system_text: str | None
) -> Path:
    """Create the job directory exclusively and freeze the validated input."""
    directory = batch_dir(data_dir, job_id)
    directory.mkdir(parents=True)
    items_path = directory / "items.jsonl"
    try:
        with items_path.open("wb") as output:
            if isinstance(items, _ValidatedItems):
                output.writelines(items.lines)
            else:
                for item in items:
                    output.write((json.dumps(item, allow_nan=False) + "\n").encode("utf-8"))
        if system_text is not None:
            (directory / "system.txt").write_bytes(system_text.encode("utf-8"))
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return items_path


def pi_agent_dir() -> Path:
    override = os.environ.get("PI_CODING_AGENT_DIR")
    return Path(override).expanduser() if override else Path.home() / ".pi" / "agent"


class _ModelPrices(dict[str, Any]):
    def __init__(self, model: str, rates: dict[str, int | float], tiers: list[dict[str, Any]]):
        super().__init__(rates, tiers=tiers)
        self._model = model


def _rates(value: object, *keys: str) -> dict[str, int | float] | None:
    if not isinstance(value, dict):
        return None
    rates: dict[str, int | float] = {}
    for key in keys:
        rate = value.get(key)
        if not isinstance(rate, (int, float)) or isinstance(rate, bool) or rate < 0:
            return None
        try:
            if not math.isfinite(rate):
                return None
        except OverflowError:
            return None
        rates[key] = rate
    return rates


def model_prices(model: str, agent_dir: Path | None = None) -> dict[str, Any] | None:
    exact_model = ModelSpec.parse(model).model
    provider, _, model_id = exact_model.partition("/")
    if not provider or not model_id:
        return None
    try:
        store = json.loads(
            ((agent_dir or pi_agent_dir()) / "models-store.json").read_text("utf-8"),
            parse_constant=_invalid_constant,
        )
    except (OSError, ValueError, RuntimeError):
        return None
    entry = store.get(provider) if isinstance(store, dict) else None
    models = entry.get("models") if isinstance(entry, dict) else None
    if not isinstance(models, list):
        return None
    for candidate in models:
        if not isinstance(candidate, dict) or candidate.get("id") != model_id:
            continue
        cost = candidate.get("cost")
        if not isinstance(cost, dict):
            return None
        rates = _rates(cost, "input", "output")
        if rates is None:
            return None
        raw_tiers = cost.get("tiers", [])
        if not isinstance(raw_tiers, list):
            return None
        tiers = []
        for tier in raw_tiers:
            tier_rates = _rates(tier, "inputTokensAbove", "input", "output")
            if tier_rates is None:
                return None
            tiers.append(tier_rates)
        return _ModelPrices(exact_model, rates, tiers)
    return None


def estimate(
    items: list[dict[str, Any]],
    system_text: str | None,
    *,
    max_output: int,
    prices: dict[str, Any] | None,
) -> dict[str, Any]:
    """Estimate each item's tokens and cost using the result of model_prices."""
    input_tokens = 0
    total_microusd = Decimal(0)
    tiers = (
        sorted(prices["tiers"], key=lambda tier: tier["inputTokensAbove"], reverse=True)
        if prices
        else []
    )
    for item in items:
        system = item.get("system", system_text or "")
        tokens = (len(system) + len(item["prompt"]) + 3) // 4
        input_tokens += tokens
        if prices is not None:
            rates = next((tier for tier in tiers if tokens > tier["inputTokensAbove"]), prices)
            # Accumulate at decimal store rates; round to a JSON number only once.
            item_microusd = tokens * Decimal(str(rates["input"])) + max_output * Decimal(
                str(rates["output"])
            )
            if not math.isfinite(item_microusd):
                raise ValueError("estimated batch cost is not finite")
            total_microusd += item_microusd
    cost = float(total_microusd / 1_000_000)
    if not math.isfinite(cost):
        raise ValueError("estimated batch cost is not finite")
    return {
        "items": len(items),
        "input_tokens": input_tokens,
        "output_tokens": max_output * len(items),
        "cost_usd": cost if prices is not None else None,
        "price_basis": (
            f"pi models store: {cast(_ModelPrices, prices)._model}" if prices is not None else None
        ),
    }


def refusal(
    config: dict[str, Any],
    usage_payload: dict[str, Any],
    provider: str,
    model: str,
    cost_usd: float | None,
) -> dict[str, Any] | None:
    sub = spend.subscriptions(config).get(provider)
    if sub is None or sub.get("stop_at") is None or spend.is_live_only(sub) or cost_usd is None:
        return None
    stop_at = float(sub["stop_at"])
    limit = spend.model_limit(sub, model)
    if not math.isfinite(limit) or limit <= 0:
        raise ValueError(
            f"subscription {provider}: monthly limit for {model} must be finite and positive"
        )
    # Use the decimal representations of the reported values so equality is inclusive.
    threshold = Fraction(str(stop_at))
    cost = Fraction(str(cost_usd))
    monthly = Fraction(str(limit))
    windows = usage_payload.get(provider) or {}
    for window in spend.SUBSCRIPTION_WINDOWS:
        data = windows.get(window)
        if data is None:
            continue
        share = spend.window_share(sub, window)
        if not math.isfinite(share) or share <= 0:
            raise ValueError(
                f"subscription {provider}: {window} window share must be finite and positive"
            )
        fraction = float(data["fraction"])
        projected = cost / (monthly * Fraction(str(share)))
        if Fraction(str(fraction)) + projected >= threshold:
            return {
                "reason": f"usage:{provider}:{window}",
                "until": data.get("resets_at"),
                "fraction": fraction,
                "projected": float(projected),
                "stop_at": stop_at,
            }
    return None


def notes_for(
    config: dict[str, Any],
    usage_payload: dict[str, Any],
    provider: str,
    *,
    unpriced_model: str | None = None,
) -> tuple[list[str], list[str]]:
    sub = spend.subscriptions(config).get(provider)
    if sub is None:
        return [], []
    notes = []
    if sub.get("stop_at") is None or spend.is_live_only(sub):
        notes.append(f"{provider} has no stop_at: this job is not capped by subscription usage")
    elif unpriced_model is not None:
        notes.append(f"stop_at not checked: no price for {unpriced_model} in pi's models store")
    windows = {
        window: {**data, "warn_at": sub.get("warn_at", 0.8)}
        for window, data in (usage_payload.get(provider) or {}).items()
        if window in spend.SUBSCRIPTION_WINDOWS and data is not None
    }
    return notes, spend.subscription_warnings(config, {provider: windows})


class UnknownBatchJob(LookupError):
    def __init__(self, job_id: str) -> None:
        super().__init__(f"unknown batch job: {job_id}")


def _iso_utc(timestamp: float | None) -> str | None:
    return datetime.fromtimestamp(timestamp, UTC).isoformat() if timestamp is not None else None


def batch_payload(ledger: Ledger, data_dir: Path, job_id: str) -> dict[str, Any]:
    job = ledger.get_batch_job(job_id)
    if job is None:
        raise UnknownBatchJob(job_id)
    directory = batch_dir(data_dir, job_id)
    progress = ledger.batch_progress(job_id)
    return {
        "job_id": job_id,
        "status": job["status"],
        "model": job["model"],
        "expect": job["expect"],
        "concurrency": job["concurrency"],
        "priority": PRIORITIES[job["priority"]],
        "items_total": job["items_total"],
        "items_done": job["items_done"],
        "items_failed": job["items_failed"],
        "calls": progress["calls"],
        "tokens_in": progress["tokens_in"],
        "tokens_out": progress["tokens_out"],
        "cost_usd": progress["cost_usd"],
        "estimate": job["estimate"],
        "max_calls": job["max_calls"],
        "max_cost_usd": job["max_cost_usd"],
        "pause_reason": job["pause_reason"],
        "pause_kind": job["pause_kind"],
        "error": job["error"],
        "queued_at": _iso_utc(job["queued_at"]),
        "started_at": _iso_utc(job["started_at"]),
        "ended_at": _iso_utc(job["ended_at"]),
        "items_path": str(directory / "items.jsonl"),
        "results_path": str(directory / "results.jsonl"),
    }
