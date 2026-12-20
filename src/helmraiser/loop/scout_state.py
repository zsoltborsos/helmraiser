"""Read-only scout state for draft listings and scout status."""

from __future__ import annotations

import math
import os
import subprocess
import time
from pathlib import Path, PurePosixPath
from typing import Any

from helmraiser.ledger.db import TERMINAL_RUN_STATUSES, Ledger
from helmraiser.loop import spend
from helmraiser.loop.routing import _under_max_used, calculate_headroom
from helmraiser.task.loader import TaskLoadError, origin_from_text
from helmraiser.utils.markdown import parse_frontmatter

DROP_CLASSES = ("wrong", "unwanted", "duplicate", "unusable")


def draft_staleness(ledger: Ledger, task_id: str) -> list[str] | None:
    """Return the changed files in a scout draft's premise, or None if unknown."""
    preparation = ledger.get_scout_draft(task_id)
    scout = ledger.get_scout(preparation["scout_id"]) if preparation else None
    return _draft_staleness(preparation, scout)


def _draft_staleness(
    preparation: dict[str, Any] | None, scout: dict[str, Any] | None
) -> list[str] | None:
    if preparation is None or scout is None:
        return None
    commit = scout.get("head_commit")
    candidate = preparation.get("candidate")
    if not isinstance(commit, str) or not commit or commit.startswith("-"):
        return None
    if not isinstance(candidate, dict):
        return None

    paths: set[str] = set()
    for field in ("files", "evidence"):
        entries = candidate.get(field)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, str):
                continue
            if field == "evidence":
                entry, _, line = entry.rpartition(":")
                if not line.isdecimal():
                    continue
            path = PurePosixPath(entry)
            if path.parts and not path.is_absolute() and ".." not in path.parts:
                paths.add(path.as_posix())
    if not paths:
        return None

    try:
        result = subprocess.run(
            [
                "git",
                "--literal-pathspecs",
                "diff",
                "--name-only",
                "--no-renames",
                "--no-ext-diff",
                "--no-textconv",
                "-z",
                commit,
                "HEAD",
                "--",
                *sorted(paths),
            ],
            cwd=scout["project"],
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if result.returncode != 0:
        return None
    return sorted(paths.intersection(os.fsdecode(name) for name in result.stdout.split(b"\0")))


def draft_rows(
    ledger: Ledger, *, project: str | None = None, now: float | None = None, reported: bool = False
) -> list[dict[str, Any]]:
    current = time.time() if now is None else now
    rows = []
    for row in ledger.list_tasks(status="reported" if reported else "draft", project=project):
        parsed = parse_frontmatter(str(row["snapshot"]))
        frontmatter = parsed.get("frontmatter") or {}
        source = str(frontmatter.get("source") or "")
        preparation = ledger.get_scout_draft(str(row["task_id"]))
        scout = ledger.get_scout(preparation["scout_id"]) if preparation else None
        path = Path(str(row["source_path"])).resolve()
        try:
            origin = origin_from_text(path.read_text(encoding="utf-8"))
        except (OSError, TaskLoadError):
            origin = None
        rows.append(
            {
                "task_id": str(row["task_id"]),
                "project": str(row["project"]),
                "path": str(path),
                "origin": origin,
                "id": str(row["id"]),
                "title": str(row["title"]),
                "size": str(frontmatter.get("size") or "?"),
                "lens": scout["lens"] if scout else "state",
                "source": source,
                "kind": "scout" if source.startswith("scout") else "manual",
                "age": max(0, int(current - float(row["created_at"]))),
                "intake_status": preparation["intake_status"] if preparation else "not_run",
                "intake_error": preparation["intake_error"] if preparation else None,
                "intake_notes": preparation["intake_notes"] if preparation else [],
                "proposal": preparation["proposal"] if preparation else None,
                "preflight": preparation["preflight"] if preparation else None,
                "stale_files": _draft_staleness(preparation, scout),
            }
        )
        if reported:
            for key, field in (("reason", "report_reason"), ("reported_at", "reported_at")):
                value = frontmatter.get(field)
                rows[-1][key] = str(value) if value is not None else None
    return sorted(rows, key=lambda item: (item["project"], item["id"]))


class ScoutError(Exception):
    """A scout cannot start or violated its output contract."""

    def __init__(self, message: str, *, wait_reason: str | None = None):
        super().__init__(message)
        self.wait_reason = wait_reason


def head_commit(repo: Path) -> str:
    """Return the repository's current commit, or raise a user-facing scout error."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ScoutError(f"git rev-parse HEAD failed: {exc}") from exc
    commit = result.stdout.strip()
    if result.returncode != 0 or not commit:
        detail = (result.stderr or result.stdout).strip() or "empty result"
        raise ScoutError(f"git rev-parse HEAD failed: {detail}")
    return commit


def _routing_scout(config: dict[str, Any]) -> dict[str, Any]:
    routing = config.get("routing") or {}
    scout = routing.get("scout") or {}
    if not isinstance(scout, dict):
        raise ScoutError("routing.scout must be an object")
    return scout


def _configured_projects(values: Any) -> set[Path]:
    if not isinstance(values, list):
        return set()
    return {Path(str(value)).expanduser().resolve() for value in values}


def configured_focus_projects(config: dict[str, Any]) -> tuple[Path, ...]:
    """Resolved focus projects in deterministic supervisor order."""
    return tuple(sorted(_configured_projects(_routing_scout(config).get("focus_projects"))))


def configured_paused_projects(config: dict[str, Any]) -> tuple[Path, ...]:
    """Resolved paused scout projects in deterministic order."""
    return tuple(sorted(_configured_projects(_routing_scout(config).get("paused_projects"))))


def _nonnegative_number(value: Any, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ScoutError(f"{name} must be a non-negative number") from exc
    if not math.isfinite(number) or number < 0:
        raise ScoutError(f"{name} must be a non-negative number")
    return number


def scout_due_at(
    repo: Path,
    ledger: Ledger,
    config: dict[str, Any],
    *,
    lens: str = "state",
    scouts: list[dict[str, Any]] | None = None,
    settings: dict[str, Any] | None = None,
    current_head: str | None = None,
) -> float:
    due_at, _, _ = _scout_schedule(
        repo, ledger, config, lens=lens, scouts=scouts, settings=settings, current_head=current_head
    )
    return due_at


def scout_order_key(
    repo: Path, ledger: Ledger, config: dict[str, Any], *, lens: str
) -> tuple[float, float]:
    """Return the due time and the lens's latest successful finish (or negative infinity)."""
    due_at, last_lens_success_at, _ = _scout_schedule(repo, ledger, config, lens=lens)
    return due_at, last_lens_success_at


def _scout_schedule(
    repo: Path,
    ledger: Ledger,
    config: dict[str, Any],
    *,
    lens: str,
    scouts: list[dict[str, Any]] | None = None,
    settings: dict[str, Any] | None = None,
    current_head: str | None = None,
) -> tuple[float, float, str | None]:
    from helmraiser.loop.scout_lenses import scout_lens_settings, scout_min_gap_hours

    gap = scout_min_gap_hours(_routing_scout(config))
    cooldown = (settings if settings is not None else scout_lens_settings(config, ledger))[lens][
        "cooldown_hours"
    ]
    successful = [
        row
        for row in (scouts if scouts is not None else ledger.list_scouts(str(repo)))
        if (scouts is None or row["project"] == str(repo)) and row["outcome"] == "succeeded"
    ]
    if not successful:
        return float("-inf"), float("-inf"), None

    def completion(row: dict[str, Any]) -> float:
        return float(row["ended_at"] if row["ended_at"] is not None else row["started_at"])

    gap_due = max(map(completion, successful)) + gap * 3600
    latest = max((row for row in successful if row["lens"] == lens), key=completion, default=None)
    last_lens_success_at = float("-inf")
    if latest is not None:
        last_lens_success_at = completion(latest)
        head = current_head if current_head is not None else head_commit(repo)
        cooldown_due = last_lens_success_at + cooldown * 3600
        if latest.get("head_commit") == head and cooldown_due >= gap_due:
            return (
                cooldown_due,
                last_lens_success_at,
                "repository HEAD is unchanged and scout cooldown has not elapsed",
            )
    return gap_due, last_lens_success_at, "scout minimum gap has not elapsed"


def select_scout_model(
    ledger: Ledger, config: dict[str, Any], now: float, usage: dict[str, Any]
) -> str:
    """Return the first usable scout model, or explain why none can start."""
    scout = _routing_scout(config)
    max_used = scout.get("max_used")
    candidates = [str(scout.get("model") or "").strip()]
    fallback = scout.get("fallback")
    if isinstance(fallback, str) and (fallback := fallback.strip()):
        candidates.append(fallback)

    subscriptions = spend.subscriptions(config)
    holds = ledger.provider_holds(now, prune_expired=False)
    headroom = calculate_headroom(usage, config, now)
    reasons = []
    for model in candidates:
        provider = spend.provider(model)
        if not model or provider not in subscriptions:
            reasons.append(
                f"scout subscription is not configured: {model or 'routing.scout.model (unset)'}"
            )
            continue
        if provider in holds:
            reasons.append(f"scout subscription is held: {model}")
            continue
        figures = headroom.get(provider, {})
        if figures.get("has_headroom") or _under_max_used(figures, max_used):
            return model
        reason = "scout subscription has no headroom"
        if max_used is not None:
            reason += f" and is used at or above max_used {max_used}"
        reasons.append(f"{reason}: {model}")
    raise ScoutError("; ".join(reasons), wait_reason="no headroom")


def check_project_free(ledger: Ledger, resolved: Path) -> None:
    """Refuse scouting while the queue is paused or the project has work."""
    if ledger.is_paused() is not None:
        raise ScoutError("queue is paused", wait_reason="queue paused")
    if ledger.list_tasks(status="queued", project=str(resolved)):
        raise ScoutError("project has queued work", wait_reason="project busy")
    active = [
        row
        for row in ledger.list_runs(project=str(resolved))
        if str(row["status"]) not in TERMINAL_RUN_STATUSES
    ]
    if active:
        raise ScoutError(
            f"project has a non-terminal run: {active[0]['status']}",
            wait_reason="project busy",
        )


def scout_lens_draft_blocks(
    ledger: Ledger, config: dict[str, Any], drafts: list[dict[str, Any]]
) -> dict[str, str]:
    """Return refusal messages for capped lenses among a project's pending drafts."""
    from helmraiser.config import DEFAULT_ROUTING, validate_run_limit

    key = "max_pending_per_lens"
    value = _routing_scout(config).get(key, DEFAULT_ROUTING["scout"][key])
    try:
        maximum = validate_run_limit(value, key=f"routing.scout.{key}")
    except ValueError as exc:
        raise ScoutError(str(exc)) from exc

    counts: dict[str, int] = {}
    for draft in drafts:
        preparation = ledger.get_scout_draft(draft["task_id"])
        scout = ledger.get_scout(preparation["scout_id"]) if preparation else None
        if scout is not None:
            lens = scout["lens"]
            counts[lens] = counts.get(lens, 0) + 1
    return {
        lens: f"lens {lens!r} already has {count} pending scout drafts (maximum {maximum})"
        for lens, count in counts.items()
        if count >= maximum
    }


def scout_gate(
    repo: Path,
    ledger: Ledger,
    config: dict[str, Any],
    now: float,
    *,
    refresh: bool = True,
    ignore_enabled_and_cooldown: bool = False,
    lens: str = "state",
    automatic: bool = False,
    idle: bool = False,
    own_scout_id: str | None = None,
    current_head: str | None = None,
) -> str:
    """Return an eligible model if a scout may start for ``repo`` now, otherwise raise.

    ``refresh=False`` reads live usage from its cache (the worker checks every tick
    and must not call the usage APIs that often); a scout itself checks again with a
    fresh reading. Requested scouts may skip only the enabled, minimum-gap, and
    unchanged-HEAD cooldown checks. Idle scouts use their own switch and always
    respect both timing checks. Supply ``current_head`` to avoid reading Git.
    """
    from helmraiser.loop.scout_idle import idle_hours_for, idle_settings
    from helmraiser.loop.scout_lenses import lens_text, scout_lens_settings

    settings = idle_settings(config) if idle else None
    if settings is None:
        lens_text(lens)
    else:
        if not settings.enabled:
            raise ScoutError("routing.scout.idle.enabled is false")
        if lens not in settings.lenses:
            raise ScoutError(f"lens is not in routing.scout.idle.lenses: {lens}")
    scout = _routing_scout(config)
    resolved = repo.expanduser().resolve()
    if settings is None:
        enabled = (
            scout_lens_settings(config, ledger)[lens]["auto"]
            if automatic
            else scout.get("enabled", False)
        )
        if not ignore_enabled_and_cooldown and not enabled:
            raise ScoutError("routing.scout.enabled is false")
    if resolved in configured_paused_projects(config):
        raise ScoutError(f"project is paused for scouting: {resolved}")
    if resolved not in configured_focus_projects(config):
        raise ScoutError(f"project is not in routing.scout.focus_projects: {resolved}")
    if settings is not None and settings.projects and resolved not in settings.projects:
        raise ScoutError(f"project is not in routing.scout.idle.projects: {resolved}")
    check_project_free(ledger, resolved)
    maximum = _nonnegative_number(scout.get("max_pending_drafts", 3), "max_pending_drafts")
    drafts = ledger.list_tasks(status="draft", project=str(resolved))
    if len(drafts) >= maximum:
        raise ScoutError(
            f"project already has {len(drafts)} pending drafts (maximum {maximum:g})",
            wait_reason="draft cap",
        )
    draft_block = scout_lens_draft_blocks(ledger, config, drafts).get(lens)
    if draft_block is not None:
        raise ScoutError(draft_block, wait_reason="draft cap")
    if settings is not None:
        observation = ledger.head_observation(str(resolved))
        hours = idle_hours_for(settings, resolved)
        if observation is not None and current_head is None:
            current_head = head_commit(resolved)
        if observation is None or observation["head"] != current_head:
            raise ScoutError(
                f"project must wait {hours:g} hours after its current HEAD is observed",
                wait_reason="not idle",
            )
        remaining = hours * 3600 - (now - observation["since"])
        if remaining > 0:
            raise ScoutError(
                f"project must wait {remaining / 3600:g} more hours to be idle",
                wait_reason="not idle",
            )
        marks = [mark for mark in ledger.idle_scout_marks() if mark["scout_id"] != own_scout_id]
        if any(mark["project"] == str(resolved) and mark["head"] == current_head for mark in marks):
            raise ScoutError(
                "project already had an idle scout at this HEAD", wait_reason="window used"
            )
        if sum(mark["started_at"] > now - 86400 for mark in marks) >= settings.max_per_day:
            raise ScoutError(
                f"idle scout limit of {settings.max_per_day} starts in 24 hours reached",
                wait_reason="daily cap",
            )
    if idle or not ignore_enabled_and_cooldown:
        due_at, _, blocked_message = _scout_schedule(
            resolved, ledger, config, lens=lens, current_head=current_head
        )
        if blocked_message is not None and due_at > now:
            raise ScoutError(blocked_message)
    live = spend.live_for(ledger, config, now, refresh=refresh)
    usage = spend.usage(ledger, config, now, live=live)
    return select_scout_model(ledger, config, now, usage)
