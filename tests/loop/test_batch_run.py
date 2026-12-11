import asyncio
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import MagicMock
from uuid import UUID

import pytest

from helmraiser.ledger.db import Ledger, default_db_path
from helmraiser.loop.batch import new_job_id, snapshot_items
from helmraiser.loop.batch_run import BATCH_OUTCOME_KEYS, PARSE_RETRY_NOTE, run_job, unwrap_fence
from helmraiser.pi.protocol import PiEvent, Usage
from tests.mocks.scripted_pi_adapter import PiScript, ScriptedPiAdapter

MODEL = "example/judge:low"
NOW = 1_700_000_000.0


@pytest.fixture
def ledger(tmp_path):
    with Ledger(default_db_path(tmp_path)) as db:
        yield db


def seed_job(ledger, data_dir, items, *, system=None, expect=None, concurrency=1, options=None):
    job_id = new_job_id()
    snapshot = snapshot_items(data_dir, job_id, items, system)
    ledger.create_batch_job(
        {
            "job_id": job_id,
            "priority": 1,
            "model": MODEL,
            "provider": "example",
            "items_total": len(items),
            "concurrency": concurrency,
            "expect": expect,
            "estimate": {},
            "options": options or {},
        }
    )
    assert ledger.claim_batch_job(job_id, os.getpid())
    return job_id, snapshot.with_name("results.jsonl")


def read_rows(path):
    return [json.loads(line) for line in path.read_bytes().split(b"\n") if line.strip()]


def message_end(role="assistant", **fields):
    return PiEvent("message_end", {"message": {"role": role, **fields}})


async def test_records_rows_calls_and_request_settings(ledger, tmp_path):
    job_id, results = seed_job(
        ledger,
        tmp_path,
        [
            {"id": "a", "prompt": "first", "system": "override\r\n", "metadata": None},
            {"id": "b", "prompt": "second", "system": "", "metadata": {"case": 2}},
            {"id": "c", "prompt": "third"},
        ],
        system="snapshot\r\n",
    )

    def inspect_system(expected):
        def check(cwd: Path):
            assert list(cwd.iterdir()) == []
            assert (cwd.parent / "run" / "sessions").is_dir()
            assert (cwd.parent / "run" / "system.md").read_bytes() == expected

        return check

    adapter = ScriptedPiAdapter(
        {
            "batch": [
                PiScript(
                    ok=False,
                    error_kind="provider",
                    error_message="request failed",
                    usage=Usage(2, 3, 0.25),
                    final_text="partial answer",
                    action=inspect_system(b"override\r\n"),
                ),
                PiScript(
                    usage=Usage(4, 5, 0.5),
                    events=[
                        message_end(responseModel="old", thinkingLevel="high"),
                        message_end(responseModel="served-v2", thinkingLevel="medium"),
                        message_end("user", responseModel="ignored", thinkingLevel="high"),
                    ],
                    final_text="  reply\r\n",
                    action=inspect_system(b""),
                ),
                PiScript(action=inspect_system(b"snapshot\r\n")),
            ]
        }
    )
    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=adapter, clock=lambda: NOW)
    assert outcome.keys() == BATCH_OUTCOME_KEYS
    assert outcome == {
        "job_id": job_id,
        "outcome": "done",
        "items_done": 3,
        "items_failed": 1,
        "cost_usd": 0.75,
        "results_path": str(results),
    }
    rows = read_rows(results)
    assert [row["id"] for row in rows] == ["a", "b", "c"]
    assert rows[0]["error"] == "provider: request failed"
    assert ledger.is_paused() is None
    assert rows[0]["response_model"] is None
    assert rows[0]["thinking"] == "low"
    assert rows[0]["metadata"] is None
    assert "metadata" not in rows[2]
    assert rows[1] == {
        "id": "b",
        "model": MODEL,
        "response_model": "served-v2",
        "thinking": "medium",
        "raw_text": "  reply\r\n",
        "usage": {"tokens_in": 4, "tokens_out": 5},
        "cost": 0.5,
        "latency_ms": rows[1]["latency_ms"],
        "started_at": "2023-11-14T22:13:20+00:00",
        "error": None,
        "retries": 0,
        "parse_retries": 0,
        "metadata": {"case": 2},
    }
    assert isinstance(rows[1]["latency_ms"], int) and rows[1]["latency_ms"] >= 0
    assert [req.prompt for req in adapter.calls] == ["first", "second", "third"]
    assert len({req.cwd for req in adapter.calls}) == 3
    assert len(set(adapter.run_ids)) == 3
    assert all(UUID(value).version == 4 for value in adapter.run_ids)
    for ordinal, req in enumerate(adapter.calls, 1):
        assert req.session_id == f"{job_id}-{ordinal}"
        assert req.model.render() == MODEL
        assert req.stage == "batch"
        assert req.tools == ()
        assert req.no_session and not req.context_files
        assert req.extra_args == ("--no-skills",)
        assert req.timeout_s == 900
        assert req.system_prompt_path is None
        assert req.system_prompt_replace == req.cwd.parent / "run" / "system.md"
        assert not req.cwd.parent.exists()

    with closing(sqlite3.connect(default_db_path(tmp_path))) as conn:
        calls = conn.execute(
            "SELECT item_id, model, tokens_in, tokens_out, cost_usd, ok, ts "
            "FROM batch_calls WHERE job_id = ? ORDER BY id",
            (job_id,),
        )
        assert [tuple(row) for row in calls] == [
            ("a", MODEL, 2, 3, 0.25, 0, NOW),
            ("b", MODEL, 4, 5, 0.5, 1, NOW),
            ("c", MODEL, 0, 0, 0, 1, NOW),
        ]


async def test_no_system_override_when_none_was_submitted(ledger, tmp_path):
    job_id, _ = seed_job(ledger, tmp_path, [{"id": "a", "prompt": "check"}])
    adapter = ScriptedPiAdapter()
    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=adapter)
    assert outcome["outcome"] == "done"
    assert adapter.calls[0].system_prompt_replace is None


@pytest.mark.parametrize("contents", [None, b"not JSON\n", b"\xff"])
async def test_unreadable_snapshot_fails_job(ledger, tmp_path, contents):
    job_id, results = seed_job(ledger, tmp_path, [{"id": "a", "prompt": "check"}])
    items = results.with_name("items.jsonl")
    if contents is None:
        items.unlink()
    else:
        items.write_bytes(contents)
    adapter = ScriptedPiAdapter()
    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=adapter)
    assert outcome["outcome"] == "failed"
    assert outcome["items_done"] == outcome["items_failed"] == 0
    assert str(items) in ledger.get_batch_job(job_id)["error"]
    assert adapter.calls == []
    assert not results.exists()


@pytest.mark.parametrize("field", ["id", "prompt", "system"])
async def test_resume_rejects_non_utf8_item_text_before_dispatch(ledger, tmp_path, field):
    items = [{"id": item, "prompt": item} for item in "abc"]
    job_id, results = seed_job(ledger, tmp_path, items)
    prior = b'{"id":"a","raw_text":"first answer"}\n'
    results.write_bytes(prior)
    items[-1][field] = "\ud800"
    results.with_name("items.jsonl").write_text(
        "".join(json.dumps(item) + "\n" for item in items), encoding="utf-8"
    )
    adapter = ScriptedPiAdapter()

    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=adapter)

    assert outcome["outcome"] == "failed"
    assert (
        f"items.jsonl: line 3: {field} must be valid UTF-8" in ledger.get_batch_job(job_id)["error"]
    )
    assert adapter.calls == [] and ledger.batch_progress(job_id)["calls"] == 0
    assert results.read_bytes() == prior


async def test_truncated_snapshot_fails_before_calls_or_export(ledger, tmp_path):
    destination = tmp_path / "out.jsonl"
    job_id, results = seed_job(
        ledger,
        tmp_path,
        [{"id": item, "prompt": item} for item in "ab"],
        options={"out": str(destination)},
    )
    items = results.with_name("items.jsonl")
    first_row = items.read_bytes().splitlines(keepends=True)[0]
    items.write_bytes(first_row)
    adapter = ScriptedPiAdapter()

    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=adapter)

    assert outcome["outcome"] == "failed"
    assert "items.jsonl: expected 2 items, found 1" in ledger.get_batch_job(job_id)["error"]
    assert adapter.calls == []
    assert not results.exists() and not destination.exists()


@pytest.mark.parametrize("fragment", [b'{"id":"a"', b'{"id":"a","raw_text":"\xc3'])
async def test_resume_repairs_tail_and_recounts(ledger, tmp_path, fragment):
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": item, "prompt": item} for item in ("a", "b", "c")]
    )
    prior = b'{"id":"b","error":"provider: unavailable"}\n'
    results.write_bytes(prior + fragment)
    ledger.set_batch_items(job_id, 10, 8)
    ledger.record_batch_call(job_id, "a", MODEL, tokens_in=2, tokens_out=3, cost_usd=0.25, ok=True)

    def inspect_recovery(_cwd):
        job = ledger.get_batch_job(job_id)
        assert (job["items_done"], job["items_failed"]) == (1, 1)
        assert results.read_bytes() == prior

    adapter = ScriptedPiAdapter(
        {"batch": [PiScript(action=inspect_recovery, usage=Usage(5, 3, 0.5)), PiScript()]}
    )
    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=adapter)
    assert [req.prompt for req in adapter.calls] == ["a", "c"]
    assert [req.session_id for req in adapter.calls] == [f"{job_id}-1", f"{job_id}-3"]
    assert results.read_bytes().startswith(prior)
    assert [row["id"] for row in read_rows(results)] == ["b", "a", "c"]
    assert outcome["outcome"] == "done"
    assert (outcome["items_done"], outcome["items_failed"]) == (3, 1)
    assert outcome["cost_usd"] == 0.75
    assert ledger.batch_progress(job_id)["calls"] == 3


async def test_resume_keeps_complete_unterminated_row(ledger, tmp_path):
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": item, "prompt": item} for item in ("a", "b")]
    )
    prior = b'{"id":"a","parse_error":{"message":"invalid"}}'
    results.write_bytes(prior)
    adapter = ScriptedPiAdapter()
    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=adapter)
    assert [req.prompt for req in adapter.calls] == ["b"]
    assert results.read_bytes().startswith(prior + b"\n")
    assert [row["id"] for row in read_rows(results)] == ["a", "b"]
    assert (outcome["items_done"], outcome["items_failed"]) == (2, 1)


@pytest.mark.parametrize(
    "corruption",
    [
        b'{"id":"b"\n',
        b'{"id":"a"}',
        b'{"id":"foreign"}\n',
        b'{"id":"b","cost":NaN}\n',
        b'{"id":"b","metadata":[-Infinity]}',
        b'{"id":"b","cost":1e400}',
    ],
)
async def test_resume_rejects_corrupt_complete_line(ledger, tmp_path, corruption):
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": item, "prompt": item} for item in ("a", "b")]
    )
    content = b'{"id":"a"}\n' + corruption
    results.write_bytes(content)
    adapter = ScriptedPiAdapter()
    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=adapter)
    assert outcome["outcome"] == "failed"
    assert f"{results}: line 2:" in ledger.get_batch_job(job_id)["error"]
    assert adapter.calls == []
    assert results.read_bytes() == content


@pytest.mark.parametrize(
    ("text", "candidate", "fenced"),
    [
        ('```\n{"a": 4}\n```', '{"a": 4}', True),
        ("```json\r\n[1, 2]\r\n```   \r\n", "[1, 2]", True),
        ('```json\n"```"\n```', '"```"', True),
        ("  plain answer\n", None, False),
        ("prose\n```json\n1\n```", None, False),
        ("```json\n1\n```\nprose", None, False),
        ("```yaml\n1\n```", None, False),
        ("```json \n1\n```", None, False),
        ("```json\n1\n```\n```\n2\n```", None, False),
        ("```json\n1\n", None, False),
    ],
)
def test_unwrap_fence(text, candidate, fenced):
    assert unwrap_fence(text) == (text if candidate is None else candidate, fenced)


@pytest.mark.parametrize(
    ("replies", "parsed", "fenced", "retry_fails"),
    [
        (['{"verdict":true}'], {"verdict": True}, False, False),
        (["```json\nnull\n```"], None, True, False),
        (["not JSON", "42"], 42, False, False),
        (["1e999", "```\n[NaN]\n```"], None, False, False),
        (["not JSON", "true"], None, False, True),
    ],
)
async def test_expect_json(ledger, tmp_path, replies, parsed, fenced, retry_fails):
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": "a", "prompt": "judge this"}], expect="json"
    )
    scripts = [
        PiScript(
            final_text=reply,
            events=[message_end(responseModel=f"response-{i}", thinkingLevel="high")],
            ok=not (retry_fails and i == 2),
            error_kind="timeout" if retry_fails and i == 2 else None,
            usage=Usage(i, 2 * i, 0.25 * i),
        )
        for i, reply in enumerate(replies, 1)
    ]
    adapter = ScriptedPiAdapter(
        {"batch": PiScript(final_text="unexpected fallback")}, prompts={"judge this": scripts}
    )
    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=adapter)
    assert outcome["outcome"] == "done" and outcome["items_done"] == 1
    (row,) = read_rows(results)
    retried = len(replies) == 2
    assert row["retries"] == 0
    assert row["parse_retries"] == int(retried)
    assert row["fenced"] is fenced
    assert row["raw_text"] == replies[-1]
    assert row["response_model"] == f"response-{len(replies)}"
    assert row["thinking"] == "high"
    assert row["usage"] == {"tokens_in": 3 if retried else 1, "tokens_out": 6 if retried else 2}
    assert row["cost"] == outcome["cost_usd"] == (0.75 if retried else 0.25)
    expected_prompts = ["judge this"]
    if retried:
        expected_prompts.append(f"judge this\n\n{PARSE_RETRY_NOTE}")
        assert adapter.calls[0].cwd != adapter.calls[1].cwd
        assert adapter.run_ids[0] != adapter.run_ids[1]
    assert [req.prompt for req in adapter.calls] == expected_prompts
    with closing(sqlite3.connect(default_db_path(tmp_path))) as conn:
        calls = conn.execute(
            "SELECT item_id, ok, tokens_in, tokens_out, cost_usd "
            "FROM batch_calls WHERE job_id = ? ORDER BY id",
            (job_id,),
        )
        assert list(calls) == [("a", 1, 1, 2, 0.25)] + (
            [("a", int(not retry_fails), 2, 4, 0.5)] if retried else []
        )
    if retry_fails:
        assert row["error"] == "timeout: pi call failed"
        assert "parsed_json" not in row and "parse_error" not in row
        assert outcome["items_failed"] == 1
    elif retried and parsed is None:
        assert row["error"] is None
        assert "parsed_json" not in row
        assert row["parse_error"]["raw_texts"] == replies
        assert row["parse_error"]["message"]
        assert outcome["items_failed"] == 1
    else:
        assert row["error"] is None
        assert row["parsed_json"] == parsed
        assert "parse_error" not in row
        assert outcome["items_failed"] == 0


class HoldingAdapter(ScriptedPiAdapter):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.started = []
        self.active = self.peak = 0
        self.two_active = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, req, on_event, run_id):
        self.started.append(req.prompt)
        self.active += 1
        self.peak = max(self.peak, self.active)
        if self.active == 2:
            self.two_active.set()
        try:
            await asyncio.wait_for(self.release.wait(), 5)
            return await super().run(req, on_event, run_id)
        finally:
            self.active -= 1


async def test_concurrency_reaches_but_never_exceeds_limit(ledger, tmp_path):
    ids = ["a", "b", "c", "d", "e"]
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": item, "prompt": item} for item in ids], concurrency=2
    )
    adapter = HoldingAdapter()
    task = asyncio.create_task(run_job(ledger, {}, tmp_path, job_id, adapter=adapter))
    try:
        await asyncio.wait_for(adapter.two_active.wait(), 5)
        assert adapter.started == ids[:2]
    finally:
        adapter.release.set()
        outcome = await asyncio.wait_for(task, 5)
    assert adapter.peak == 2
    assert adapter.started == ids
    assert {row["id"] for row in read_rows(results)} == set(ids)
    assert outcome["outcome"] == "done" and outcome["items_done"] == 5


@pytest.mark.parametrize(
    ("status", "ids"),
    [("paused", "abc"), ("cancelled", "ab"), ("cancelled", "abc"), ("queued", "abc")],
)
async def test_owner_stop_drains_active_items(ledger, tmp_path, status, ids):
    destination = tmp_path / "owner-out.jsonl"
    destination.write_bytes(b"keep this")
    job_id, results = seed_job(
        ledger,
        tmp_path,
        [{"id": item, "prompt": item} for item in ids],
        concurrency=2,
        options={"out": str(destination)},
    )
    adapter = HoldingAdapter(scripts={"batch": PiScript(usage=Usage(1, 2, 0.25))})
    task = asyncio.create_task(run_job(ledger, {}, tmp_path, job_id, adapter=adapter))
    try:
        await asyncio.wait_for(adapter.two_active.wait(), 5)
        with Ledger(default_db_path(tmp_path)) as owner:
            if status == "cancelled":
                assert owner.move_batch_job(job_id, "cancelled", from_=["running"])
            else:
                assert owner.move_batch_job(job_id, "paused", from_=["running"], pause_kind="owner")
                if status == "queued":
                    assert owner.move_batch_job(job_id, "queued", from_=["paused"])
    finally:
        adapter.release.set()
        outcome = await asyncio.wait_for(task, 5)
    assert adapter.started == ["a", "b"]
    assert {row["id"] for row in read_rows(results)} == {"a", "b"}
    assert outcome["outcome"] == ("paused" if status == "queued" else status)
    assert outcome["items_done"] == 2 and outcome["cost_usd"] == 0.5
    assert ledger.get_batch_job(job_id)["status"] == status
    assert destination.read_bytes() == b"keep this"


async def test_interruption_during_recovery_starts_no_calls(ledger, tmp_path, monkeypatch):
    job_id, results = seed_job(ledger, tmp_path, [{"id": item, "prompt": item} for item in "ab"])
    set_batch_items = ledger.set_batch_items

    def interrupt_recovery(job_id, done, failed):
        set_batch_items(job_id, done, failed)
        if done == 0:
            task = asyncio.current_task()
            assert task is not None
            task.cancel()

    monkeypatch.setattr(ledger, "set_batch_items", interrupt_recovery)
    adapter = ScriptedPiAdapter({"batch": PiScript(usage=Usage(4, 7, 0.25))})
    task = asyncio.create_task(run_job(ledger, {}, tmp_path, job_id, adapter=adapter))
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)

    assert adapter.calls == []
    assert ledger.batch_progress(job_id)["calls"] == 0
    assert results.read_bytes() == b""
    job = ledger.get_batch_job(job_id)
    assert job["status"] == "paused" and job["pause_reason"] == "interrupted"


@pytest.mark.parametrize("owner_cancels", [False, True])
async def test_interruption_drains_active_call_and_does_not_admit_more(
    ledger, tmp_path, owner_cancels
):
    job_id, results = seed_job(ledger, tmp_path, [{"id": item, "prompt": item} for item in "ab"])
    active = asyncio.Event()
    release = asyncio.Event()
    started = []

    class InterruptAdapter(ScriptedPiAdapter):
        async def run(self, req, on_event, run_id):
            started.append(req.prompt)
            active.set()
            await asyncio.wait_for(release.wait(), 5)
            return await super().run(req, on_event, run_id)

    adapter = InterruptAdapter({"batch": PiScript(usage=Usage(4, 7, 0.25))})
    task = asyncio.create_task(run_job(ledger, {}, tmp_path, job_id, adapter=adapter))
    try:
        await asyncio.wait_for(active.wait(), 5)
        task.cancel()
        # Let the cancellation reach the executor before releasing the active call.
        await asyncio.sleep(0)
        if owner_cancels:
            with Ledger(default_db_path(tmp_path)) as owner:
                assert owner.move_batch_job(job_id, "cancelled", from_=["running"])
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)

    assert started == ["a"]
    assert ledger.batch_progress(job_id) == {
        "calls": 1,
        "tokens_in": 4,
        "tokens_out": 7,
        "cost_usd": 0.25,
    }
    assert [row["id"] for row in read_rows(results)] == ["a"]
    job = ledger.get_batch_job(job_id)
    assert job["items_done"] == 1 and job["items_failed"] == 0
    if owner_cancels:
        assert job["status"] == "cancelled" and job["pause_reason"] is None
    else:
        assert job["status"] == "paused" and job["pause_reason"] == "interrupted"


async def test_interruption_preserves_pause_when_result_append_fails(ledger, tmp_path, monkeypatch):
    job_id, results = seed_job(ledger, tmp_path, [{"id": i, "prompt": i} for i in "ab"])
    active = asyncio.Event()
    release = asyncio.Event()
    failure = OSError("cannot append result row")
    open_path = Path.open

    @contextmanager
    def broken_output(path):
        with open_path(path, "a+b") as stream:
            output = MagicMock(wraps=stream)
            output.__iter__.side_effect = lambda: iter(stream)
            output.write.side_effect = failure
            yield output

    def open_results(path, mode="r", *args, **kwargs):
        if path == results and mode == "a+b":
            return broken_output(path)
        return open_path(path, mode, *args, **kwargs)

    class InterruptAdapter(ScriptedPiAdapter):
        async def run(self, req, on_event, run_id):
            active.set()
            await asyncio.wait_for(release.wait(), 5)
            return await super().run(req, on_event, run_id)

    monkeypatch.setattr(Path, "open", open_results)
    adapter = InterruptAdapter({"batch": PiScript(usage=Usage(4, 7, 0.25))})
    task = asyncio.create_task(run_job(ledger, {}, tmp_path, job_id, adapter=adapter))
    try:
        await asyncio.wait_for(active.wait(), 5)
        task.cancel()
        await asyncio.sleep(0)  # Let the cancellation reach the executor before the append.
    finally:
        release.set()
        with pytest.raises(OSError) as caught:
            await asyncio.wait_for(task, 5)

    assert caught.value is failure
    assert [req.prompt for req in adapter.calls] == ["a"]
    assert ledger.batch_progress(job_id) == {
        "calls": 1,
        "tokens_in": 4,
        "tokens_out": 7,
        "cost_usd": 0.25,
    }
    assert results.read_bytes() == b""
    job = ledger.get_batch_job(job_id)
    assert job["status"] == "paused" and job["error"] is None
    assert job["pause_reason"] == "interrupted" and job["pause_kind"] == "system"
    assert job["items_done"] == 0
    assert ledger.move_batch_job(job_id, "queued", from_=["paused"])


async def test_contract_failure_stops_admission_and_pauses_queue(ledger, tmp_path):
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": item, "prompt": item} for item in ("a", "b")], expect="json"
    )
    adapter = ScriptedPiAdapter(
        {"batch": PiScript(ok=False, error_kind="contract", error_message="unreadable usage")}
    )
    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=adapter)
    assert outcome["outcome"] == "failed"
    assert (outcome["items_done"], outcome["items_failed"]) == (1, 1)
    assert ledger.get_batch_job(job_id)["error"] == "pi_contract: unreadable usage"
    pause = ledger.is_paused()
    assert pause["until"] is None
    assert job_id in pause["reason"] and "helmraiser queue resume" in pause["reason"]
    assert [req.prompt for req in adapter.calls] == ["a"]
    (row,) = read_rows(results)
    assert row["id"] == "a" and row["error"] == "contract: unreadable usage"
    assert row["parse_retries"] == 0 and row["fenced"] is False
    assert ledger.batch_progress(job_id)["calls"] == 1


@pytest.mark.parametrize("owner_pauses", [False, True])
async def test_contract_queue_pause_error_surfaces(ledger, tmp_path, monkeypatch, owner_pauses):
    job_id, results = seed_job(ledger, tmp_path, [{"id": i, "prompt": i} for i in "ab"])
    error_type = OSError if owner_pauses else sqlite3.OperationalError
    failure = error_type("cannot pause the queue")
    statuses = []

    def fail_pause(_reason):
        statuses.append(ledger.get_batch_job(job_id)["status"])
        if owner_pauses:
            assert ledger.move_batch_job(job_id, "paused", from_=["running"], pause_kind="owner")
        raise failure

    monkeypatch.setattr(ledger, "pause_queue", fail_pause)
    adapter = ScriptedPiAdapter(
        {"batch": PiScript(ok=False, error_kind="contract", error_message="unreadable usage")}
    )
    with pytest.raises(error_type) as caught:
        await run_job(ledger, {}, tmp_path, job_id, adapter=adapter)

    assert caught.value is failure
    assert statuses == ["running"]
    assert [req.prompt for req in adapter.calls] == ["a"]
    assert ledger.batch_progress(job_id)["calls"] == 1
    assert results.read_bytes() == b""
    job = ledger.get_batch_job(job_id)
    if owner_pauses:
        assert job["status"] == "paused" and job["pause_kind"] == "owner"
    else:
        assert job["status"] == "failed" and job["error"] == "ledger: cannot pause the queue"


async def test_contract_queue_pause_error_surfaces_during_interrupt(ledger, tmp_path, monkeypatch):
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": i, "prompt": i} for i in "abc"], concurrency=2
    )
    failure = sqlite3.OperationalError("cannot pause the queue")
    statuses = []

    def fail_pause(_reason):
        statuses.append(ledger.get_batch_job(job_id)["status"])
        raise failure

    monkeypatch.setattr(ledger, "pause_queue", fail_pause)
    adapter = HoldingAdapter(
        prompts={"a": PiScript(ok=False, error_kind="contract", error_message="unreadable usage")}
    )
    task = asyncio.create_task(run_job(ledger, {}, tmp_path, job_id, adapter=adapter))
    try:
        await asyncio.wait_for(adapter.two_active.wait(), 5)
        task.cancel()
        await asyncio.sleep(0)
    finally:
        adapter.release.set()
        with pytest.raises(sqlite3.OperationalError) as caught:
            await asyncio.wait_for(task, 5)

    assert caught.value is failure
    assert statuses == ["running"]
    assert adapter.started == ["a", "b"]
    assert ledger.batch_progress(job_id)["calls"] == 2
    assert [row["id"] for row in read_rows(results)] == ["b"]
    job = ledger.get_batch_job(job_id)
    assert job["status"] == "failed" and job["error"] == "ledger: cannot pause the queue"


async def test_executor_error_drains_active_items(ledger, tmp_path):
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": item, "prompt": item} for item in "abc"], concurrency=2
    )
    adapter = HoldingAdapter(prompts={"a": PiScript(side_effect=OSError("unavailable"))})
    task = asyncio.create_task(run_job(ledger, {}, tmp_path, job_id, adapter=adapter))
    try:
        await asyncio.wait_for(adapter.two_active.wait(), 5)
    finally:
        adapter.release.set()
        outcome = await asyncio.wait_for(task, 5)
    assert outcome["outcome"] == "failed"
    assert outcome["items_done"] == 1
    assert [row["id"] for row in read_rows(results)] == ["b"]
    assert adapter.started == ["a", "b"]
    assert "unavailable" in ledger.get_batch_job(job_id)["error"]


async def test_raising_adapter_preserves_owner_pause(ledger, tmp_path):
    job_id, results = seed_job(ledger, tmp_path, [{"id": i, "prompt": i} for i in "ab"])

    def pause_then_raise(_cwd):
        assert ledger.move_batch_job(job_id, "paused", from_=["running"], pause_kind="owner")
        raise RuntimeError("failed after pause")

    adapter = ScriptedPiAdapter({"batch": PiScript(action=pause_then_raise)})
    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=adapter)
    assert outcome["outcome"] == ledger.get_batch_job(job_id)["status"] == "paused"
    assert outcome["items_done"] == 0 and results.read_bytes() == b""
    assert [req.prompt for req in adapter.calls] == ["a"]


@pytest.mark.parametrize("operation", ["record_batch_call", "set_batch_items"])
async def test_ledger_write_error_fails_job_after_draining(
    ledger, tmp_path, monkeypatch, operation
):
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": item, "prompt": item} for item in "abc"], concurrency=2
    )
    original = getattr(ledger, operation)
    move = ledger.move_batch_job
    failure = sqlite3.OperationalError(f"cannot {operation}")
    write_failed = asyncio.Event()
    expected_rows = ["b"] if operation == "record_batch_call" else ["a", "b"]

    def fail_first_item(job_id, item_or_done, *args, **kwargs):
        if item_or_done in ("a", 1):
            write_failed.set()
            raise failure
        return original(job_id, item_or_done, *args, **kwargs)

    def check_drain(*args, **kwargs):
        assert [row["id"] for row in read_rows(results)] == expected_rows
        return move(*args, **kwargs)

    class DrainAdapter(HoldingAdapter):
        async def run(self, req, on_event, run_id):
            result = await super().run(req, on_event, run_id)
            if req.prompt == "b":
                await asyncio.wait_for(write_failed.wait(), 5)
            return result

    monkeypatch.setattr(ledger, operation, fail_first_item)
    monkeypatch.setattr(ledger, "move_batch_job", check_drain)
    adapter = DrainAdapter()
    task = asyncio.create_task(run_job(ledger, {}, tmp_path, job_id, adapter=adapter))
    try:
        await asyncio.wait_for(adapter.two_active.wait(), 5)
    finally:
        adapter.release.set()
        with pytest.raises(sqlite3.OperationalError) as caught:
            await asyncio.wait_for(task, 5)
    assert caught.value is failure
    assert adapter.started == ["a", "b"]
    job = ledger.get_batch_job(job_id)
    assert job["status"] == "failed"
    assert str(failure) in job["error"]
    assert [row["id"] for row in read_rows(results)] == expected_rows
    assert job["items_done"] == len(expected_rows)
    assert ledger.batch_progress(job_id)["calls"] == len(expected_rows)


@pytest.mark.parametrize("existing", [True, False])
async def test_out_replaces_destination_after_completion(ledger, tmp_path, existing):
    destination = tmp_path / "export" / "out.jsonl"
    if existing:
        destination.parent.mkdir()
        destination.write_bytes(b"old output")
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": "a", "prompt": "check"}], options={"out": str(destination)}
    )
    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=ScriptedPiAdapter())
    assert outcome["outcome"] == "done" and outcome["results_path"] == str(results)
    assert destination.read_bytes() == results.read_bytes()
    assert list(destination.parent.iterdir()) == [destination]


async def test_export_failure_keeps_completed_job_and_cleans_temp(ledger, tmp_path):
    destination = tmp_path / "export" / "not-a-file"
    destination.mkdir(parents=True)
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": "a", "prompt": "check"}], options={"out": str(destination)}
    )
    with pytest.raises(OSError):
        await run_job(ledger, {}, tmp_path, job_id, adapter=ScriptedPiAdapter())
    assert ledger.get_batch_job(job_id)["status"] == "done"
    assert [row["id"] for row in read_rows(results)] == ["a"]
    assert list(destination.parent.iterdir()) == [destination]
