"""Atomic ``status.json`` writer (spec §5.1)."""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

from helmraiser.config import load_config
from helmraiser.ledger.db import (
    BATCH_TERMINAL,
    IDLE_RUN_STATUSES,
    RESUMING_RUN_STATUS,
    TERMINAL_RUN_STATUSES,
    Ledger,
    ProjectScope,
    default_data_dir,
    review_park,
)
from helmraiser.ledger.rundir import RunDir
from helmraiser.loop import admission, blinding
from helmraiser.loop.batch import batch_payload
from helmraiser.loop.pairs import awaiting_pick_count, run_pair
from helmraiser.loop.preflight_slot import active_checks
from helmraiser.loop.routing import calculate_headroom
from helmraiser.loop.scout_idle import idle_hours_for, idle_settings, pick_idle_lens, project_idle
from helmraiser.loop.spend import (
    caps_enforcement,
    live_for,
    never_startable,
    never_startable_text,
    spend_by_provider,
    usage,
)
from helmraiser.task.loader import TaskLoadError, origin_from_text, parse_task
from helmraiser.task.model import PRIORITIES, TaskOrigin


def status_path(data_dir: Path | None = None) -> Path:
    """``$XDG_RUNTIME_DIR/helmraiser/status.json``, else ``$HELMRAISER_DATA_DIR/status.json``.

    Another data dir (``--data-dir``, such as an eval's) always writes its own
    ``<data_dir>/status.json``: the runtime file shows only the default data dir."""
    default = default_data_dir()
    other = data_dir is not None and data_dir.expanduser().resolve() != default.resolve()
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not other and runtime and Path(runtime).is_dir():
        return Path(runtime) / "helmraiser" / "status.json"
    return (data_dir or default) / "status.json"


def _snapshot_origin(snapshot: Any) -> TaskOrigin | None:
    try:
        origin = origin_from_text(str(snapshot))
    except (TaskLoadError, TypeError, ValueError):
        return None
    if origin is None:
        return None
    return {"kind": origin["kind"], "session": origin["session"]}


def _task_origin(task_row: dict[str, Any]) -> TaskOrigin | None:
    return _snapshot_origin(task_row.get("snapshot"))


def held_task_text(task_id: str, hold: dict[str, Any]) -> str:
    """Format an admission skip or a legacy project-run and/or dependency hold."""
    if "kind" in hold:
        return f"{task_id}: {hold['text']}"
    text = task_id
    if "run_id" in hold:
        wait = f"awaiting {hold['pending']} approval" if hold["pending"] else str(hold["status"])
        text += f" by run {str(hold['run_id'])[:8]} ({wait})"
    if hold.get("reason") in ("project_busy", "paths_overlap"):
        text += f" {hold['reason']}"
        if hold.get("other_task_id"):
            text += f" with {hold['other_task_id']}"
        if hold.get("detail"):
            text += f": {hold['detail']}"
    if hold.get("reason") == "depends_on":
        text += " depends_on: " + "; ".join(item["text"] for item in hold["unmet"])
    return text


def run_origin(run_id: str, data_dir: Path | None) -> TaskOrigin | None:
    """Read origin from a run's immutable task snapshot, if available and valid."""
    try:
        return _snapshot_origin(RunDir(run_id, data_dir).task_md.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return None


def pair_field(ledger: Ledger, run_id: str) -> dict[str, Any]:
    """``{"pair": {task_id, label, picked, awaiting_pick}}`` for a paired run's status
    row, with the blind label and never the arm. Empty for an unpaired run, whose row
    keeps its shape."""
    pair = run_pair(ledger, run_id)
    return {"pair": pair} if pair is not None else {}


def parked_review(
    ledger: Ledger, run: Mapping[str, Any], holds: Mapping[str, Mapping[str, Any]]
) -> dict[str, Any] | None:
    """Present the review hold without revealing a blinded run's provider."""
    parked = review_park(run, holds)
    if parked is not None and blinding.blinded(ledger, str(run["run_id"])):
        parked["provider"] = blinding.HIDDEN
    return parked


def ended_since(ledger: Ledger, status: str, cutoff: float) -> list[dict[str, Any]]:
    """Runs with ``status`` whose run *ended* at or after ``cutoff`` (whenever they
    started). A landed run's end is the end of its review, not the merge."""
    return [
        r
        for r in ledger.list_runs(status=status)
        if r["ended_at"] and float(r["ended_at"]) >= cutoff
    ]


def failed_since(ledger: Ledger, cutoff: float) -> list[dict[str, Any]]:
    """Runs that *ended* as failed at or after ``cutoff`` (whenever they started)."""
    return ended_since(ledger, "failed", cutoff)


def never_startable_rows(
    queued: list[dict[str, Any]], config: dict[str, Any]
) -> list[dict[str, Any]]:
    """Queued tasks whose projection alone reaches ``stop_at``: ``work`` never starts
    them. Each row is the task plus the ``never_startable`` block and its ``text``."""
    rows = []
    for task in queued:
        try:
            spec = parse_task(str(task["snapshot"]), Path(str(task["source_path"])), config)
        except Exception:
            # Admission reports unloadable tasks; don't fail the projection list on them.
            continue
        block = never_startable(config, spec)
        if block is not None:
            rows.append(
                {
                    "task_id": task["task_id"],
                    "id": task["id"],
                    "title": task["title"],
                    "project": task["project"],
                    "origin": _task_origin(task),
                    **block,
                    "text": never_startable_text(block),
                }
            )
    return rows


def _iso_timestamp(value: float) -> str:
    return datetime.fromtimestamp(value, tz=UTC).isoformat()


def build_scout_status(
    ledger: Ledger,
    config: dict[str, Any],
    now: float,
    worker: dict[str, Any],
) -> dict[str, Any]:
    """Build the owner-facing state of scout activity and idle scheduling."""
    from helmraiser.loop.scout_lenses import scout_lens_settings
    from helmraiser.loop.scout_state import (
        ScoutError,
        configured_focus_projects,
        configured_paused_projects,
        scout_gate,
    )

    focus_projects = configured_focus_projects(config)
    paused_projects = configured_paused_projects(config)
    marks = ledger.idle_scout_marks()
    marked_ids = {mark["scout_id"] for mark in marks}
    ledger_running = [row for row in ledger.list_scouts() if row["outcome"] == "running"]
    running_by_id = {str(row["id"]): row for row in ledger_running}
    children = list(worker.get("children") or [])
    scout_children = [
        child for child in children if child.get("kind") == "scout" and child.get("scout_id")
    ]
    running_projects = {
        str(Path(str(row["project"])).expanduser().resolve()) for row in ledger_running
    }
    running_projects.update(
        str(Path(str(child["project"])).expanduser().resolve())
        for child in children
        if child.get("project")
    )
    maximum = worker.get("max_parallel_runs")
    slots_busy = (
        worker.get("state") == "running" and isinstance(maximum, int) and len(children) >= maximum
    )

    pending = []
    for request in ledger.list_scout_requests():
        project = str(Path(str(request["project"])).expanduser().resolve())
        reason: str | None = None
        if ledger.is_paused() is not None:
            reason = "queue paused"
        elif project in running_projects:
            reason = "project busy"
        else:
            try:
                scout_gate(
                    Path(project),
                    ledger,
                    config,
                    now,
                    refresh=False,
                    ignore_enabled_and_cooldown=True,
                    lens=request["lens"],
                )
            except ScoutError as exc:
                reason = exc.wait_reason
            if reason is None and slots_busy:
                reason = "slots busy"
        pending.append(
            {
                "project": project,
                "lens": request["lens"],
                "requested_at": _iso_timestamp(float(request["requested_at"])),
                "wait_reason": reason,
            }
        )

    running = [
        {
            "project": str(Path(str(row["project"])).expanduser().resolve()),
            "scout_id": str(row["id"]),
            "lens": row["lens"],
            "started_at": _iso_timestamp(float(row["started_at"])),
            "idle": str(row["id"]) in marked_ids,
        }
        for row in ledger_running
    ]
    for child in scout_children:
        scout_id = str(child["scout_id"])
        if scout_id in running_by_id:
            continue
        running.append(
            {
                "project": str(Path(str(child["project"])).expanduser().resolve()),
                "scout_id": scout_id,
                "lens": child["lens"],
                "started_at": _iso_timestamp(float(child["started_at"])),
                "idle": scout_id in marked_ids,
            }
        )
    running.sort(key=lambda row: (row["started_at"], row["scout_id"]))

    recent = []
    for row in ledger.list_scouts():
        ended_at = row.get("ended_at")
        if ended_at is None or float(ended_at) < now - 24 * 3600:
            continue
        report = Path(str(row["report_path"])).expanduser().resolve()
        recent.append(
            {
                "project": str(Path(str(row["project"])).expanduser().resolve()),
                "scout_id": str(row["id"]),
                "lens": row["lens"],
                "ended_at": _iso_timestamp(float(ended_at)),
                "ok": row["outcome"] == "succeeded",
                "drafts": len(row["drafts_written"]),
                "report": str(report),
                "error": row.get("error"),
                "idle": str(row["id"]) in marked_ids,
            }
        )
    recent.sort(key=lambda row: row["ended_at"], reverse=True)
    return {
        "lenses": scout_lens_settings(config, ledger),
        "focus_projects": [str(path) for path in focus_projects],
        "paused_projects": [str(path) for path in paused_projects],
        "pending": pending,
        "running": running,
        "recent": recent,
        "idle": _build_idle_scout_status(
            ledger,
            config,
            now,
            focus_projects=focus_projects,
            paused_projects=set(paused_projects),
            marks=marks,
            running_projects=running_projects,
            slots_busy=slots_busy,
        ),
    }


def _build_idle_scout_status(
    ledger: Ledger,
    config: dict[str, Any],
    now: float,
    *,
    focus_projects: tuple[Path, ...],
    paused_projects: set[Path],
    marks: list[dict[str, Any]],
    running_projects: set[str],
    slots_busy: bool,
) -> dict[str, Any]:
    from helmraiser.loop.scout_state import ScoutError, scout_gate

    try:
        settings = idle_settings(config)
    except ScoutError as exc:
        return {"enabled": False, "error": str(exc)}
    if not settings.enabled:
        return {"enabled": False}

    projects = []
    for repo in focus_projects:
        if repo in paused_projects or (settings.projects and repo not in settings.projects):
            continue
        project = str(repo)
        observation = ledger.head_observation(project)
        # Even if an observation arrives during this check, never fall back to Git.
        head = observation["head"] if observation is not None else ""
        lens: str | None = None
        reason: str | None = None
        if observation is not None:
            try:
                lens = pick_idle_lens(repo, ledger, config, now, settings, current_head=head)
            except ScoutError as exc:
                reason = exc.wait_reason or "blocked"
        if project in running_projects:
            reason = "project busy"
        elif slots_busy:
            reason = "slots busy"
        elif reason is None:
            try:
                scout_gate(
                    repo,
                    ledger,
                    config,
                    now,
                    lens=lens or settings.lenses[0],
                    idle=True,
                    refresh=False,
                    current_head=head,
                )
            except ScoutError as exc:
                reason = exc.wait_reason or "blocked"
        projects.append(
            {
                "project": project,
                "idle_hours": idle_hours_for(settings, repo),
                "idle": project_idle(ledger, repo, now, settings),
                "idle_since": (
                    _iso_timestamp(float(observation["since"])) if observation is not None else None
                ),
                "next_lens": lens,
                "wait_reason": reason,
            }
        )
    return {
        "enabled": True,
        "idle_hours": settings.idle_hours,
        "max_per_day": settings.max_per_day,
        "started_24h": sum(mark["started_at"] > now - 86400 for mark in marks),
        "lenses": list(settings.lenses),
        "projects": projects,
    }


def build_batch_status(
    ledger: Ledger, now: float, worker: dict[str, Any], batch_skips: list[admission.Skip]
) -> dict[str, Any]:
    """Project active and recently ended jobs without reading items or results."""
    skip_text = {skip.task_id: skip.text for skip in batch_skips}
    children = worker.get("children") or []
    maximum = worker.get("max_parallel_runs")
    slots_busy = (
        worker.get("state") == "running" and isinstance(maximum, int) and len(children) >= maximum
    )
    data_dir = ledger.db_path.parent
    counts = {"queued_count": 0, "running_count": 0, "paused_count": 0}
    active = []
    ended = []
    with ledger.read_snapshot():
        fallback = (
            "queue paused"
            if ledger.is_paused() is not None
            else "slots busy" if slots_busy else None
        )
        for job in ledger.list_batch_jobs():
            job_id, status = job["job_id"], job["status"]
            count_key = f"{status}_count"
            if count_key in counts:
                counts[count_key] += 1
                row = batch_payload(ledger, data_dir, job_id)
                row["wait_reason"] = skip_text.get(job_id, fallback) if status == "queued" else None
                active.append(row)
            elif status in BATCH_TERMINAL and job["ended_at"] is not None:
                end = float(job["ended_at"])
                if end >= now - 24 * 3600:
                    ended.append((end, job_id))
        ended.sort(key=lambda row: row[0], reverse=True)
        recent = [batch_payload(ledger, data_dir, job_id) for _, job_id in ended]
    return {**counts, "active": active, "recent": recent}


def build_status(
    ledger: Ledger,
    now: float | None = None,
    config: dict[str, Any] | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    from helmraiser.cli.worker_commands import (
        worker_payload,  # local import: avoids an import cycle
    )

    now = now if now is not None else time.time()
    config = config if config is not None else load_config()
    resume_holds = ledger.resume_holds(config=config)
    held_providers = ledger.provider_holds(now)
    worker = worker_payload(data_dir)
    running: list[dict[str, Any]] = []
    resuming: list[dict[str, Any]] = []
    reworked: list[dict[str, Any]] = []
    for run in ledger.list_runs():
        requests = ledger.reworks(str(run["run_id"]))
        ended = run["status"] in TERMINAL_RUN_STATUSES
        history = {"rework_rounds": len(requests)} if requests else {}
        if requests and (
            not ended or float(run["ended_at"] or run["started_at"]) >= now - 24 * 3600
        ):
            reworked.append(
                {
                    "run_id": run["run_id"],
                    "task": run["task_id"],
                    "status": run["status"],
                    **history,
                    **({"reworks": requests} if not ended else {}),
                    **pair_field(ledger, str(run["run_id"])),
                }
            )
        if run["status"] == RESUMING_RUN_STATUS:
            task = ledger.get_task(run["task_id"])
            parked = parked_review(ledger, run, held_providers)
            resuming.append(
                {
                    "run_id": run["run_id"],
                    "task": run["task_id"],
                    "project": run["project"],
                    "id": task["id"] if task else None,
                    "title": task["title"] if task else None,
                    "stage": run["stage"],
                    "held_by": resume_holds.get(run["run_id"]),
                    **({"parked": parked} if parked is not None else {}),
                    **history,
                    "origin": run_origin(str(run["run_id"]), data_dir),
                    **pair_field(ledger, str(run["run_id"])),
                }
            )
            continue
        if ended or run["status"] in IDLE_RUN_STATUSES:
            continue
        task = ledger.get_task(run["task_id"])
        running.append(
            {
                "run_id": run["run_id"],
                "task": run["task_id"],
                "project": run["project"],
                "id": task["id"] if task else None,
                "title": task["title"] if task else None,
                "stage": run["stage"],
                **history,
                "iteration": len(ledger.iterations(run["run_id"])),
                "cost_usd": round(float(run["cost_usd"] or 0.0), 4),
                "minutes": int((now - float(run["started_at"])) // 60),
                "origin": run_origin(str(run["run_id"]), data_dir),
                **pair_field(ledger, str(run["run_id"])),
            }
        )
    failed_24h = len(failed_since(ledger, now - 24 * 3600))
    draft_counts: dict[str, int] = {}
    for task in ledger.list_tasks(status="draft"):
        project = str(task["project"])
        draft_counts[project] = draft_counts.get(project, 0) + 1
    caps_enforced = caps_enforcement(ledger, config)[0]
    usage_payload = usage(ledger, config, now, live=live_for(ledger, config, now))
    queued = ledger.list_tasks(status="queued")
    decision = admission.decide(
        ledger,
        config,
        ProjectScope.of(),
        survey=True,
        forks=False,
        readings=usage_payload,
        now=now,
        batches=True,
    )
    held_by = {skip.task_id: dict(skip.payload) for skip in decision.skips if skip.is_hold}
    held_details = held_by | {
        skip.task_id: {**skip.payload, "kind": skip.kind, "text": skip.text}
        for skip in decision.skips
        if skip.kind in ("invalid", "provider", "caps", "never_startable")
    }
    queue_next = [
        {
            "task_id": task["task_id"],
            "id": task["id"],
            "title": task["title"],
            "priority": PRIORITIES[int(task["priority"])],
            "project": task["project"],
            "held_by": held_by.get(task["task_id"]),
            "origin": _task_origin(task),
        }
        for task in queued[:5]
    ]
    held = [
        {
            "task_id": task["task_id"],
            "id": task["id"],
            "title": task["title"],
            "project": task["project"],
            "origin": _task_origin(task),
            **held_details[task["task_id"]],
        }
        for task in queued
        if task["task_id"] in held_details
    ]
    queued_by_id = {task["task_id"]: task for task in queued}
    seen = set(held_details)
    for row in worker["leeboard_holds"]:
        if not isinstance(row, dict):
            continue
        task_id = row.get("task_id")
        if (
            not isinstance(task_id, str)
            or task_id in seen
            or task_id not in queued_by_id
            or not isinstance(row.get("text"), str)
            or type(row.get("checked_at")) not in (int, float)
        ):
            continue
        task = queued_by_id[task_id]
        held.append(
            {
                **row,
                "task_id": task["task_id"],
                "id": task["id"],
                "title": task["title"],
                "project": task["project"],
                "origin": _task_origin(task),
                "kind": "leeboard",
            }
        )
        seen.add(task_id)
    checks = active_checks(data_dir if data_dir is not None else default_data_dir())
    return {
        "updated_at": datetime.fromtimestamp(now, tz=UTC).isoformat(),
        "queued_count": len(queued),
        "drafts": dict(sorted(draft_counts.items())),
        "drafts_counted_kinds": ["scout", "manual"],
        "queue_next": queue_next,
        "held": held,
        "never_startable": never_startable_rows(queued, config) if caps_enforced else [],
        "running": running,
        "resuming": resuming,
        "reworks": reworked,
        "awaiting_count": len(ledger.list_runs(status="awaiting_approval")),
        "awaiting_pick_count": awaiting_pick_count(ledger),
        "failed_24h_count": failed_24h,
        "spend": spend_by_provider(ledger, now),
        "usage": usage_payload,
        "routing": {"headroom": calculate_headroom(usage_payload, config, now)},
        "scouts": build_scout_status(ledger, config, now, worker),
        "batches": build_batch_status(ledger, now, worker, decision.batch_skips),
        "caps_enforced": caps_enforced,
        "paused": ledger.is_paused(),
        "held_providers": held_providers,
        "worker": worker,
        "preflight_check": checks[0] if checks else None,
        "preflight_checks": checks,
    }


def _normalized_status(payload: dict[str, Any]) -> dict[str, Any]:
    """Ignore the timestamp and paced values that can drift without a state change."""
    result = payload.copy()
    result.pop("updated_at", None)
    routing = result.get("routing")
    if not isinstance(routing, dict) or not isinstance(headroom := routing.get("headroom"), dict):
        return result

    normalized_headroom = headroom.copy()
    for provider, windows in headroom.items():
        if not isinstance(windows, dict):
            continue
        normalized_headroom[provider] = windows.copy()
        for window, values in windows.items():
            if isinstance(values, dict):
                normalized_headroom[provider][window] = {
                    k: v for k, v in values.items() if k not in ("elapsed", "headroom")
                }
    result["routing"] = {**routing, "headroom": normalized_headroom}
    return result


def _json_equal(left: Any, right: Any) -> bool:
    """Compare JSON values without treating booleans as numbers."""
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _json_equal(v, right[k]) for k, v in left.items()
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return bool(left == right)


def _invalid_constant(value: str) -> NoReturn:
    raise ValueError(f"non-JSON constant {value}")


def _read_status(path: Path) -> dict[str, Any] | None:
    try:
        existing = json.loads(path.read_text(encoding="utf-8"), parse_constant=_invalid_constant)
    except (OSError, ValueError, RecursionError):
        return None
    return existing if isinstance(existing, dict) else None


def scout_status_changed(ledger: Ledger, data_dir: Path) -> bool:
    """Compare scouts alone: unrelated fields like an empty 5h window's reset drift each poll."""
    from helmraiser.cli.worker_commands import worker_payload

    existing = _read_status(status_path(data_dir))
    if existing is None:
        return True
    scouts = build_scout_status(ledger, load_config(), time.time(), worker_payload(data_dir))
    return not _json_equal(existing.get("scouts"), scouts)


def write_status_atomic(payload: dict[str, Any], path: Path) -> Path:
    """Replace a missing, invalid or materially changed snapshot atomically."""
    existing = _read_status(path)
    try:
        if existing is not None and _json_equal(
            _normalized_status(existing), _normalized_status(payload)
        ):
            return path
    except RecursionError:
        pass

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".status-", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return path


def write_status(ledger: Ledger, data_dir: Path | None = None) -> Path:
    return write_status_atomic(build_status(ledger, data_dir=data_dir), status_path(data_dir))
