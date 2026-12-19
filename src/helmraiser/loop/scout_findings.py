"""Bounded last-review context for the findings scout lens."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from helmraiser.ledger.db import Ledger

WINDOW_DAYS = 14
MAX_FINDINGS = 40
TEXT_LIMIT = 600


def _in_base(ledger: Ledger, run_id: str, delivery: str) -> bool:
    if delivery == "merge":
        return True
    if delivery != "pr":
        return False
    events = ledger.events(run_id, types=("land",))
    return bool(events) and events[-1]["payload"].get("result") == "merged"


def _last_review_findings(ledger: Ledger, run_id: str) -> list[dict[str, Any]]:
    reviews = ledger.events(run_id, types=("review_verdict",))
    findings = reviews[-1]["payload"].get("findings") if reviews else None
    if not isinstance(findings, list):
        return []

    normalized: list[dict[str, Any]] = []
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        file, line, note = finding.get("file"), finding.get("line"), finding.get("note")
        normalized.append(
            {
                "severity": "severe" if finding.get("severity") == "severe" else "minor",
                "file": file if isinstance(file, str) else None,
                "line": line if isinstance(line, int) and not isinstance(line, bool) else None,
                "note": note[:TEXT_LIMIT] if isinstance(note, str) else "",
            }
        )
    return sorted(normalized, key=lambda finding: finding["severity"] != "severe")


def _latest_merge_note(ledger: Ledger, run_id: str) -> str | None:
    approved = (
        row
        for row in ledger.approvals(run_id)
        if row["kind"] == "merge"
        and row["decision"] == "approved"
        and isinstance(row["note"], str)
        and row["note"].strip()
    )
    latest = max(approved, key=lambda row: (row["decided_at"], row["id"]), default=None)
    if latest is None:
        return None
    note: str = latest["note"]
    return note[:TEXT_LIMIT]


def collect_review_findings(ledger: Ledger, project: str, now: float) -> dict[str, Any]:
    """Count recent landed findings and return up to the cap, newest run first."""
    cutoff = now - WINDOW_DAYS * 86400
    # list_runs(since=...) uses started_at, so it would miss runs that waited for approval.
    recent = sorted(
        (
            run
            for run in ledger.list_runs(project=project, status="landed")
            if run["ended_at"] is not None and run["ended_at"] >= cutoff
        ),
        key=lambda run: (-run["ended_at"], run["run_id"]),
    )
    runs: list[dict[str, Any]] = []
    total = fed = 0
    for run in recent:
        run_id = run["run_id"]
        if not _in_base(ledger, run_id, run["delivery"]):
            continue
        findings = _last_review_findings(ledger, run_id)
        total += len(findings)
        findings = findings[: MAX_FINDINGS - fed]
        if not findings:
            continue
        task = ledger.get_task(run["task_id"])
        runs.append(
            {
                "run_id": run_id,
                "task": task["id"] if task is not None else run["task_id"],
                "title": task["title"] if task is not None else "",
                "ended_at": datetime.fromtimestamp(run["ended_at"], UTC).isoformat(),
                "approval_note": _latest_merge_note(ledger, run_id),
                "findings": findings,
            }
        )
        fed += len(findings)

    return {
        "window_days": WINDOW_DAYS,
        "max_findings": MAX_FINDINGS,
        "total_findings": total,
        "omitted": total - fed,
        "runs": runs,
    }
