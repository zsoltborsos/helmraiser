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
