"""Queued-task admission and fresh dispatch routing."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from helmraiser.config import WORK_MODEL_ROLES, missing_models, models_not_configured_message
from helmraiser.ledger.db import Ledger
from helmraiser.leeboard import HoldGate
from helmraiser.loop.experiments import Fork
from helmraiser.loop.routing import overflow_setting, route_dispatch
from helmraiser.loop.spend import (
    caps_enforcement,
    live_for,
    never_startable_text,
    provider,
    stop_block,
    usage,
)
from helmraiser.task.model import TaskSpec
from helmraiser.task.schema import validate_task

SkipKind = Literal[
    "project", "dependency", "invalid", "models", "provider", "caps", "never_startable", "leeboard"
]


@dataclass(frozen=True)
class Skip:
    kind: SkipKind
    task_id: str
    text: str
    payload: Mapping[str, Any]

    @property
    def is_hold(self) -> bool:
        return self.kind in ("project", "dependency")

    def to_json(self) -> dict[str, Any]:
        return {("task_id" if self.is_hold else "skipped"): self.task_id, **self.payload}


class _AdmissionInputs:
    """Read provider holds and subscription usage lazily, once per pass."""

    def __init__(self, ledger: Ledger, config: dict[str, Any]) -> None:
        self.ledger = ledger
        self.config = config
        self.now = datetime.now(UTC).timestamp()
        self._holds: dict[str, dict[str, Any]] | Exception | None = None
        self._readings: dict[str, dict[str, Any]] | Exception | None = None

    def provider_holds(self) -> dict[str, dict[str, Any]]:
        if self._holds is None:
            try:
                self._holds = self.ledger.provider_holds(self.now)
            except Exception as exc:
                self._holds = exc
        if isinstance(self._holds, Exception):
            raise self._holds
        return self._holds

    def readings(self) -> dict[str, dict[str, Any]]:
        if self._readings is None:
            try:
                live = live_for(self.ledger, self.config, self.now)
                self._readings = usage(self.ledger, self.config, self.now, live=live)
            except Exception as exc:
                self._readings = exc
        if isinstance(self._readings, Exception):
            raise self._readings
        return self._readings


def dispatch_task(
    task: TaskSpec, ledger: Ledger, config: dict[str, Any]
) -> tuple[TaskSpec, list[dict[str, Any]]]:
    """Resolve fresh dispatch before holds/caps inspect the selected models."""
    return _dispatch_task(task, _AdmissionInputs(ledger, config))


def _dispatch_task(
    task: TaskSpec, inputs: _AdmissionInputs
) -> tuple[TaskSpec, list[dict[str, Any]]]:
    config = inputs.config
    routing = config.get("routing") or {}
    if (
        not any((routing.get(lever) or {}).get("enabled") for lever in ("plan", "implement"))
        and overflow_setting(config) is None
    ):
        return task, []
    held_providers = inputs.provider_holds()
    return route_dispatch(
        task, config, inputs.readings(), inputs.now, held_providers=held_providers
    )


def check(
    task: TaskSpec,
    ledger: Ledger,
    config: dict[str, Any],
    *,
    gate: HoldGate | None = None,
    no_caps: bool = False,
    fork: Fork | None = None,
) -> Skip | None:
    """Return the first per-task skip for a routed task, if any."""
    return _check(task, _AdmissionInputs(ledger, config), gate=gate, no_caps=no_caps, fork=fork)


def _check(
    task: TaskSpec,
    inputs: _AdmissionInputs,
    *,
    gate: HoldGate | None,
    no_caps: bool,
    fork: Fork | None,
) -> Skip | None:
    config = inputs.config
    task_id = task.task_id
    errors = validate_task(task)
    if errors:
        return Skip("invalid", task_id, f"invalid: {'; '.join(errors)}", {"errors": errors})
    armed = fork.tasks(task, config) if fork is not None else [task]
    for candidate in armed:
        missing = missing_models(config, WORK_MODEL_ROLES, candidate)
        if missing:
            return Skip(
                "models",
                task_id,
                models_not_configured_message(missing),
                {"reason": "models_not_configured", "missing": missing},
            )
    held_providers = inputs.provider_holds()
    held = next(
        (
            (name, held_providers[name])
            for candidate in armed
            for name in (
                provider(candidate.models["implement"].render()),
                provider(candidate.models["review"].render()),
            )
            if name in held_providers
        ),
        None,
    )
    if held is not None:
        name, hold = held
        until = float(hold["until"])
        local = datetime.fromtimestamp(until).strftime("%H:%M")
        return Skip(
            "provider",
            task_id,
            f"{name} out of quota until {local}",
            {"reason": f"quota:{name}", "until": until},
        )
    enforced, _source = caps_enforcement(inputs.ledger, config)
    if enforced and not no_caps:
        block = stop_block(inputs.readings(), config, task, inputs.now)
        if block is not None and str(block["reason"]).startswith("never_startable:"):
            return Skip(
                "never_startable",
                task_id,
                f"{block['reason']}: {never_startable_text(block)}",
                block,
            )
        if block is not None:
            detail = str(block["reason"])
            if block.get("until"):
                local = datetime.fromtimestamp(float(block["until"])).strftime("%H:%M")
                detail += (
                    f" ({block['fraction']:.0%} used + "
                    f"${block.get('projection_usd', task.budget.max_cost_usd):g} "
                    f"projected; fits again {local})"
                )
            return Skip("caps", task_id, detail, block)
    if gate is not None:
        hold_check = gate.check(str(task.project))
        if hold_check.status == "blocked":
            return Skip("leeboard", task_id, hold_check.skip_text(), hold_check.skip_payload())
    return None
