"""Historical tool output compaction against real ledgers and run directories."""

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from helmraiser.ledger.compact import _compact_rows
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
