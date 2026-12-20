"""Judge pending scout drafts without acting on the verdicts."""

from __future__ import annotations

import json
import math
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from helmraiser.ledger.db import Ledger
from helmraiser.loop.scout_state import ScoutError, draft_staleness
from helmraiser.project_notes import inside_without_symlinks, read_project_notes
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
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            return float(value)
    except (ValueError, OverflowError, OSError):
        pass
    return fallback


def _owner_history(ledger: Ledger, project: str) -> list[dict[str, Any]]:
    history: list[tuple[float, str, dict[str, Any]]] = []
    for draft in ledger.stats_drafts(project):
        task = ledger.get_task(draft["task_id"])
        if task is None or task["status"] == "draft":
            continue
        task_id = task["task_id"]
        item: dict[str, Any] = {"id": task_id, "title": task["title"]}
        if task["status"] in ("reported", "dropped"):
            meta = parse_frontmatter(task["snapshot"])["frontmatter"]
            if task["status"] == "reported":
                item["decision"] = "report"
                reason, at = meta.get("report_reason"), meta.get("reported_at")
            else:
                item["decision"] = "drop"
                reason, at = meta.get("drop_reason"), meta.get("dropped_at")
                if isinstance(drop_class := meta.get("drop_class"), str):
                    item["drop_class"] = drop_class
            if isinstance(reason, str):
                item["reason"] = reason
        else:
            item["decision"] = "queue"
            at = task["queued_at"]
        history.append((_decision_timestamp(at, task["updated_at"]), task_id, item))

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
    staleness: dict[str, list[str] | None] = {}
    inputs = []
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
        staleness[task_id] = draft_staleness(ledger, task_id)
        inputs.append({"id": task_id, "text": text, "stale_files": staleness[task_id]})
    notes = read_project_notes(checkout)
    payload = {
        "drafts": inputs,
        "project_notes": notes.text if notes else None,
        "recent_owner_decisions": _owner_history(ledger, project),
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
