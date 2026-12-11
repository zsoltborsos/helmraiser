"""Queued-task admission and fresh dispatch routing."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from helmraiser.ledger.db import Ledger
from helmraiser.loop.routing import overflow_setting, route_dispatch
from helmraiser.loop.spend import live_for, usage
from helmraiser.task.model import TaskSpec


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
