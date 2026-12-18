"""Severe findings at delivery and in historical merge approvals."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, TypedDict

if TYPE_CHECKING:
    from helmraiser.ledger.db import Ledger


class _SevereApproval(TypedDict):
    approval_id: int
    severe: int
    note: str | None
    decided_at: float


def severe_count(findings: object) -> int:
    if not isinstance(findings, (list, tuple)):
        return 0
    return sum(
        1
        for finding in findings
        if isinstance(finding, dict) and finding.get("severity") == "severe"
    )


def last_review_severe(ledger: Ledger, run_id: str) -> int:
    reviews = ledger.events(run_id, types=("review_verdict",))
    return severe_count(reviews[-1]["payload"].get("findings")) if reviews else 0


def approvals_over_severe(
    approvals: Sequence[dict[str, Any]], reviews: Sequence[dict[str, Any]]
) -> list[_SevereApproval]:
    """For each approved merge, count findings in the last review at decision time."""
    ordered_reviews = sorted(reviews, key=lambda review: (review["ts"], review["id"]))
    review_times = [review["ts"] for review in ordered_reviews]
    entries: list[_SevereApproval] = []
    for approval in approvals:
        if approval["kind"] != "merge" or approval["decision"] != "approved":
            continue
        decided_at = approval["decided_at"]
        index = bisect_right(review_times, decided_at)
        if not index:
            continue
        severe = severe_count(ordered_reviews[index - 1]["payload"].get("findings"))
        if severe:
            note = approval["note"]
            entries.append(
                {
                    "approval_id": approval["id"],
                    "severe": severe,
                    "note": note if note and note.strip() else None,
                    "decided_at": decided_at,
                }
            )
    return sorted(entries, key=lambda entry: (entry["decided_at"], entry["approval_id"]))
