"""Classification of recorded rework requests."""

from collections.abc import Iterable, Mapping
from typing import Any

from helmraiser.loop.prompts import REBASE_NOTE

REWORK_TRIPWIRE = 2


def is_rebase_only(payload: Mapping[str, Any]) -> bool:
    """Recognize mechanical rebases, including requests predating the flag."""
    return bool(
        payload.get("rebase") and (payload.get("mechanical") or payload.get("note") == REBASE_NOTE)
    )


def coordinator_reworks(payloads: Iterable[Mapping[str, Any]]) -> int:
    """Count feedback reworks, excluding requests that only move the base."""
    return sum(not is_rebase_only(payload) for payload in payloads)


def rethink_hint(run_id: str, count: int) -> str | None:
    """Advise rethinking the task once feedback reworks reach the tripwire."""
    if count < REWORK_TRIPWIRE:
        return None
    return (
        f"reworked {count} times with feedback: rethink the task instead of reworking again. "
        f'Reject this run (helmraiser reject {run_id} --note "<why>"), '
        "rewrite or split the task file before queueing it again; "
        f"helmraiser approve {run_id} still merges it as it is."
    )
