"""Pure paced subscription headroom calculations and fresh-dispatch model routing."""

from __future__ import annotations

import hashlib
import json
from calendar import monthrange
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from math import isfinite
from typing import Any

from helmraiser.loop import spend
from helmraiser.task.loader import profile_models
from helmraiser.task.model import ModelSpec, TaskSpec


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) else None


def _live_start(window: str, resets_at: float) -> float | None:
    if window == "5h":
        return resets_at - spend.FIVE_HOURS
    if window == "week":
        return resets_at - spend.WEEK_SECONDS
    if window == "month":
        reset = datetime.fromtimestamp(resets_at, tz=UTC)
        if reset.month == 1:
            year, month = reset.year - 1, 12
        else:
            year, month = reset.year, reset.month - 1
        day = min(reset.day, monthrange(year, month)[1])
        return reset.replace(year=year, month=month, day=day).timestamp()
    return None


@dataclass(frozen=True)
class _Window:
    used: float | None
    elapsed: float | None
    target: float
    in_ramp: bool


def _subscription_windows(
    usage_windows: Any, sub_config: dict[str, Any], routing: dict[str, Any], now: float
) -> dict[str, _Window]:
    if not isinstance(usage_windows, Mapping):
        return {}
    configured_target = _number(routing.get("target"))
    target = 0.95 if configured_target is None else configured_target
    stop_at = _number(sub_config.get("stop_at"))
    if stop_at is not None:
        target = min(target, stop_at)
    configured_ramp = _number(routing.get("ramp_hours"))
    ramp_seconds = 24 * 3600 if configured_ramp is None else configured_ramp * 3600
    windows: dict[str, _Window] = {}
    for window in spend.SUBSCRIPTION_WINDOWS:
        reading = usage_windows.get(window)
        if not isinstance(reading, Mapping):
            continue
        used = _number(reading.get("fraction"))
        resets_at = _number(reading.get("resets_at"))
        elapsed: float | None = None
        in_ramp = False
        if resets_at is not None and resets_at >= now:
            if reading.get("source") == "live":
                start = _live_start(window, resets_at)
            else:
                try:
                    start = spend.window_start(window, now, sub_config)
                except (TypeError, ValueError, OverflowError):
                    start = None
            if start is not None and start <= now and resets_at > start:
                elapsed = (now - start) / (resets_at - start)
                in_ramp = resets_at - now <= ramp_seconds
        windows[window] = _Window(used, elapsed, target, in_ramp)
    return windows


def calculate_headroom(
    usage_payload: dict[str, Any],
    config: dict[str, Any],
    now: float,
) -> dict[str, dict[str, Any]]:
    """Return paced allowance headroom for every configured or reported subscription."""
    routing = config.get("routing") or {}
    configured_margin = _number(routing.get("margin"))
    margin = 0.02 if configured_margin is None else configured_margin
    subscriptions = spend.subscriptions(config)
    result: dict[str, dict[str, Any]] = {}

    for name in sorted(set(subscriptions) | set(usage_payload)):
        windows = _subscription_windows(
            usage_payload.get(name), subscriptions.get(name) or {}, routing, now
        )
        output: dict[str, Any] = {"has_headroom": False}
        calculated: list[float | None] = []
        for window, figure in windows.items():
            used, elapsed = figure.used, figure.elapsed
            headroom = None
            if elapsed is not None and used is not None:
                headroom = (figure.target if figure.in_ramp else figure.target * elapsed) - used
            rounded_headroom = None if headroom is None else round(headroom, 6)
            output[window] = {
                "used": None if used is None else round(used, 6),
                "elapsed": None if elapsed is None else round(elapsed, 6),
                "target": round(figure.target, 6),
                "headroom": rounded_headroom,
            }
            calculated.append(rounded_headroom)
        output["has_headroom"] = bool(calculated) and all(
            value is not None and value > margin for value in calculated
        )
        result[name] = output
    return result


def _under_max_used(figures: dict[str, Any], max_used: Any) -> bool:
    """Every reported window is used below ``max_used``, whatever the pace."""
    cap = _number(max_used)
    readings = [window.get("used") for window in figures.values() if isinstance(window, dict)]
    return (
        cap is not None
        and bool(readings)
        and all(used is not None and used < cap for used in readings)
    )


def overflow_setting(config: dict[str, Any]) -> str | None:
    """Return the configured overflow model, or None when unset."""
    setting = ((config.get("routing") or {}).get("implement") or {}).get("overflow")
    return setting.strip() or None if isinstance(setting, str) else None


def overflow_at(config: dict[str, Any]) -> float:
    """Return the usage threshold for a configured overflow implementer."""
    threshold = _number(((config.get("routing") or {}).get("implement") or {}).get("overflow_at"))
    return 0.9 if threshold is None else threshold


@dataclass(frozen=True)
class PoolEntry:
    model: ModelSpec
    weight: float
    hard_thinking: str | None


@dataclass(frozen=True)
class PoolSettings:
    entries: tuple[PoolEntry, ...]
    provider: str
    fallback: ModelSpec
    control_share: float
    month_ahead: float
    window_max: float
    sizes: tuple[str, ...]
    fix_minor: bool = True


def _pool_number(value: Any, field: str) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            number = _number(value)
        except OverflowError:
            number = None
        if number is not None:
            return number
    raise ValueError(f"{field} must be a finite number")


def _pool_model(value: Any, field: str) -> ModelSpec:
    if isinstance(value, str):
        model = ModelSpec.parse(value)
        provider, slash, model_id = model.model.partition("/")
        if slash and provider.strip() and model_id.strip():
            return model
    raise ValueError(f"{field} must be a provider/id[:thinking] string")


def pool_settings(config: dict[str, Any]) -> PoolSettings | None:
    """Parse the opt-in pool without reading usage; invalid settings raise ValueError."""
    implement = (config.get("routing") or {}).get("implement") or {}
    if "pool" not in implement:
        return None
    block = implement["pool"]
    if not isinstance(block, Mapping):
        raise ValueError("pool must be an object")
    enabled = block.get("enabled")
    if not isinstance(enabled, bool):
        raise ValueError("pool.enabled must be a boolean")
    if not enabled:
        return None

    fix_minor = block.get("fix_minor", True)
    if not isinstance(fix_minor, bool):
        raise ValueError("pool.fix_minor must be a boolean")
    raw_sizes = block.get("sizes", ["S"])
    if (
        not isinstance(raw_sizes, list)
        or not raw_sizes
        or any(not isinstance(size, str) or size not in ("S", "M", "L") for size in raw_sizes)
        or len(set(raw_sizes)) != len(raw_sizes)
    ):
        raise ValueError("pool.sizes must be a non-empty list of unique sizes (S, M, L)")
    raw_entries = block.get("entries")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise ValueError("pool.entries must be a non-empty list")
    entries: list[PoolEntry] = []
    for index, raw in enumerate(raw_entries):
        field = f"pool.entries[{index}]"
        if not isinstance(raw, Mapping):
            raise ValueError(f"{field} must be an object")
        model = _pool_model(raw.get("model"), f"{field}.model")
        weight = _pool_number(raw.get("weight"), f"{field}.weight")
        if weight <= 0:
            raise ValueError(f"{field}.weight must be positive")
        hard_thinking = raw.get("hard_thinking")
        if "hard_thinking" in raw and (
            not isinstance(hard_thinking, str) or not hard_thinking.strip()
        ):
            raise ValueError(f"{field}.hard_thinking must be a non-blank string")
        entries.append(PoolEntry(model, weight, hard_thinking))

    provider = spend.provider(entries[0].model.model)
    if any(spend.provider(entry.model.model) != provider for entry in entries):
        raise ValueError("pool.entries must share one provider")
    control_share = _pool_number(block.get("control_share", 0.25), "pool.control_share")
    if not 0 <= control_share < 1:
        raise ValueError("pool.control_share must be in [0, 1)")
    return PoolSettings(
        tuple(entries),
        provider,
        _pool_model(block.get("fallback"), "pool.fallback"),
        control_share,
        _pool_number(block.get("month_ahead", 0.10), "pool.month_ahead"),
        _pool_number(block.get("window_max", 0.8), "pool.window_max"),
        sizes=tuple(raw_sizes),
        fix_minor=fix_minor,
    )


def _pool_pacing(
    settings: PoolSettings, usage_payload: dict[str, Any], config: dict[str, Any], now: float
) -> tuple[str | None, dict[str, Any]]:
    windows = _subscription_windows(
        usage_payload.get(settings.provider),
        spend.subscriptions(config).get(settings.provider) or {},
        config.get("routing") or {},
        now,
    )
    diagnostics: dict[str, Any] = {}
    month_limit = None
    for name, window in windows.items():
        if name == "month":
            if window.elapsed is not None:
                month_limit = window.target * window.elapsed + settings.month_ahead
                if window.in_ramp:
                    month_limit = max(month_limit, window.target)
            limit = month_limit
        else:
            limit = settings.window_max
        diagnostics[name] = {
            "used": window.used,
            "elapsed": window.elapsed,
            "target": window.target,
            "in_ramp": window.in_ramp,
            "limit": limit,
        }
    month = windows.get("month")
    if month is None or month.used is None or month_limit is None:
        return "pool_no_month_reading", diagnostics
    if month.used >= month_limit:
        return "pool_month_ahead", diagnostics
    for name in ("week", "5h"):
        short = windows.get(name)
        if short is not None and short.used is not None and short.used >= settings.window_max:
            return f"pool_{name}_busy", diagnostics
    return None, diagnostics


def _near_limit(figures: dict[str, Any], overflow_at: float) -> bool:
    return any(
        used is not None and used >= overflow_at
        for window in figures.values()
        if isinstance(window, dict)
        for used in [_number(window.get("used"))]
    )


def _measured(figures: dict[str, Any]) -> bool:
    return any(
        isinstance(window, dict) and _number(window.get("used")) is not None
        for window in figures.values()
    )


def _has_room(figures: dict[str, Any]) -> bool:
    return _measured(figures) and all(
        target is not None and used < target
        for window in figures.values()
        if isinstance(window, dict)
        for used in [_number(window.get("used"))]
        if used is not None
        for target in [_number(window.get("target"))]
    )


def _overflow_outcome(
    overflow: ModelSpec,
    default: ModelSpec,
    reviewer: ModelSpec | None,
    figures: dict[str, Any],
    config: dict[str, Any],
    held_providers: Mapping[str, Any],
) -> tuple[str, str | None]:
    if "/" not in overflow.model:
        return "invalid_overflow", None
    implement_provider = spend.provider(default.model)
    overflow_provider = spend.provider(overflow.model)
    if overflow_provider == implement_provider:
        return "overflow_same_provider", None
    implement_figures = figures[implement_provider]
    if implement_provider in held_providers:
        trigger = "provider_held"
    elif _near_limit(implement_figures, overflow_at(config)):
        trigger = "near_limit"
    else:
        return (
            "overflow_not_needed" if _measured(implement_figures) else "overflow_usage_unknown",
            None,
        )
    if reviewer is not None and reviewer.model == overflow.model:
        return "reviewer_equal", trigger
    if reviewer is not None and spend.provider(reviewer.model) in held_providers:
        return "review_held", trigger
    if overflow_provider in held_providers:
        return "overflow_held", trigger
    if not _has_room(figures[overflow_provider]):
        return "overflow_no_headroom", trigger
    return "implement_overflow", trigger


def _choose_pool(
    task: TaskSpec,
    settings: PoolSettings,
    fallback: ModelSpec | None,
    config: dict[str, Any],
    usage_payload: dict[str, Any],
    now: float,
    *,
    caps_enforced: bool,
) -> tuple[TaskSpec, str, bool, list[dict[str, str]]]:
    u = int.from_bytes(hashlib.sha256(task.task_id.encode()).digest()[:8], "big") / 2**64
    if u < settings.control_share:
        return task, "pool_control", True, []

    reviewer = task.models["review"]
    usable: list[tuple[TaskSpec, float]] = []
    skipped: list[dict[str, str]] = []
    all_reviewer_equal = True
    for entry in settings.entries:
        model = entry.model
        if entry.hard_thinking is not None and task.extra.get("size") in (None, "M", "L"):
            model = replace(model, thinking=entry.hard_thinking)
        if model.model == reviewer.model:
            skipped.append({"model": model.render(), "why": "reviewer_equal"})
            continue
        all_reviewer_equal = False
        models = {**task.models, "implement": model}
        if fallback is not None:
            models["fallback"] = fallback
        candidate = replace(task, models=models)
        if caps_enforced and (
            (block := spend.stop_block(usage_payload, config, candidate, now)) is not None
        ):
            skipped.append({"model": model.render(), "why": str(block["reason"])})
            continue
        usable.append((candidate, entry.weight))

    if not usable:
        return task, "pool_reviewer_equal" if all_reviewer_equal else "pool_capped", False, skipped

    # Scale before summing so even very large finite weights can be compared.
    maximum = max(weight for _, weight in usable)
    v = (u - settings.control_share) / (1 - settings.control_share)
    draw = v * sum(weight / maximum for _, weight in usable)
    cumulative = 0.0
    for candidate, weight in usable:
        cumulative += weight / maximum
        if draw < cumulative:
            return candidate, "pool_selected", False, skipped
    return usable[-1][0], "pool_selected", False, skipped


def _evaluate_pool(
    task: TaskSpec,
    settings: PoolSettings | ValueError,
    usage_payload: dict[str, Any],
    config: dict[str, Any],
    now: float,
    held_providers: Mapping[str, Any],
    *,
    experiment_active: bool,
    caps_enforced: bool,
) -> tuple[TaskSpec, dict[str, Any]]:
    record: dict[str, Any] = {
        "risk": task.risk,
        "size": task.extra.get("size"),
        "control": None,
        "entry": None,
        "skipped": [],
        "windows": {},
    }
    if isinstance(settings, ValueError):
        outcome = "pool_invalid_config"
        record["error"] = str(settings)
    elif experiment_active:
        outcome = "pool_experiment_active"
    elif task.risk == "high":
        outcome = "pool_high_risk"
    elif task.risk != "normal":
        outcome = "pool_risk_unassessed"
    elif task.extra.get("size") not in settings.sizes:
        outcome = "pool_size_excluded"
    else:
        original_fallback = task.models.get("fallback")
        fallback = (
            original_fallback if "fallback" in (task.explicit_models or ()) else settings.fallback
        )
        if fallback is not None and fallback.model == task.models["review"].model:
            outcome = "pool_fallback_is_reviewer"
        elif settings.provider in held_providers:
            outcome = "pool_provider_held"
        else:
            pacing_outcome, record["windows"] = _pool_pacing(settings, usage_payload, config, now)
            if pacing_outcome is not None:
                outcome = pacing_outcome
            else:
                task, outcome, record["control"], record["skipped"] = _choose_pool(
                    task,
                    settings,
                    fallback,
                    config,
                    usage_payload,
                    now,
                    caps_enforced=caps_enforced,
                )
                if outcome == "pool_selected":
                    record["entry"] = task.models["implement"].render()
                    record["fallback"] = {
                        "from": (
                            original_fallback.render() if original_fallback is not None else None
                        ),
                        "to": fallback.render() if fallback is not None else None,
                    }
    record["outcome"] = outcome
    return task, record


def route_dispatch(
    task: TaskSpec,
    config: dict[str, Any],
    usage_payload: dict[str, Any],
    now: float,
    held_providers: Mapping[str, Any] | None = None,
    *,
    experiment_active: bool = False,
    caps_enforced: bool = False,
) -> tuple[TaskSpec, list[dict[str, Any]]]:
    """Preview pool, paced fallback/plan, and overflow choices for a fresh dispatch.

    Preserve task intent; record no events. Overflow is independent of the paced levers.
    """
    routing = config.get("routing") or {}
    plan_config = routing.get("plan") or {}
    implement_config = routing.get("implement") or {}
    overflow_text = overflow_setting(config)
    pool: PoolSettings | ValueError | None
    try:
        pool = pool_settings(config)
    except ValueError as exc:
        pool = exc
    implement_routing = implement_config.get("enabled") or overflow_text or pool is not None
    if not plan_config.get("enabled") and not implement_routing:
        return task, []
    headroom = calculate_headroom(usage_payload, config, now)
    decisions: list[dict[str, Any]] = []
    pool_record = None
    if implement_routing:
        profiles = profile_models(task.project, config)
        default = profiles.get("implement")
        candidate = profiles.get("fallback")
        current = task.models.get("implement")
        overflow = ModelSpec.parse(overflow_text) if overflow_text else None
        outcome = None
        trigger = None
        subscriptions = {
            spend.provider(model.model) if model else "unknown" for model in (default, candidate)
        }
        if overflow is not None:
            subscriptions.add(spend.provider(overflow.model))
        if isinstance(pool, PoolSettings):
            subscriptions.add(pool.provider)
        figures = {
            name: headroom.get(name, {"has_headroom": False}) for name in sorted(subscriptions)
        }
        original_model = current.render() if current else None
        if task.explicit_models is None:
            reason = "unknown_implement_provenance"
        elif "implement" in task.explicit_models:
            reason = "explicit_implement"
        elif (
            default is None
            or current is None
            or (candidate is None if pool is None else task.models.get("review") is None)
        ):
            reason = "missing_profile"
        else:
            pool_outcome = None
            if pool is not None:
                task, pool_record = _evaluate_pool(
                    task,
                    pool,
                    usage_payload,
                    config,
                    now,
                    held_providers or {},
                    experiment_active=experiment_active,
                    caps_enforced=caps_enforced,
                )
                pool_outcome = pool_record["outcome"]

            pool_final = pool_outcome in ("pool_selected", "pool_control")
            suppress_overflow = pool_final or pool_outcome in (
                "pool_high_risk",
                "pool_risk_unassessed",
            )
            if overflow is not None:
                if suppress_overflow or candidate is None:
                    outcome = pool_outcome
                else:
                    outcome, trigger = _overflow_outcome(
                        overflow,
                        default,
                        task.models.get("review"),
                        figures,
                        config,
                        held_providers or {},
                    )
            reason = outcome or "no_implement_trigger"
            if overflow is not None and outcome == "implement_overflow":
                task = replace(task, models={**task.models, "implement": overflow})
            elif not pool_final and candidate is not None and implement_config.get("enabled"):
                fallback_headroom = figures[spend.provider(candidate.model)]
                implement_headroom = figures[spend.provider(default.model)]
                threshold = _number(implement_config.get("codex_headroom"))
                threshold = 0.15 if threshold is None else threshold
                if not fallback_headroom["has_headroom"]:
                    reason = "no_fallback_headroom"
                elif not implement_headroom["has_headroom"]:
                    reason = "implement_no_headroom"
                elif (
                    task.extra.get("size") in ("M", "L")
                    and min(
                        window["headroom"]
                        for window in fallback_headroom.values()
                        if isinstance(window, dict)
                    )
                    > threshold
                ):
                    reason = "large_task_headroom"
                else:
                    reason = "no_implement_trigger"
                if reason in ("implement_no_headroom", "large_task_headroom"):
                    reviewer = task.models.get("review")
                    if reviewer is not None and candidate.model == reviewer.model:
                        reason = "reviewer_equal"
                    elif candidate.render() == current.render():
                        reason = "already_fallback"
                    else:
                        task = replace(task, models={**task.models, "implement": candidate})
            if pool_outcome is not None and (
                pool_final or task.models["implement"].render() == original_model
            ):
                reason = pool_outcome
        decision: dict[str, Any] = {
            "lever": "implement",
            "from": original_model,
            "to": task.models["implement"].render() if current else None,
            "reason": reason,
            "headroom": figures,
        }
        if overflow_text:
            decision["overflow"] = {
                "model": overflow_text,
                "outcome": outcome if outcome is not None else reason,
                "trigger": trigger,
            }
        if pool_record is not None:
            decision["pool"] = pool_record
        decisions.append(decision)
    if plan_config.get("enabled"):
        model = task.models.get("plan")
        subscription = spend.provider(model.model) if model else "unknown"
        plan_figures = headroom.get(subscription, {"has_headroom": False})
        original = task.plan
        if task.policy == "approve-plan-first":
            reason = "policy_plan"
        elif task.plan_explicit:
            reason = "explicit_plan"
        elif task.plan is True:
            reason = "already_planned"
        elif task.plan is False and plan_figures["has_headroom"]:
            reason = "plan_headroom"
        elif task.plan is False and _under_max_used(plan_figures, plan_config.get("max_used")):
            reason = "plan_under_max_used"
        else:
            reason = "no_plan_headroom"
        if reason in ("plan_headroom", "plan_under_max_used"):
            effective_model = model or task.models.get("implement")
            if (
                pool_record is not None
                and pool_record["outcome"] == "pool_selected"
                and effective_model is not None
                and spend.provider(effective_model.model) in (held_providers or {})
            ):
                reason = "plan_provider_held"
            else:
                task = replace(task, plan=True)
        decisions.insert(
            0,
            {
                "lever": "plan",
                "from": original,
                "to": task.plan,
                "reason": reason,
                "headroom": {subscription: plan_figures},
            },
        )
    return task, decisions


def format_dispatch_decision(payload: dict[str, Any]) -> str:
    """Render a dispatch transition with complete, stable headroom figures."""
    return (
        f"{payload['lever']}: {payload['reason']}; {payload['from']} -> {payload['to']}; "
        f"headroom={json.dumps(payload['headroom'], sort_keys=True)}"
    )


def emit_routing_event(
    emit: Callable[[str, dict[str, Any]], None],
    *,
    lever: str,
    subscription: str,
    used: float,
    elapsed: float,
    headroom: float,
    choice: str,
) -> None:
    """Emit one routing decision through a run's event callback."""
    emit(
        "routing",
        {
            "lever": lever,
            "subscription": subscription,
            "used": used,
            "elapsed": elapsed,
            "headroom": headroom,
            "choice": choice,
        },
    )
