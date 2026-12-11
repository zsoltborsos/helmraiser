"""Queued-task admission and fresh dispatch routing."""

from __future__ import annotations

from collections import deque
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from helmraiser.config import WORK_MODEL_ROLES, missing_models, models_not_configured_message
from helmraiser.ledger.db import Ledger, ProjectScope
from helmraiser.leeboard import HoldGate
from helmraiser.loop.experiments import Fork, fork_decision
from helmraiser.loop.routing import overflow_setting, route_dispatch
from helmraiser.loop.spend import (
    caps_enforcement,
    live_for,
    never_startable_text,
    provider,
    stop_block,
    usage,
)
from helmraiser.task.loader import parse_task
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


@dataclass(frozen=True)
class TaskError:
    task_id: str
    project: str
    error: Exception


@dataclass(frozen=True)
class Decision:
    next_task: dict[str, Any] | None = None
    task: TaskSpec | None = None
    routing: list[dict[str, Any]] = field(default_factory=list)
    fork: Fork | None = None
    paused: dict[str, Any] | None = None
    skips: list[Skip] = field(default_factory=list)
    errors: list[TaskError] = field(default_factory=list)
    checked_projects: frozenset[str] = frozenset()


class _AdmissionInputs:
    """Read provider holds and subscription usage lazily, once per pass."""

    def __init__(
        self, ledger: Ledger, config: dict[str, Any], readings: Mapping[str, Any] | None
    ) -> None:
        self.ledger = ledger
        self.config = config
        self.now = datetime.now(UTC).timestamp()
        self._holds: dict[str, dict[str, Any]] | Exception | None = None
        self._readings: dict[str, Any] | Exception | None = (
            dict(readings) if readings is not None else None
        )

    def provider_holds(self) -> dict[str, dict[str, Any]]:
        if self._holds is None:
            try:
                self._holds = self.ledger.provider_holds(self.now)
            except Exception as exc:
                self._holds = exc
        if isinstance(self._holds, Exception):
            raise self._holds
        return self._holds

    def readings(self) -> dict[str, Any]:
        if self._readings is None:
            try:
                live = live_for(self.ledger, self.config, self.now)
                self._readings = usage(self.ledger, self.config, self.now, live=live)
            except Exception as exc:
                self._readings = exc
        if isinstance(self._readings, Exception):
            raise self._readings
        return self._readings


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


def _invalid_skip(task: TaskSpec) -> Skip | None:
    errors = validate_task(task)
    if not errors:
        return None
    return Skip("invalid", task.task_id, f"invalid: {'; '.join(errors)}", {"errors": errors})


def _models_skip(task: TaskSpec, config: dict[str, Any]) -> Skip | None:
    missing = missing_models(config, WORK_MODEL_ROLES, task)
    if not missing:
        return None
    return Skip(
        "models",
        task.task_id,
        models_not_configured_message(missing),
        {"reason": "models_not_configured", "missing": missing},
    )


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
    if invalid := _invalid_skip(task):
        return invalid
    armed = fork.tasks(task, config) if fork is not None else [task]
    for candidate in armed:
        if missing := _models_skip(candidate, config):
            return missing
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


def decide(
    ledger: Ledger,
    config: dict[str, Any],
    scope: ProjectScope,
    *,
    gate: HoldGate | None = None,
    exclude: Collection[str] = (),
    no_caps: bool = False,
    forks: bool = True,
    survey: bool = False,
    max_skips: int | None = None,
    require_base_models: bool = False,
    readings: Mapping[str, Any] | None = None,
) -> Decision:
    """Find the first startable queued task and explain the tasks passed over.

    Survey also reports ledger holds and evaluates past a pause or selection.
    Experiment evaluation can end an expired experiment; use ``forks=False`` to omit it.
    Foreground work requires the queued task's models before routing or applying arms.
    Supplied usage readings are reused for routing and caps instead of being fetched.
    """
    paused = ledger.is_paused()
    if (paused is not None and not survey) or (max_skips is not None and max_skips <= 0):
        return Decision(paused=paused)

    next_task = None
    task = None
    routing: list[dict[str, Any]] = []
    fork = None
    skips: list[Skip] = []
    errors: list[TaskError] = []
    checked_projects: set[str] = set()
    excluded = set(exclude)
    active_scope = scope
    inputs = _AdmissionInputs(ledger, config, readings)
    positions, pending_holds = (
        _survey_holds(ledger, config, scope, exclude) if survey else ({}, deque())
    )
    excluded.update(skip.task_id for _, skip in pending_holds)

    def limit_reached() -> bool:
        return max_skips is not None and len(skips) + len(errors) >= max_skips

    while not limit_reached():
        row = ledger.next_queued(scope=active_scope, exclude=excluded, config=config)
        if pending_holds:
            # Merge held rows into the walk, including any after the last eligible row.
            position = (
                len(positions) if row is None else positions.get(row["task_id"], len(positions))
            )
            while pending_holds and pending_holds[0][0] < position and not limit_reached():
                skips.append(pending_holds.popleft()[1])
        if row is None or limit_reached():
            break
        task_id, project = row["task_id"], row["project"]
        excluded.add(task_id)
        try:
            parsed = parse_task(row["snapshot"], Path(row["source_path"]), config)
            skip = _models_skip(parsed, config) if require_base_models else None
            if skip is not None:
                skip = _invalid_skip(parsed) or skip
            else:
                effective, records = _dispatch_task(parsed, inputs)
                candidate_fork = (
                    fork_decision(effective, ledger, config, inputs.now) if forks else None
                )
                skip = _check(effective, inputs, gate=gate, no_caps=no_caps, fork=candidate_fork)
        except Exception as exc:
            if survey:
                message = f"task could not be loaded: {exc}"
                skips.append(Skip("invalid", task_id, f"invalid: {message}", {"errors": [message]}))
            else:
                errors.append(TaskError(task_id, project, exc))
                active_scope = active_scope.without({project})
            continue

        checked_projects.add(project)
        if skip is not None:
            skips.append(skip)
        elif next_task is None:
            next_task, task, routing, fork = row, effective, records, candidate_fork
            if not survey:
                break
    return Decision(
        next_task=next_task,
        task=task,
        routing=routing,
        fork=fork,
        paused=paused,
        skips=skips,
        errors=errors,
        checked_projects=frozenset(checked_projects),
    )


def _survey_holds(
    ledger: Ledger, config: dict[str, Any], scope: ProjectScope, exclude: Collection[str]
) -> tuple[dict[str, int], deque[tuple[int, Skip]]]:
    # Status readers can use admission without a module-level import cycle.
    from helmraiser.loop.status import held_task_text

    held = ledger.held_tasks(scope=scope, config=config)
    positions: dict[str, int] = {}
    skips: deque[tuple[int, Skip]] = deque()
    for position, row in enumerate(ledger.list_tasks(status="queued")):
        task_id = row["task_id"]
        positions[task_id] = position
        if task_id in held and task_id not in exclude and scope.matches(row["project"]):
            hold = held[task_id]
            kind: SkipKind = "project" if "run_id" in hold else "dependency"
            skips.append((position, Skip(kind, task_id, held_task_text(task_id, hold), hold)))
    return positions, skips
