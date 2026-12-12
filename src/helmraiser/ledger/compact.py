"""Manual compaction of historical tool results in the ledger and run mirrors."""

import json
from typing import Any

from helmraiser.ledger.db import Ledger
from helmraiser.pi.events import slim_payload

_EVENT_TYPES = ("tool_execution_end", "message_end", "tool_execution_update")
_CHUNK_SIZE = 500


def _load_object(raw: str | bytes) -> dict[str, Any] | None:
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def _compact_rows(ledger: Ledger) -> tuple[int, int, int]:
    examined = slimmed = unparseable = last_id = 0
    while True:
        with ledger._write() as conn:
            rows = conn.execute(
                "SELECT id, type, payload FROM run_events "
                "WHERE source = 'pi' AND type IN (?, ?, ?) AND id > ? ORDER BY id LIMIT ?",
                (*_EVENT_TYPES, last_id, _CHUNK_SIZE),
            ).fetchall()
            examined += len(rows)
            for last_id, event_type, raw in rows:
                payload = _load_object(raw)
                if payload is None:
                    unparseable += 1
                    continue
                updated = slim_payload(event_type, payload)
                if updated != payload:
                    conn.execute(
                        "UPDATE run_events SET payload = ? WHERE id = ?",
                        (json.dumps(updated, default=str), last_id),
                    )
                    slimmed += 1
        if len(rows) < _CHUNK_SIZE:
            return examined, slimmed, unparseable
