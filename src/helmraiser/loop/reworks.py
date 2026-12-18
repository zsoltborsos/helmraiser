"""Classification of recorded rework requests."""

from collections.abc import Mapping
from typing import Any

from helmraiser.loop.prompts import REBASE_NOTE


def is_rebase_only(payload: Mapping[str, Any]) -> bool:
    """Recognize mechanical rebases, including requests predating the flag."""
    return bool(
        payload.get("rebase") and (payload.get("mechanical") or payload.get("note") == REBASE_NOTE)
    )
