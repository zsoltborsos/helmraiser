"""Manual compaction of historical tool results in the ledger and run mirrors."""

import json
import os
import shutil
import sqlite3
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
            # Fetch raw bytes so malformed SQLite TEXT cannot fail the whole chunk.
            rows = conn.execute(
                "SELECT id, type, CAST(payload AS BLOB) FROM run_events "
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
        del rows  # Release this chunk before materializing the next one.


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
    try:
        with path.open("rb") as original:
            prefix_bytes = 0
            for line in original:
                updated = _slim_run_line(line)
                if updated != line:
                    break
                prefix_bytes += len(line)
            else:
                return False

            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
                temp_path = Path(temp.name)
                # Copy the unchanged prefix verbatim without holding it in memory.
                original.seek(0)
                while prefix_bytes:
                    block = original.read(min(prefix_bytes, 64 * 1024))
                    if not block:
                        raise OSError(f"{path} ended while copying the unchanged prefix")
                    temp.write(block)
                    prefix_bytes -= len(block)
                original.seek(len(line), os.SEEK_CUR)
                temp.write(updated)
                for line in original:
                    temp.write(_slim_run_line(line))
            mode = stat.S_IMODE(os.fstat(original.fileno()).st_mode)
        temp_path.chmod(mode)
        os.replace(temp_path, path)
        temp_path = None
        return True
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _compact_run_files(data_dir: Path) -> int:
    try:
        runs = os.scandir(data_dir / "runs")
    except FileNotFoundError:
        return 0
    rewritten = 0
    with runs:
        for run in runs:
            if not run.is_dir(follow_symlinks=False):
                continue
            path = Path(run.path) / "events.jsonl"
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                continue
            if stat.S_ISREG(mode) and _rewrite_run_file(path):
                rewritten += 1
    return rewritten


def _ledger_bytes(db_path: Path) -> int:
    size = db_path.stat().st_size
    try:
        size += db_path.with_name(f"{db_path.name}-wal").stat().st_size
    except FileNotFoundError:
        pass
    return size


def _truncate_wal(conn: sqlite3.Connection) -> None:
    busy, _, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if busy:
        raise sqlite3.OperationalError("ledger WAL checkpoint is busy")


def _set_temp_directory(conn: sqlite3.Connection, directory: str) -> None:
    # PRAGMA assignments do not accept bound parameters.
    escaped = directory.replace("'", "''")
    conn.execute(f"PRAGMA temp_store_directory = '{escaped}'")


def _vacuum(ledger: Ledger, db_path: Path) -> str:
    db_dir = db_path.parent
    free = shutil.disk_usage(db_dir).free
    size = db_path.stat().st_size
    if free < size:
        return f"skipped: {free} bytes free, {size} needed"

    conn = ledger._get_conn()
    previous = conn.execute("PRAGMA temp_store_directory").fetchone()
    # This PRAGMA changes SQLite's process-wide setting; restore it before returning.
    _set_temp_directory(conn, str(db_dir))
    try:
        current = conn.execute("PRAGMA temp_store_directory").fetchone()
        if current is None or current[0] != str(db_dir):
            raise sqlite3.OperationalError(
                f"could not set SQLite's temporary directory to {db_dir}"
            )
        _truncate_wal(conn)
        conn.execute("VACUUM")
        _truncate_wal(conn)
    finally:
        _set_temp_directory(conn, previous[0] if previous else "")
    return "done"


def compact(
    ledger: Ledger, data_dir: Path, *, vacuum: bool = True, run_files: bool = True
) -> dict[str, Any]:
    """Slim stored tool results with no active writers, optionally reclaiming DB space."""
    db_path = ledger.db_path.resolve(strict=True)
    bytes_before = _ledger_bytes(db_path)
    rows_examined, rows_slimmed, rows_unparseable = _compact_rows(ledger)
    files_rewritten = _compact_run_files(data_dir) if run_files else 0
    vacuum_result = _vacuum(ledger, db_path) if vacuum else "off"
    return {
        "rows_examined": rows_examined,
        "rows_slimmed": rows_slimmed,
        "rows_unparseable": rows_unparseable,
        "files_rewritten": files_rewritten,
        "bytes_before": bytes_before,
        "bytes_after": _ledger_bytes(db_path),
        "vacuum": vacuum_result,
    }
