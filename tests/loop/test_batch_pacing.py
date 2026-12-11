import asyncio
import os

import pytest

from helmraiser.loop.batch_run import PARSE_RETRY_NOTE, classify_error, retry_hint_seconds, run_job
from helmraiser.loop.budget import PAUSE_SECONDS
from helmraiser.pi.protocol import PiSessionResult, Usage
from tests.loop.conftest import FakeSleep
from tests.loop.test_batch_run import NOW, read_rows, seed_job
from tests.mocks.scripted_pi_adapter import PiScript, ScriptedPiAdapter


@pytest.mark.parametrize(
    ("ok", "kind", "message", "expected"),
    [
        (False, "quota", "429 Too Many Requests", "transient"),
        (False, "quota", "rate limit exceeded; retry after 20 seconds", "transient"),
        (False, "quota", "529 overloaded", "transient"),
        (False, "quota", "You have hit your usage limit", "usage_limit"),
        (False, "quota", "quota exceeded", "usage_limit"),
        (False, "quota", "insufficient quota", "usage_limit"),
        (False, "quota", "429 usage limit reached", "usage_limit"),
        (False, "quota", None, "usage_limit"),
        (False, "provider", "invalid API key", "error"),
        (False, "timeout", "response timed out", "error"),
        (True, "quota", "quota exceeded", "ok"),
    ],
)
def test_classify_error(ok, kind, message, expected):
    result = PiSessionResult(
        ok=ok,
        session_id="test",
        final_text="",
        stop_reason=None,
        error_kind=kind,
        error_message=message,
        usage=Usage(),
        tool_calls=0,
        returncode=0,
        timed_out=kind == "timeout",
        killed=False,
    )
    assert classify_error(result) == expected


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("rate limit exceeded; retry after 20 seconds", 20.0),
        ("Try again in 2 minutes", 120.0),
        ("Retry-After: 30", 30.0),
        ("Retry after 0.5 minute", 30.0),
        ("429 Too Many Requests", None),
        ("retry after 12 hours", None),
        ("Retry-After: NaN", None),
        ("Retry-After: " + "9" * 400, None),
    ],
)
def test_retry_hint_seconds(message, expected):
    assert retry_hint_seconds(message) == expected


def quota(message, **kwargs):
    return PiScript(ok=False, error_kind="quota", error_message=message, **kwargs)


async def test_transient_waits_then_succeeds(ledger, tmp_path):
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": "a", "prompt": "retry me"}, {"id": "b", "prompt": "next item"}]
    )
    adapter = ScriptedPiAdapter(
        prompts={
            "retry me": [
                quota("429; retry after 20 seconds", usage=Usage(1, 2, 0.25)),
                quota("429 Too Many Requests", usage=Usage(3, 4, 0.5)),
                PiScript(final_text="success", usage=Usage(5, 6, 1.0)),
            ],
            "next item": PiScript(),
        }
    )
    waits = []
    waiting = asyncio.Event()
    release = asyncio.Event()

    async def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 1:
            waiting.set()
            await asyncio.wait_for(release.wait(), 5)

    task = asyncio.create_task(
        run_job(ledger, {}, tmp_path, job_id, adapter=adapter, clock=lambda: NOW, sleep=sleep)
    )
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        assert [req.prompt for req in adapter.calls] == ["retry me"]
        assert ledger.batch_progress(job_id)["calls"] == 1
        assert read_rows(results) == []
    finally:
        release.set()
        outcome = await asyncio.wait_for(task, 5)

    assert [req.prompt for req in adapter.calls] == ["retry me"] * 3 + ["next item"]
    assert waits == [20.0, 60.0]
    first, second = read_rows(results)
    assert (first["id"], second["id"]) == ("a", "b")
    assert first["error"] is None and first["raw_text"] == "success"
    assert first["retries"] == 2 and first["parse_retries"] == 0
    assert first["usage"] == {"tokens_in": 9, "tokens_out": 12}
    assert first["cost"] == outcome["cost_usd"] == 1.75
    assert ledger.batch_progress(job_id) == {
        "calls": 4,
        "tokens_in": 9,
        "tokens_out": 12,
        "cost_usd": 1.75,
    }
    assert outcome["outcome"] == "done" and outcome["items_failed"] == 0


async def test_transient_retries_exhausted(ledger, tmp_path):
    job_id, results = seed_job(ledger, tmp_path, [{"id": "a", "prompt": "retry me"}])
    adapter = ScriptedPiAdapter(prompts={"retry me": quota("529 overloaded")})
    sleep = FakeSleep()

    outcome = await run_job(
        ledger, {}, tmp_path, job_id, adapter=adapter, clock=lambda: NOW, sleep=sleep
    )

    assert sleep.calls == [60.0] * 5
    assert [req.prompt for req in adapter.calls] == ["retry me"] * 6
    assert ledger.batch_progress(job_id)["calls"] == 6
    (row,) = read_rows(results)
    assert row["retries"] == 5 and row["error"] == "quota: 529 overloaded"
    assert outcome["outcome"] == "done" and outcome["items_failed"] == 1


async def test_transient_during_parse_retry(ledger, tmp_path):
    prompt = "judge this"
    job_id, results = seed_job(ledger, tmp_path, [{"id": "a", "prompt": prompt}], expect="json")
    amended = f"{prompt}\n\n{PARSE_RETRY_NOTE}"
    adapter = ScriptedPiAdapter(
        prompts={
            amended: [quota("429 Too Many Requests"), PiScript(final_text="42")],
            prompt: PiScript(final_text="not JSON"),
        }
    )
    sleep = FakeSleep()

    outcome = await run_job(
        ledger, {}, tmp_path, job_id, adapter=adapter, clock=lambda: NOW, sleep=sleep
    )

    assert sleep.calls == [60.0]
    assert [req.prompt for req in adapter.calls] == [prompt, amended, amended]
    (row,) = read_rows(results)
    assert row["retries"] == row["parse_retries"] == 1
    assert row["parsed_json"] == 42 and row["error"] is None
    assert outcome["items_done"] == 1 and outcome["items_failed"] == 0


async def test_usage_limit_holds_provider_and_leaves_item_for_resume(ledger, tmp_path):
    prompts = ["first", "second", "third"]
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": prompt, "prompt": prompt} for prompt in prompts]
    )
    message = "429 usage limit reached"
    adapter = ScriptedPiAdapter(prompts={"second": quota(message, usage=Usage(2, 3, 0.25))})
    sleep = FakeSleep()

    outcome = await run_job(
        ledger, {}, tmp_path, job_id, adapter=adapter, clock=lambda: NOW, sleep=sleep
    )

    assert sleep.calls == []
    assert outcome["outcome"] == "paused"
    assert (outcome["items_done"], outcome["items_failed"], outcome["cost_usd"]) == (1, 0, 0.25)
    assert [req.prompt for req in adapter.calls] == prompts[:2]
    assert [row["id"] for row in read_rows(results)] == prompts[:1]
    assert ledger.batch_progress(job_id)["calls"] == 2
    job = ledger.get_batch_job(job_id)
    assert job["pause_reason"] == "quota:example" and job["pause_kind"] == "quota"
    assert ledger.provider_holds(NOW) == {
        "example": {"until": NOW + PAUSE_SECONDS, "detail": message}
    }
    assert ledger.is_paused() is None

    assert ledger.move_batch_job(job_id, "queued", from_=["paused"])
    assert ledger.claim_batch_job(job_id, os.getpid())
    resumed = ScriptedPiAdapter()
    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=resumed, clock=lambda: NOW)

    assert [req.prompt for req in resumed.calls] == prompts[1:]
    assert [row["id"] for row in read_rows(results)] == prompts
    assert ledger.batch_progress(job_id)["calls"] == 4
    assert outcome["outcome"] == "done" and outcome["items_done"] == 3
    assert outcome["cost_usd"] == 0.25
