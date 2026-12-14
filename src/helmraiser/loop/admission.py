"""Queue admission and fresh task dispatch routing."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from helmraiser.config import WORK_MODEL_ROLES, missing_models, models_not_configured_message
from helmraiser.ledger.db import Ledger, ProjectScope
from helmraiser.leeboard import HoldGate
from helmraiser.loop.batch import batch_dir
from helmraiser.loop.routing import overflow_setting, pool_settings, route_dispatch
from helmraiser.loop.spend import (
    batch_stop_block,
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

if TYPE_CHECKING:
    from helmraiser.loop.experiments import Fork

SkipKind = Literal[
    "project",
    "dependency",
    "invalid",
    "models",
    "provider",
    "caps",
    "never_startable",
    "leeboard",
    "batch_error",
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
    next_batch: dict[str, Any] | None = None
    batch_skips: list[Skip] = field(default_factory=list)


class _AdmissionInputs:
    """Read shared dispatch and admission inputs lazily, once per pass."""

    def __init__(
        self,
        ledger: Ledger,
        config: dict[str, Any],
        readings: Mapping[str, Any] | None,
        now: float | None,
    ) -> None:
        self.ledger = ledger
        self.config = config
        self.now = now if now is not None else datetime.now(UTC).timestamp()
        self._holds: dict[str, dict[str, Any]] | Exception | None = None
        self._readings: dict[str, Any] | Exception | None = (
            dict(readings) if readings is not None else None
        )
        self._experiment_active: bool | Exception | None = None
        self._caps_enforced: bool | None = None

    def experiment_active(self) -> bool:
        if self._experiment_active is None:
            try:
                row = self.ledger.active_experiment() if self.ledger.experiments_available else None
                self._experiment_active = row is not None and (
                    row["end_at"] is None or self.now < float(row["end_at"])
                )
            except Exception as exc:
                self._experiment_active = exc
        if isinstance(self._experiment_active, Exception):
            raise self._experiment_active
        return self._experiment_active

    def observe_fork(self) -> bool:
        """Correct a stale pool snapshot when fork evaluation finds an experiment."""
        if self._experiment_active is not False:
            return False
        self._experiment_active = True
        return True

    def caps_enforced(self, *, for_pool: bool = False) -> bool:
        if self._caps_enforced is not None:
            return self._caps_enforced
        enforced, _source = caps_enforcement(self.ledger, self.config)
        if for_pool:
            self._caps_enforced = enforced
        return enforced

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
    task: TaskSpec, inputs: _AdmissionInputs, *, no_caps: bool
) -> tuple[TaskSpec, list[dict[str, Any]]]:
    config = inputs.config
    routing = config.get("routing") or {}
    try:
        pool_enabled = pool_settings(config) is not None
        pool_invalid = False
    except ValueError:
        # Dispatch owns the invalid-config decision; no pool inputs are needed for it.
        pool_enabled, pool_invalid = False, True
    if (
        not any((routing.get(lever) or {}).get("enabled") for lever in ("plan", "implement"))
        and overflow_setting(config) is None
        and not (pool_enabled or pool_invalid)
    ):
        return task, []
    held_providers = inputs.provider_holds()
    return route_dispatch(
        task,
        config,
        inputs.readings(),
        inputs.now,
        held_providers=held_providers,
        experiment_active=pool_enabled and inputs.experiment_active(),
        caps_enforced=pool_enabled and not no_caps and inputs.caps_enforced(for_pool=True),
    )


def _invalid_skip(task_id: str, task: TaskSpec) -> Skip | None:
    errors = validate_task(task)
    if not errors:
        return None
    return Skip("invalid", task_id, f"invalid: {'; '.join(errors)}", {"errors": errors})


def _models_skip(task_id: str, task: TaskSpec, config: dict[str, Any]) -> Skip | None:
    missing = missing_models(config, WORK_MODEL_ROLES, task)
    if not missing:
        return None
    return Skip(
        "models",
        task_id,
        models_not_configured_message(missing),
        {"reason": "models_not_configured", "missing": missing},
    )


def _provider_skip(item_id: str, name: str, hold: Mapping[str, Any]) -> Skip:
    until = float(hold["until"])
    local = datetime.fromtimestamp(until).strftime("%H:%M")
    return Skip(
        "provider",
        item_id,
        f"{name} out of quota until {local}",
        {"reason": f"quota:{name}", "until": until},
    )


def _check(
    task_id: str,
    task: TaskSpec,
    inputs: _AdmissionInputs,
    records: list[dict[str, Any]],
    *,
    gate: HoldGate | None,
    no_caps: bool,
    fork: Fork | None,
) -> Skip | None:
    config = inputs.config
    if invalid := _invalid_skip(task_id, task):
        return invalid
    armed = fork.tasks(task, config) if fork is not None else [task]
    for candidate in armed:
        if missing := _models_skip(task_id, candidate, config):
            return missing
    held_providers = inputs.provider_holds()
    pool_selected = fork is None and any(
        record["lever"] == "implement" and record.get("pool", {}).get("outcome") == "pool_selected"
        for record in records
    )
    for candidate in armed:
        implement = candidate.models["implement"]
        models = [implement]
        if not pool_selected:
            models.append(candidate.models["review"])
        elif candidate.policy == "approve-plan-first" or (
            candidate.plan_explicit and candidate.plan is True
        ):
            models.append(candidate.models.get("plan", implement))
        for model in models:
            name = provider(model.model)
            if name in held_providers:
                return _provider_skip(task_id, name, held_providers[name])
    if inputs.caps_enforced() and not no_caps:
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


def _check_batch(job: dict[str, Any], inputs: _AdmissionInputs, *, no_caps: bool) -> Skip | None:
    job_id, name = job["job_id"], job["provider"]
    held = inputs.provider_holds().get(name)
    if held is not None:
        return _provider_skip(job_id, name, held)
    enforced, _source = caps_enforcement(inputs.ledger, inputs.config)
    if enforced and not no_caps:
        block = batch_stop_block(inputs.readings(), inputs.config, name)
        if block is not None:
            detail = str(block["reason"])
            if block.get("until") is not None:
                local = datetime.fromtimestamp(float(block["until"])).strftime("%H:%M")
                detail += f" ({block['fraction']:.0%} used; fits again at {local})"
            return Skip("caps", job_id, detail, block)
    if not (batch_dir(inputs.ledger.db_path.parent, job_id) / "items.jsonl").is_file():
        message = "items file missing"
        return Skip("invalid", job_id, f"invalid: {message}", {"errors": [message]})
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
    now: float | None = None,
    batches: bool = False,
) -> Decision:
    """Find the first startable queue item and explain the items passed over.

    Survey walks one ordered queue and hold snapshot, even past a pause or selection.
    Use ``forks=False`` to omit arm selection and expiry writes, but not pool gating.
    Foreground work requires the queued task's models before routing or applying arms.
    Routing, the experiment quota brake and caps share one set of usage readings.
    Supplied readings are reused instead of being fetched.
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
    inputs = _AdmissionInputs(ledger, config, readings, now)
    surveyed = _survey_queue(ledger, config, scope, excluded) if survey else None

    def limit_reached() -> bool:
        return max_skips is not None and len(skips) + len(errors) >= max_skips

    while not limit_reached():
        row = (
            next(surveyed, None)
            if surveyed is not None
            else ledger.next_queued(scope=active_scope, exclude=excluded, config=config)
        )
        if row is None:
            break
        if isinstance(row, Skip):
            skips.append(row)
            continue
        task_id, project = row["task_id"], row["project"]
        if not survey:
            excluded.add(task_id)
        try:
            parsed = parse_task(row["snapshot"], Path(row["source_path"]), config)
            skip = _models_skip(task_id, parsed, config) if require_base_models else None
            if skip is not None:
                skip = _invalid_skip(task_id, parsed) or skip
            else:
                effective, records = _dispatch_task(parsed, inputs, no_caps=no_caps)
                candidate_fork: Fork | None = None
                if forks:
                    from helmraiser.loop.experiments import fork_decision

                    candidate_fork = fork_decision(
                        effective, ledger, config, inputs.now, readings=inputs.readings
                    )
                    if candidate_fork is not None and inputs.observe_fork():
                        # Start over from the snapshot so arms inherit no pool choices.
                        effective, records = _dispatch_task(parsed, inputs, no_caps=no_caps)
                skip = _check(
                    task_id,
                    effective,
                    inputs,
                    records,
                    gate=gate,
                    no_caps=no_caps,
                    fork=candidate_fork,
                )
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

    next_batch = None
    batch_skips: list[Skip] = []
    if batches and scope.include is None:
        for job in ledger.list_batch_jobs("queued"):
            job_id = job["job_id"]
            if job_id in exclude:
                continue
            try:
                batch_skip = _check_batch(job, inputs, no_caps=no_caps)
            except Exception as exc:
                error = str(exc)
                batch_skip = Skip(
                    "batch_error", job_id, f"batch check failed: {error}", {"error": error}
                )
            if batch_skip is not None:
                batch_skips.append(batch_skip)
            elif next_batch is None:
                next_batch = job
                if not survey:
                    break
        if (
            paused is not None
            or next_batch is not None
            and next_task is not None
            and (next_batch["priority"], next_batch["queued_at"])
            >= (next_task["priority"], next_task["queued_at"])
        ):
            next_batch = None
        if next_batch is not None:
            next_task, task, routing, fork = None, None, [], None

    return Decision(
        next_task=next_task,
        task=task,
        routing=routing,
        fork=fork,
        paused=paused,
        skips=skips,
        errors=errors,
        checked_projects=frozenset(checked_projects),
        next_batch=next_batch,
        batch_skips=batch_skips,
    )


def resumable_batches(
    ledger: Ledger,
    config: dict[str, Any],
    now: float,
    *,
    no_caps: bool,
    on_error: Callable[[str, str], None] | None = None,
) -> list[dict[str, Any]]:
    """Find automatically resumable jobs; report a failed check without resuming it."""
    paused = ledger.list_batch_jobs("paused")
    if not paused:
        return []
    inputs = _AdmissionInputs(ledger, config, None, now)
    enforced = False if no_caps else None
    ready = []
    for job in paused:
        kind, name = job["pause_kind"], job["provider"]
        try:
            if kind == "quota" and name not in inputs.provider_holds():
                ready.append(job)
            elif kind == "usage":
                if enforced is None:
                    enforced = caps_enforcement(ledger, config)[0]
                if not enforced or batch_stop_block(inputs.readings(), config, name) is None:
                    ready.append(job)
        except Exception as exc:
            if on_error is not None:
                on_error(job["job_id"], str(exc))
    return ready


def _survey_queue(
    ledger: Ledger, config: dict[str, Any], scope: ProjectScope, exclude: Collection[str]
) -> Iterator[dict[str, Any] | Skip]:
    # Status readers can use admission without a module-level import cycle.
    from helmraiser.loop.status import held_task_text

    held = ledger.held_tasks(scope=scope, config=config)
    for row in ledger.list_tasks(status="queued"):
        task_id = row["task_id"]
        if task_id in exclude or not scope.matches(row["project"]):
            continue
        if task_id in held:
            hold = held[task_id]
            kind: SkipKind = "project" if "run_id" in hold else "dependency"
            yield Skip(kind, task_id, held_task_text(task_id, hold), hold)
        else:
            yield row
