"""Settings and eligibility helpers for idle-time scouts."""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from helmraiser.config import DEFAULT_ROUTING
from helmraiser.ledger.db import Ledger
from helmraiser.loop.scout_lenses import LENSES
from helmraiser.loop.scout_state import (
    ScoutError,
    check_project_free,
    scout_due_at,
    scout_lens_draft_blocks,
)


@dataclass(frozen=True)
class IdleSettings:
    enabled: bool
    idle_hours: float
    max_per_day: int
    lenses: tuple[str, ...]
    projects: dict[Path, float | None]


def _positive_hours(value: object, key: str) -> float:
    message = f"{key} must be a finite positive number"
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ScoutError(message)
    try:
        hours = float(value)
    except OverflowError as exc:
        raise ScoutError(message) from exc
    if not math.isfinite(hours) or hours <= 0:
        raise ScoutError(message)
    return hours


def idle_settings(config: dict[str, Any]) -> IdleSettings:
    """Validate idle settings on use, including configs that have not been loaded."""
    values = config
    key = ""
    for section in ("routing", "scout", "idle"):
        key = f"{key}.{section}" if key else section
        values = values.get(section, {})
        if not isinstance(values, dict):
            raise ScoutError(f"{key} must be an object")
    values = {**DEFAULT_ROUTING["scout"]["idle"], **values}

    enabled = values["enabled"]
    if not isinstance(enabled, bool):
        raise ScoutError(f"{key}.enabled must be a boolean")
    hours = _positive_hours(values["idle_hours"], f"{key}.idle_hours")
    maximum = values["max_per_day"]
    if isinstance(maximum, bool) or not isinstance(maximum, int) or maximum <= 0:
        raise ScoutError(f"{key}.max_per_day must be a positive integer")

    lenses = values["lenses"]
    if not isinstance(lenses, list) or not lenses:
        raise ScoutError(f"{key}.lenses must be a non-empty list of lens names")
    seen: set[str] = set()
    for lens in lenses:
        if not isinstance(lens, str) or lens not in LENSES:
            raise ScoutError(f"{key}.lenses has an unknown lens: {lens!r}")
        if lens in seen:
            raise ScoutError(f"{key}.lenses has a duplicate lens: {lens!r}")
        seen.add(lens)

    projects = values["projects"]
    if not isinstance(projects, dict):
        raise ScoutError(f"{key}.projects must be an object")
    overrides: dict[Path, float | None] = {}
    for path, entry in projects.items():
        entry_key = f"{key}.projects[{path!r}]"
        if not isinstance(path, str) or not path:
            raise ScoutError(f"{entry_key} must use a non-empty string path")
        if not isinstance(entry, dict):
            raise ScoutError(f"{entry_key} must be an object")
        for field in entry:
            if field != "idle_hours":
                raise ScoutError(f"{entry_key} has an unknown key: {field!r}")
        try:
            resolved = Path(path).expanduser().resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise ScoutError(f"{entry_key} cannot be resolved: {exc}") from exc
        overrides[resolved] = (
            _positive_hours(entry["idle_hours"], f"{entry_key}.idle_hours") if entry else None
        )
    return IdleSettings(enabled, hours, maximum, tuple(lenses), overrides)


def idle_hours_for(settings: IdleSettings, repo: Path) -> float:
    """Return the project's override or the global idle threshold."""
    override = settings.projects.get(repo.expanduser().resolve())
    return settings.idle_hours if override is None else override


def pick_idle_lens(
    repo: Path,
    ledger: Ledger,
    config: dict[str, Any],
    now: float,
    settings: IdleSettings,
    current_head: str | None = None,
) -> str:
    """Choose an uncapped due lens by oldest success, in settings order on ties."""
    resolved = repo.expanduser().resolve()
    scouts = ledger.list_scouts(str(resolved))
    due = [
        lens
        for lens in settings.lenses
        if scout_due_at(
            resolved, ledger, config, lens=lens, scouts=scouts, current_head=current_head
        )
        <= now
    ]
    if not due:
        raise ScoutError("no idle scout lens is due", wait_reason="cooldown")

    def last_success(lens: str) -> float:
        return max(
            (
                float(row["ended_at"] if row["ended_at"] is not None else row["started_at"])
                for row in scouts
                if row["lens"] == lens and row["outcome"] == "succeeded"
            ),
            default=float("-inf"),
        )

    drafts = ledger.list_tasks(status="draft", project=str(resolved))
    blocks = scout_lens_draft_blocks(ledger, config, drafts)
    due.sort(key=last_success)
    for lens in due:
        if lens not in blocks:
            return lens
    raise ScoutError(blocks[due[0]], wait_reason="draft cap")


def project_idle(ledger: Ledger, repo: Path, now: float, settings: IdleSettings) -> bool:
    """Check recorded idle time and project work, without reading Git or checking scout caps."""
    resolved = repo.expanduser().resolve()
    try:
        check_project_free(ledger, resolved)
    except ScoutError:
        return False
    observation = ledger.head_observation(str(resolved))
    return (
        observation is not None
        and now - float(observation["since"]) >= idle_hours_for(settings, resolved) * 3600
    )
