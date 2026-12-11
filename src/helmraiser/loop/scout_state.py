"""Read-only scout state for draft listings and scout status."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from helmraiser.ledger.db import Ledger
from helmraiser.task.loader import TaskLoadError, origin_from_text
from helmraiser.utils.markdown import parse_frontmatter

DROP_CLASSES = ("wrong", "unwanted", "duplicate", "unusable")


def draft_rows(
    ledger: Ledger, *, project: str | None = None, now: float | None = None
) -> list[dict[str, Any]]:
    current = time.time() if now is None else now
    rows = []
    for row in ledger.list_tasks(status="draft", project=project):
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
            }
        )
    return sorted(rows, key=lambda item: (item["project"], item["id"]))
