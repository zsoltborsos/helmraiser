"""Manual compaction of historical tool results in the ledger and run mirrors."""

import json
import os
import stat
import tempfile
from pathlib import Path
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


def _slim_run_line(line: bytes) -> bytes:
    record = _load_object(line)
    if record is None or record.get("source") != "pi":
        return line
    event_type = record.get("event_type")
    payload = record.get("payload")
    if event_type not in _EVENT_TYPES or not isinstance(payload, dict):
        return line
    updated = slim_payload(event_type, payload)
    if updated == payload:
        return line
    record["payload"] = updated
    ending = b"\r\n" if line.endswith(b"\r\n") else b"\n" if line.endswith(b"\n") else b""
    return json.dumps(record, default=str).encode("utf-8") + ending


def _rewrite_run_file(path: Path) -> bool:
    temp_path = None
    changed = False
    try:
        with (
            path.open("rb") as original,
            tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp,
        ):
            temp_path = Path(temp.name)
            for line in original:
                updated = _slim_run_line(line)
                if updated != line:
                    changed = True
                temp.write(updated)
            mode = stat.S_IMODE(os.fstat(original.fileno()).st_mode)
        if changed:
            temp_path.chmod(mode)
            os.replace(temp_path, path)
            temp_path = None
        return changed
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
