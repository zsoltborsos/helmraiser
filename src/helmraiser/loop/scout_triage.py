"""Judge pending scout drafts without acting on the verdicts."""

from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

from helmraiser.config import DEFAULT_BUDGET, models_not_configured_message
from helmraiser.ledger.db import Ledger
from helmraiser.ledger.rundir import RunDir
from helmraiser.loop import spend
from helmraiser.loop.budget import PAUSE_SECONDS
from helmraiser.loop.intake import INTAKE_TOOLS, intake_wrapper
from helmraiser.loop.scout_state import ScoutError, draft_staleness
from helmraiser.pi.adapter import PiJsonAdapter, session_id_for
from helmraiser.pi.directives import TRIAGE_DIRECTIVE
from helmraiser.pi.events import is_assistant_message_end, usage_of
from helmraiser.pi.protocol import PiAdapter, PiEvent, PiRequest, Usage
from helmraiser.project_notes import inside_without_symlinks, read_project_notes
from helmraiser.task.loader import profile_models
from helmraiser.utils.markdown import parse_frontmatter

_DECISIONS = ("queue", "report", "drop")


def _pending_drafts(ledger: Ledger, project: str, scout_id: str) -> list[dict[str, Any]]:
    return [
        task
        for task in ledger.list_tasks(status="draft", project=project)
        if (draft := ledger.get_scout_draft(task["task_id"])) and draft["scout_id"] == scout_id
    ]


def _decision_timestamp(value: object, fallback: float) -> float:
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if isinstance(value, datetime):
            value = (value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp()
        elif isinstance(value, date):
            value = datetime(value.year, value.month, value.day, tzinfo=UTC).timestamp()
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            return float(value)
    except (ValueError, OverflowError, OSError):
        pass
    return fallback


def owner_decision(task: dict[str, Any]) -> dict[str, Any] | None:
    """Read the owner's current decision from a ledger task row."""
    status = task["status"]
    if status == "draft":
        return None
    drop_class = reason = None
    if status in ("reported", "dropped"):
        meta = parse_frontmatter(task["snapshot"])["frontmatter"]
        if status == "reported" or meta.get("closed_by") == "helmraiser":
            decision = "report"
            reason, at = meta.get("report_reason"), meta.get("reported_at")
        else:
            decision = "drop"
            reason, at = meta.get("drop_reason"), meta.get("dropped_at")
            drop_class = meta.get("drop_class")
    else:
        if parse_frontmatter(task["snapshot"])["frontmatter"].get("queued_by") == "helmraiser":
            return None
        decision = "queue"
        at = task["queued_at"]
    return {
        "decision": decision,
        "drop_class": drop_class if isinstance(drop_class, str) else None,
        "reason": reason if isinstance(reason, str) else None,
        "decided_at": _decision_timestamp(at, task["updated_at"]),
    }


def _owner_history(
    ledger: Ledger, project: str, *, exclude: Collection[str] = ()
) -> list[dict[str, Any]]:
    history: list[tuple[float, str, dict[str, Any]]] = []
    for draft in ledger.stats_drafts(project):
        if draft["task_id"] in exclude:
            continue
        task = ledger.get_task(draft["task_id"])
        if task is None or (owner := owner_decision(task)) is None:
            continue
        task_id = task["task_id"]
        item = {"id": task_id, "title": task["title"], "decision": owner["decision"]}
        for key in ("drop_class", "reason"):
            if owner[key] is not None:
                item[key] = owner[key]
        history.append((owner["decided_at"], task_id, item))

    prior = {row["task_id"]: row for row in ledger.triage_decisions(project=project)}
    newest = []
    for _, task_id, item in sorted(history, key=lambda row: (-row[0], row[1]))[:20]:
        if (previous := prior.get(task_id)) is not None:
            item["prior_triage"] = {key: previous[key] for key in ("decision", "reason")}
        newest.append(item)
    return newest


def _build_prompt(
    ledger: Ledger, project: str, checkout: Path, drafts: list[dict[str, Any]]
) -> tuple[str, dict[str, list[str] | None]]:
    repo = Path(project)
    repo_real = repo.resolve(strict=True)
    candidates: dict[str, tuple[str, list[str] | None]] = {}
    for task in drafts:
        task_id = task["task_id"]
        path = Path(task["source_path"])
        if (
            not path.is_relative_to(repo)
            or repo != repo_real
            or ".." in (relative := path.relative_to(repo)).parts
            or not inside_without_symlinks(repo_real, path, relative)
            or not path.is_file()
        ):
            raise ScoutError("draft source must be a regular, non-symlinked file in its project")
        text = path.read_text(encoding="utf-8")
        candidates[task_id] = (text, draft_staleness(ledger, task_id))
    notes = read_project_notes(checkout)
    history = _owner_history(ledger, project, exclude=candidates.keys())

    # The owner can rewrite a draft with a decision while we check another draft.
    # Recheck each candidate after all file reads and staleness checks.
    staleness: dict[str, list[str] | None] = {}
    inputs = []
    for task_id, (text, stale_files) in candidates.items():
        current = ledger.get_task(task_id)
        if current is None or current["status"] != "draft":
            continue
        staleness[task_id] = stale_files
        inputs.append({"id": task_id, "text": text, "stale_files": stale_files})
    if not inputs:
        raise ScoutError("scout has no pending drafts")
    payload = {
        "drafts": inputs,
        "project_notes": notes.text if notes else None,
        "recent_owner_decisions": history,
    }
    return (
        "Judge the pending scout drafts in this JSON input:\n" + json.dumps(payload, indent=2),
        staleness,
    )


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ScoutError("triage verdict contains a duplicate JSON key")
        result[key] = value
    return result


def _parse_decisions(text: str, staleness: dict[str, list[str] | None]) -> list[dict[str, Any]]:
    try:
        reply = json.loads(text, object_pairs_hook=_unique_json_object)
    except ValueError as exc:
        raise ScoutError("triage verdict is not valid JSON") from exc
    if not isinstance(reply, list):
        raise ScoutError("triage verdict must be a JSON list")
    rows = []
    seen: set[str] = set()
    decided_at = time.time()
    for item in reply:
        if not isinstance(item, dict) or item.keys() != {"id", "decision", "reason"}:
            raise ScoutError("triage verdict objects must have exactly id, decision, and reason")
        task_id, decision, reason = item["id"], item["decision"], item["reason"]
        if not isinstance(task_id, str) or task_id not in staleness or task_id in seen:
            raise ScoutError("triage verdict contains an unknown, invalid, or repeated draft ID")
        if decision not in _DECISIONS or not isinstance(reason, str) or not reason.strip():
            raise ScoutError("triage verdict requires a valid decision and nonblank reason")
        seen.add(task_id)
        rows.append(
            {
                "task_id": task_id,
                "decision": decision,
                "reason": reason.strip(),
                "stale_files": staleness[task_id],
                "decided_at": decided_at,
            }
        )
    if seen != staleness.keys():
        raise ScoutError("triage verdict is missing one or more draft IDs")
    return rows


def _primary_checkout(project: Path) -> Path:
    def git(cwd: Path, *args: str) -> bytes:
        result = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, check=True, timeout=30
        )
        return result.stdout

    try:
        first = git(project, "worktree", "list", "--porcelain", "-z").split(b"\0", 1)[0]
        if first.startswith(b"worktree "):
            primary = Path(os.fsdecode(first.removeprefix(b"worktree ")))
            if primary.is_absolute():
                primary = primary.resolve(strict=True)
                if git(primary, "rev-parse", "--show-toplevel") == os.fsencode(primary) + b"\n":
                    return primary
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise ScoutError("cannot use the project's primary checkout for triage") from exc
    raise ScoutError("cannot use the project's primary checkout for triage")


@dataclass(frozen=True)
class TriageResult:
    session_id: str | None
    outcome: Literal["succeeded", "failed", "skipped"]
    cost_usd: float = 0.0
    counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(_DECISIONS, 0))
    skip_reason: str | None = None


def triage_scout(
    ledger: Ledger,
    config: dict[str, Any],
    data_dir: Path,
    scout_id: str,
    *,
    adapter: PiAdapter | None = None,
) -> TriageResult:
    """Run and record one read-only review session for the scout's pending drafts."""
    if not ledger.triage_available:
        raise ScoutError(ledger.upgrade_pending or "ledger upgrade pending: triage unavailable")
    scout = ledger.get_scout(scout_id)
    if scout is None:
        raise ScoutError("unknown scout ID")
    project = str(scout["project"])
    if not _pending_drafts(ledger, project, scout_id):
        raise ScoutError("scout has no pending drafts")
    checkout = _primary_checkout(Path(project))
    model = profile_models(checkout, config).get("review")
    if model is None:
        raise ScoutError(models_not_configured_message(("review",)))

    provider = spend.provider(model.render())
    now = time.time()
    held = TriageResult(None, "skipped", skip_reason=f"review provider {provider} is held")
    if provider in ledger.provider_holds(now, prune_expired=False):
        return held
    usage_payload = spend.usage(ledger, config, now, live=spend.live_for(ledger, config, now))
    if block := spend.batch_stop_block(usage_payload, config, provider):
        window = block["reason"].rsplit(":", 1)[1]
        return TriageResult(
            None,
            "skipped",
            skip_reason=f"review provider {provider} is at or above stop_at ({window})",
        )

    # Drafts and provider holds can change during the blocking usage lookup.
    drafts = _pending_drafts(ledger, project, scout_id)
    if not drafts:
        raise ScoutError("scout has no pending drafts")
    if provider in ledger.provider_holds(time.time(), prune_expired=False):
        return held

    session_id = str(uuid.uuid4())
    usage = Usage()
    counts = dict.fromkeys(_DECISIONS, 0)

    async def on_event(event: PiEvent) -> None:
        nonlocal usage
        if is_assistant_message_end(event):
            part = usage_of(event.raw["message"].get("usage"))
            usage = Usage(
                tokens_in=usage.tokens_in + part.tokens_in,
                tokens_out=usage.tokens_out + part.tokens_out,
                cost_usd=usage.cost_usd + part.cost_usd,
            )

    try:
        ledger.create_triage_session(
            {"id": session_id, "scout_id": scout_id, "project": project, "model": model.render()}
        )
        with tempfile.TemporaryDirectory(prefix="helmraiser-triage-") as tmp:
            session_dir = Path(tmp) / "sessions"
            try:
                prompt, staleness = _build_prompt(ledger, project, checkout, drafts)
                directive = Path(tmp) / "directives.md"
                directive.write_text(TRIAGE_DIRECTIVE, encoding="utf-8")
                request = PiRequest(
                    prompt=prompt,
                    session_id=session_id_for(session_id, "triage"),
                    model=model,
                    cwd=checkout,
                    session_dir=session_dir,
                    system_prompt_path=directive,
                    tools=INTAKE_TOOLS,
                    context_files=False,
                    timeout_s=int(
                        (config.get("budget") or {}).get(
                            "max_minutes", DEFAULT_BUDGET["max_minutes"]
                        )
                    )
                    * 60,
                    stage="triage",
                    extra_args=("--no-skills",),
                )
                if adapter is None:
                    adapter = PiJsonAdapter(
                        pi_bin=str(config.get("pi_bin", "pi")), argv_wrapper=intake_wrapper(config)
                    )
                result = asyncio.run(adapter.run(request, on_event, session_id))
                usage = result.usage  # Authoritative total; streamed usage is only a fallback.
                if not result.ok and result.error_kind == "quota":
                    ledger.hold_provider(
                        provider, time.time() + PAUSE_SECONDS, result.error_message
                    )
            finally:
                if session_dir.is_dir():
                    archive = RunDir(scout_id, data_dir).path / "triage" / session_id
                    archive.mkdir(mode=0o700, parents=True)
                    shutil.copytree(session_dir, archive / "sessions")
        if not result.ok:
            raise ScoutError(result.error_message or result.error_kind or "pi triage failed")
        rows = _parse_decisions(result.final_text, staleness)
        for row in rows:
            counts[row["decision"]] += 1
        ledger.finish_triage_session(
            session_id,
            outcome="succeeded",
            cost_usd=usage.cost_usd,
            tokens_in=usage.tokens_in,
            tokens_out=usage.tokens_out,
            error=None,
            decisions=rows,
        )
    except (Exception, KeyboardInterrupt, asyncio.CancelledError) as exc:
        # Discard any interrupted or failed transaction before checking what committed.
        ledger.close()
        session = ledger.get_triage_session(session_id)
        if session is None:
            raise
        if session["outcome"] != "succeeded":
            if session["outcome"] == "running":
                interrupted = isinstance(exc, (KeyboardInterrupt, asyncio.CancelledError))
                ledger.finish_triage_session(
                    session_id,
                    outcome="failed",
                    cost_usd=usage.cost_usd,
                    tokens_in=usage.tokens_in,
                    tokens_out=usage.tokens_out,
                    error="interrupted" if interrupted else str(exc),
                )
            return TriageResult(session_id, "failed", usage.cost_usd)
    return TriageResult(session_id, "succeeded", usage.cost_usd, counts)
