"""Historical tool output compaction against real ledgers and run directories."""

import json
import shutil
import sqlite3
import stat
import weakref
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from helmraiser.ledger.compact import _compact_rows, _rewrite_run_file, compact
from helmraiser.ledger.db import Ledger
from tests.ledger.test_db import make_spec, run_row

_RUN_ID = "finished-run"
_TOOL_PAYLOAD = {"toolName": "bash", "result": {"content": [{"type": "text", "text": "abc"}]}}
_TOOL_SLIMMED = {"toolName": "bash", "result": {"omitted": True, "text_chars": 3, "images": 0}}


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[Ledger]:
    with Ledger(tmp_path / "helmraiser.db") as ledger:
        task_id = ledger.upsert_task(make_spec(tmp_path), "snapshot")
        ledger.create_run(run_row(_RUN_ID, task_id, str(tmp_path)))
        ledger.update_run(_RUN_ID, cost_usd=0.75, tokens_in=230, tokens_out=80)
        ledger.finish_run(_RUN_ID, "landed")
        yield ledger


def test_compact_rows(ledger: Ledger):
    text = "output é\n" * 4_000
    content = [
        {"type": "text", "text": text},
        {"type": "image", "mimeType": "image/png", "data": "YWJj" * 4_000},
    ]
    summary = {"omitted": True, "text_chars": 36_000, "images": 1}
    wrapped = {"content": content, "details": {"exitCode": 0}}
    tool = {"toolName": "bash", "toolCallId": "call-1"}
    message = {"role": "toolResult", "toolCallId": "call-1", "isError": False}
    assistant = {
        "message": {
            "role": "assistant",
            "usage": {"input": 230, "output": 80, "cost": {"total": 0.75}},
        }
    }
    slimmed = {
        ledger.append_event(
            _RUN_ID, "pi", "tool_execution_end", {**tool, "result": wrapped}, "implement", "s1"
        ): {**tool, "result": summary},
        ledger.append_event(
            _RUN_ID, "pi", "tool_execution_update", {**tool, "partialResult": wrapped}
        ): {**tool, "partialResult": summary},
        ledger.append_event(
            _RUN_ID, "pi", "message_end", {"message": {**message, "content": content}}
        ): {"message": {**message, "content": summary}},
    }
    ledger.append_event(_RUN_ID, "pi", "message_end", assistant)
    ledger.append_event(_RUN_ID, "helmraiser", "tool_execution_end", _TOOL_PAYLOAD)
    ledger.append_event(_RUN_ID, "pi", "tool_execution_start", _TOOL_PAYLOAD)
    with ledger._write() as conn:
        conn.executemany(
            "INSERT INTO run_events (run_id, ts, source, type, payload) VALUES (?, 1, 'pi', 'message_end', ?)",
            [(_RUN_ID, raw) for raw in ('{"bad":', "[1, 2]", b"\xffmore")],
        )

    conn = ledger._get_conn()
    before = [dict(row) for row in conn.execute("SELECT * FROM run_events ORDER BY id")]
    spend_before = ledger.spend_rows(0)
    assert spend_before[0]["run_cost_usd"] == 0.75

    assert _compact_rows(ledger) == (7, 3, 3)
    assert [dict(row) for row in conn.execute("SELECT * FROM run_events ORDER BY id")] == [
        {**row, "payload": json.dumps(slimmed[row["id"]])} if row["id"] in slimmed else row
        for row in before
    ]
    run = ledger.get_run(_RUN_ID)
    assert run is not None
    assert (run["cost_usd"], run["tokens_in"], run["tokens_out"]) == (0.75, 230, 80)
    assert ledger.spend_rows(0) == spend_before
    assert _compact_rows(ledger) == (7, 0, 3)


def test_compact_rows_preserves_malformed_sqlite_text(ledger: Ledger):
    with ledger._write() as conn:
        conn.execute(
            "INSERT INTO run_events (run_id, ts, source, type, payload) "
            "VALUES (?, 1, 'pi', 'tool_execution_end', CAST(X'FF' AS TEXT))",
            (_RUN_ID,),
        )
    valid = ledger.append_event(_RUN_ID, "pi", "tool_execution_end", _TOOL_PAYLOAD)
    assert _compact_rows(ledger) == (2, 1, 1)
    conn = ledger._get_conn()
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT typeof(payload), hex(payload) FROM run_events WHERE id < ?", (valid,)
        )
    ] == [("text", "FF")]
    assert (
        json.loads(
            conn.execute("SELECT payload FROM run_events WHERE id = ?", (valid,)).fetchone()[0]
        )
        == _TOOL_SLIMMED
    )
    assert _compact_rows(ledger) == (2, 0, 1)


def test_compact_rows_commits_chunks(ledger: Ledger):
    ids = [
        ledger.append_event(_RUN_ID, "pi", "tool_execution_end", _TOOL_PAYLOAD) for _ in range(501)
    ]
    conn = ledger._get_conn()
    conn.execute(
        f"CREATE TEMP TRIGGER fail_update BEFORE UPDATE OF payload ON run_events "
        f"WHEN OLD.id = {ids[-1]} BEGIN SELECT RAISE(ABORT, 'test update failure'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="test update failure"):
        _compact_rows(ledger)
    # Read through a separate connection to verify that the first chunk was committed.
    with Ledger(ledger.db_path, read_only=True) as reader:
        assert [event["payload"] for event in reader.events(_RUN_ID)] == [
            *([_TOOL_SLIMMED] * 500),
            _TOOL_PAYLOAD,
        ]
    conn.execute("DROP TRIGGER fail_update")
    assert _compact_rows(ledger) == (501, 1, 0)
    assert ledger.events(_RUN_ID)[-1]["payload"] == _TOOL_SLIMMED


def test_compact_rows_releases_previous_chunk_before_fetching_next(ledger: Ledger):
    ids = [
        ledger.append_event(_RUN_ID, "pi", "tool_execution_end", _TOOL_PAYLOAD) for _ in range(501)
    ]

    class TrackedRow(list):
        pass

    # Track a row in the first chunk without keeping it alive ourselves.
    first_row = None

    def track_row(cursor, values):
        nonlocal first_row
        row = TrackedRow(values)
        if row[0] == ids[0]:
            first_row = weakref.ref(row)
        elif row[0] == ids[-1]:
            assert first_row is not None and first_row() is None
        return row

    conn = ledger._get_conn()
    prev_factory = conn.row_factory
    conn.row_factory = track_row
    try:
        assert _compact_rows(ledger) == (501, 501, 0)
    finally:
        conn.row_factory = prev_factory


def _mirror_record(event_type, payload, source="pi"):
    return {
        "event_type": event_type,
        "source": source,
        "agent_id": None,
        "timestamp": "2026-12-12T01:00:00+00:00",
        "stage": "implement",
        "payload": payload,
    }


def _mirror_line(record, ending=b"\n"):
    return json.dumps(record, separators=(",", ":")).encode("utf-8") + ending


def test_rewrite_run_file(tmp_path: Path):
    path = tmp_path / "run" / "events.jsonl"
    path.parent.mkdir()
    end = _mirror_record("tool_execution_end", _TOOL_PAYLOAD)
    update = _mirror_record("tool_execution_update", {"partialResult": _TOOL_PAYLOAD["result"]})
    message = {
        "role": "toolResult",
        "content": [{"type": "image", "mimeType": "image/png", "data": "YWJj"}],
        "toolName": "capture",
    }
    result = _mirror_record("message_end", {"message": message})
    unchanged = (
        _mirror_line(_mirror_record("message_end", {"message": {"role": "assistant"}}))
        + _mirror_line(_mirror_record("tool_execution_end", _TOOL_PAYLOAD, "helmraiser"), b"\r\n")
        + _mirror_line(_mirror_record("tool_execution_start", _TOOL_PAYLOAD))
        + _mirror_line(_mirror_record("tool_execution_end", [_TOOL_PAYLOAD]))
        + b'{"bad":\n\xffnot utf-8\r\n[1, 2]\n'
    )
    prefix = b"\r\n" + b"\xff" * 70_000 + b"\n" + unchanged
    path.write_bytes(
        prefix
        + _mirror_line(end)
        + unchanged
        + _mirror_line(update, b"\r\n")
        + _mirror_line(result, b"")
    )
    path.chmod(0o640)

    assert _rewrite_run_file(path) is True
    expected = (
        prefix
        + json.dumps({**end, "payload": _TOOL_SLIMMED}).encode()
        + b"\n"
        + unchanged
        + json.dumps({**update, "payload": {"partialResult": _TOOL_SLIMMED["result"]}}).encode()
        + b"\r\n"
        + json.dumps(
            {
                **result,
                "payload": {
                    "message": {
                        **message,
                        "content": {"omitted": True, "text_chars": 0, "images": 1},
                    }
                },
            }
        ).encode()
    )
    assert path.read_bytes() == expected
    rewritten = path.stat()
    assert stat.S_IMODE(rewritten.st_mode) == 0o640
    assert list(path.parent.iterdir()) == [path]

    assert _rewrite_run_file(path) is False
    after_noop = path.stat()
    assert (after_noop.st_ino, after_noop.st_mtime_ns) == (rewritten.st_ino, rewritten.st_mtime_ns)
    assert path.read_bytes() == expected
    assert list(path.parent.iterdir()) == [path]


def test_rewrite_run_file_noop_does_not_need_temp_space(tmp_path: Path, monkeypatch):
    path = tmp_path / "events.jsonl"
    unchanged = _mirror_line(_mirror_record("tool_execution_end", _TOOL_SLIMMED))
    path.write_bytes(unchanged)

    def no_space(*args, **kwargs):
        raise OSError("no space to create a temporary file")

    monkeypatch.setattr("helmraiser.ledger.compact.tempfile.NamedTemporaryFile", no_space)
    assert _rewrite_run_file(path) is False
    assert path.read_bytes() == unchanged


def test_rewrite_run_file_keeps_original_on_replace_failure(tmp_path: Path, monkeypatch):
    path = tmp_path / "run" / "events.jsonl"
    path.parent.mkdir()
    original = _mirror_line(_mirror_record("tool_execution_end", _TOOL_PAYLOAD))
    path.write_bytes(original)

    def fail_replace(source, target):
        assert source.parent == target.parent == path.parent
        raise OSError("test replace failure")

    monkeypatch.setattr("helmraiser.ledger.compact.os.replace", fail_replace)
    with pytest.raises(OSError, match="test replace failure"):
        _rewrite_run_file(path)
    assert path.read_bytes() == original
    assert list(path.parent.iterdir()) == [path]


def _sqlite_temp_directory(conn: sqlite3.Connection) -> str:
    row = conn.execute("PRAGMA temp_store_directory").fetchone()
    return row[0] if row else ""


def _set_sqlite_temp_directory(conn: sqlite3.Connection, directory: str) -> None:
    (quoted,) = conn.execute("SELECT quote(?)", (directory,)).fetchone()
    conn.execute(f"PRAGMA temp_store_directory = {quoted}")


def test_compact_vacuums_and_is_idempotent(ledger: Ledger, tmp_path: Path):
    for _ in range(6):
        ledger.append_event(
            _RUN_ID,
            "pi",
            "tool_execution_end",
            {"result": {"content": [{"type": "text", "text": "x" * 200_000}]}},
        )
    conn = ledger._get_conn()
    assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    main_before = ledger.db_path.stat().st_size
    ledger.append_event(_RUN_ID, "pi", "tool_execution_end", _TOOL_PAYLOAD)
    wal = tmp_path / "helmraiser.db-wal"
    wal_before = wal.stat().st_size
    assert wal_before > 0

    previous_tmpdir = tmp_path / "previous's tempdir"
    previous_tmpdir.mkdir()
    original_tmpdir = _sqlite_temp_directory(conn)
    _set_sqlite_temp_directory(conn, str(previous_tmpdir))
    statements = []

    def trace(sql):
        if sql.startswith(("VACUUM", "PRAGMA wal_checkpoint")):
            statements.append((sql, _sqlite_temp_directory(conn)))

    conn.set_trace_callback(trace)
    try:
        result = compact(ledger, tmp_path)
        assert _sqlite_temp_directory(conn) == str(previous_tmpdir)
    finally:
        conn.set_trace_callback(None)
        _set_sqlite_temp_directory(conn, original_tmpdir)

    assert ledger.db_path.stat().st_size < main_before
    assert wal.stat().st_size == 0
    assert result == {
        "rows_examined": 7,
        "rows_slimmed": 7,
        "rows_unparseable": 0,
        "files_rewritten": 0,
        "bytes_before": main_before + wal_before,
        "bytes_after": ledger.db_path.stat().st_size + wal.stat().st_size,
        "vacuum": "done",
    }
    assert statements == [
        ("PRAGMA wal_checkpoint(TRUNCATE)", str(tmp_path)),
        ("VACUUM", str(tmp_path)),
        ("PRAGMA wal_checkpoint(TRUNCATE)", str(tmp_path)),
    ]
    again = compact(ledger, tmp_path)
    assert again["rows_examined"] == 7
    assert again["rows_slimmed"] == 0
    assert again["files_rewritten"] == 0


def test_compact_uses_symlink_target_for_wal_and_vacuum(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / "linked-data"
    data_dir.mkdir()
    db_dir = tmp_path / "ledger's dir"
    db_dir.mkdir()
    db_path = db_dir / "helmraiser.db"
    link = data_dir / "helmraiser.db"
    link.symlink_to(db_path)
    wal = db_dir / "helmraiser.db-wal"
    checked_dirs = []

    def disk_usage(path):
        checked_dirs.append(path)
        return SimpleNamespace(free=db_path.stat().st_size if path == db_dir else 0)

    monkeypatch.setattr(shutil, "disk_usage", disk_usage)
    with Ledger(db_path) as ledger:
        task_id = ledger.upsert_task(make_spec(tmp_path), "snapshot")
        ledger.create_run(run_row(_RUN_ID, task_id, str(tmp_path), status="landed"))
    with Ledger(link) as linked:
        linked.append_event(_RUN_ID, "pi", "tool_execution_end", _TOOL_PAYLOAD)
        assert wal.stat().st_size > 0
        before = db_path.stat().st_size + wal.stat().st_size
        tempdirs = []
        conn = linked._get_conn()

        def trace(sql):
            if sql == "VACUUM":
                tempdirs.append(_sqlite_temp_directory(conn))

        conn.set_trace_callback(trace)
        result = compact(linked, data_dir)
        assert result["bytes_before"] == before
        assert checked_dirs == [db_dir]
        assert result["vacuum"] == "done"
        assert tempdirs == [str(db_dir)]
        assert result["bytes_after"] == db_path.stat().st_size + wal.stat().st_size
        assert result["rows_slimmed"] == 1
    assert link.is_symlink()


def test_compact_run_files_flag_and_scope(ledger: Ledger, tmp_path: Path):
    runs = tmp_path / "runs"
    mirror = runs / _RUN_ID / "events.jsonl"
    session = mirror.parent / "sessions" / "events.jsonl"
    unchanged = runs / "another-run" / "events.jsonl"
    symlinked_run_target = tmp_path / "detached-run" / "events.jsonl"
    for path in (session, unchanged, symlinked_run_target):
        path.parent.mkdir(parents=True)
    (runs / "symlinked-run").symlink_to(symlinked_run_target.parent, target_is_directory=True)
    symlinked_mirror = runs / "run-with-link" / "events.jsonl"
    symlinked_mirror.parent.mkdir()
    symlinked_mirror.symlink_to(session)
    original = _mirror_line(_mirror_record("tool_execution_end", _TOOL_PAYLOAD))
    for path in (mirror, session, symlinked_run_target):
        path.write_bytes(original)
    unchanged.write_bytes(b"not JSON\n")
    unchanged_inode = unchanged.stat().st_ino
    mirror_inode = mirror.stat().st_ino
    ledger.append_event(_RUN_ID, "pi", "tool_execution_end", _TOOL_PAYLOAD)

    off = compact(ledger, tmp_path, vacuum=False, run_files=False)
    assert off["vacuum"] == "off"
    assert off["rows_slimmed"] == 1
    assert off["files_rewritten"] == 0
    assert mirror.read_bytes() == original
    assert mirror.stat().st_ino == mirror_inode

    result = compact(ledger, tmp_path, vacuum=False)
    assert result["files_rewritten"] == 1
    assert result["rows_slimmed"] == 0
    assert mirror.stat().st_ino != mirror_inode
    assert json.loads(mirror.read_bytes())["payload"] == _TOOL_SLIMMED
    assert unchanged.read_bytes() == b"not JSON\n"
    assert unchanged.stat().st_ino == unchanged_inode
    assert session.read_bytes() == original
    assert symlinked_run_target.read_bytes() == original
    assert symlinked_mirror.is_symlink()

    again = compact(ledger, tmp_path, vacuum=False)
    assert again["rows_slimmed"] == 0
    assert again["files_rewritten"] == 0


def test_compact_skips_vacuum_when_space_is_low(ledger: Ledger, tmp_path: Path, monkeypatch):
    ledger.append_event(_RUN_ID, "pi", "tool_execution_end", _TOOL_PAYLOAD)
    conn = ledger._get_conn()
    previous_tmpdir = _sqlite_temp_directory(conn)

    def low_space(path):
        assert path == ledger.db_path.parent
        return SimpleNamespace(free=0)

    monkeypatch.setattr(shutil, "disk_usage", low_space)
    statements = []
    conn.set_trace_callback(statements.append)
    result = compact(ledger, tmp_path)
    conn.set_trace_callback(None)
    assert result["vacuum"] == f"skipped: 0 bytes free, {ledger.db_path.stat().st_size} needed"
    assert result["rows_slimmed"] == 1
    assert ledger.events(_RUN_ID)[0]["payload"] == _TOOL_SLIMMED
    assert not any(
        sql.startswith(("VACUUM", "PRAGMA wal_checkpoint", "PRAGMA temp_store_directory"))
        for sql in statements
    )
    assert _sqlite_temp_directory(conn) == previous_tmpdir


def test_compact_reports_busy_checkpoint(ledger: Ledger, tmp_path: Path):
    ledger.append_event(_RUN_ID, "pi", "tool_execution_end", _TOOL_PAYLOAD)
    conn = ledger._get_conn()
    previous_tmpdir = _sqlite_temp_directory(conn)
    conn.execute("PRAGMA busy_timeout=0")
    with Ledger(ledger.db_path, read_only=True) as reader, reader.read_snapshot():
        assert reader.events(_RUN_ID)[0]["payload"] == _TOOL_PAYLOAD
        with pytest.raises(sqlite3.OperationalError, match="checkpoint is busy"):
            compact(ledger, tmp_path)
    assert _sqlite_temp_directory(conn) == previous_tmpdir
    assert ledger.events(_RUN_ID)[0]["payload"] == _TOOL_SLIMMED
    assert compact(ledger, tmp_path)["vacuum"] == "done"
    assert _sqlite_temp_directory(conn) == previous_tmpdir
