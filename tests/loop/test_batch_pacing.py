import asyncio
import os
import sqlite3

import pytest

from helmraiser.ledger.db import Ledger
from helmraiser.loop import spend
from helmraiser.loop.batch_run import PARSE_RETRY_NOTE, classify_error, retry_hint_seconds, run_job
from helmraiser.loop.budget import PAUSE_SECONDS
from helmraiser.pi.protocol import PiSessionResult, Usage
from tests.loop.conftest import FakeClock, FakeSleep
from tests.loop.test_batch_run import NOW, HoldingAdapter, read_rows, seed_job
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
        waits.append((len(adapter.calls), seconds))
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
    assert [sum(s for call, s in waits if call == n) for n in (1, 2)] == [20.0, 60.0]
    assert waits == [(1, 5.0)] * 4 + [(2, 5.0)] * 12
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
    waits = []

    async def sleep(seconds):
        waits.append((len(adapter.calls), seconds))

    outcome = await run_job(
        ledger, {}, tmp_path, job_id, adapter=adapter, clock=lambda: NOW, sleep=sleep
    )

    assert [sum(s for call, s in waits if call == n) for n in range(1, 6)] == [60.0] * 5
    assert waits == [(n, 5.0) for n in range(1, 6) for _ in range(12)]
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

    assert sum(sleep.calls) == 60.0 and sleep.calls == [5.0] * 12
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
        "example": {"until": NOW + PAUSE_SECONDS, "detail": message, "manual": False}
    }
    assert ledger.is_paused() is None

    assert ledger.move_batch_job(job_id, "queued", from_=["paused"])
    assert ledger.claim_batch_job(job_id, os.getpid())
    resumed = ScriptedPiAdapter()
    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=resumed, clock=lambda: NOW)

    assert [req.prompt for req in resumed.calls] == prompts[1:]
    rows = read_rows(results)
    assert [row["id"] for row in rows] == prompts
    assert rows[1]["usage"] == {"tokens_in": 0, "tokens_out": 0}
    assert rows[1]["cost"] == 0.0
    assert ledger.batch_progress(job_id) == {
        "calls": 4,
        "tokens_in": 2,
        "tokens_out": 3,
        "cost_usd": 0.25,
    }
    assert outcome["outcome"] == "done" and outcome["items_done"] == 3
    assert outcome["cost_usd"] == 0.25


async def test_spend_write_error_surfaces_after_quota_pause(ledger, tmp_path, monkeypatch):
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": i, "prompt": i} for i in "abc"], concurrency=2
    )
    failure = sqlite3.OperationalError("cannot record spend")
    paused = asyncio.Event()
    move = ledger.move_batch_job
    record_batch_call = ledger.record_batch_call

    def track_pause(job_id, to, **kwargs):
        moved = move(job_id, to, **kwargs)
        if moved and to == "paused":
            paused.set()
        return moved

    def fail_second_write(job_id, item_id, *args, **kwargs):
        if item_id == "b":
            assert ledger.get_batch_job(job_id)["status"] == "paused"
            raise failure
        return record_batch_call(job_id, item_id, *args, **kwargs)

    class QuotaFirstAdapter(HoldingAdapter):
        async def run(self, req, on_event, run_id):
            result = await super().run(req, on_event, run_id)
            if req.prompt == "b":
                await asyncio.wait_for(paused.wait(), 5)
            return result

    monkeypatch.setattr(ledger, "move_batch_job", track_pause)
    monkeypatch.setattr(ledger, "record_batch_call", fail_second_write)
    adapter = QuotaFirstAdapter(prompts={"a": quota("usage limit reached")})
    task = asyncio.create_task(run_job(ledger, {}, tmp_path, job_id, adapter=adapter))
    try:
        await asyncio.wait_for(adapter.two_active.wait(), 5)
    finally:
        adapter.release.set()
        with pytest.raises(sqlite3.OperationalError) as caught:
            await asyncio.wait_for(task, 5)

    assert caught.value is failure
    assert adapter.started == ["a", "b"]
    assert ledger.batch_progress(job_id)["calls"] == 1
    assert read_rows(results) == []
    job = ledger.get_batch_job(job_id)
    assert job["status"] == "paused"
    assert job["pause_kind"] == "quota" and job["pause_reason"] == "quota:example"


@pytest.mark.parametrize("interrupt", [False, True], ids=["quota", "ctrl-c"])
async def test_retry_sleep_wakes_when_invocation_stops(ledger, tmp_path, interrupt):
    prompts = ["first", "second", "third"]
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": prompt, "prompt": prompt} for prompt in prompts], concurrency=2
    )
    sleep_started = asyncio.Event()
    sleep_finished = asyncio.Event()
    release_sleep = asyncio.Event()
    call_started = asyncio.Event()
    release_call = asyncio.Event()
    started = []

    async def sleep(seconds):
        assert seconds == 5.0
        sleep_started.set()
        try:
            await release_sleep.wait()
        finally:
            sleep_finished.set()

    class GatedAdapter(ScriptedPiAdapter):
        async def run(self, req, on_event, run_id):
            started.append(req.prompt)
            if req.prompt == "second":
                call_started.set()
                await release_call.wait()
            return await super().run(req, on_event, run_id)

    adapter = GatedAdapter(
        prompts={
            "first": quota("429; retry after 900 seconds"),
            "second": PiScript() if interrupt else quota("usage limit reached"),
        }
    )
    task = asyncio.create_task(run_job(ledger, {}, tmp_path, job_id, adapter=adapter, sleep=sleep))
    try:
        await asyncio.wait_for(call_started.wait(), 5)
        await asyncio.wait_for(sleep_started.wait(), 5)
        if interrupt:
            task.cancel()
        else:
            release_call.set()
        await asyncio.wait_for(sleep_finished.wait(), 5)
        if interrupt:
            # The retry sleep is drained even though the provider call still has to finish.
            assert not task.done()
    finally:
        release_call.set()
        release_sleep.set()
        if interrupt:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
        else:
            outcome = await asyncio.wait_for(task, 5)
            assert outcome["outcome"] == "paused"

    assert started == prompts[:2]
    assert ledger.batch_progress(job_id)["calls"] == 2
    assert [row["id"] for row in read_rows(results)] == (["second"] if interrupt else [])
    job = ledger.get_batch_job(job_id)
    assert job["status"] == "paused"
    assert job["pause_kind"] == ("system" if interrupt else "quota")
    assert job["pause_reason"] == ("interrupted" if interrupt else "quota:example")


@pytest.mark.parametrize("status", ["paused", "cancelled"])
async def test_retry_wait_polls_for_external_stop(ledger, tmp_path, status):
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": "a", "prompt": "retry me"}, {"id": "b", "prompt": "next item"}]
    )
    adapter = ScriptedPiAdapter(prompts={"retry me": quota("429 Too Many Requests")})
    clock = FakeClock(NOW)
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        clock.advance(seconds)
        if clock() >= NOW + 10:
            with Ledger(ledger.db_path) as owner:
                assert owner.move_batch_job(
                    job_id,
                    status,
                    from_=["running"],
                    pause_kind="owner" if status == "paused" else None,
                )

    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=adapter, clock=clock, sleep=sleep)

    assert waits == [5.0, 5.0] and clock() == NOW + 10
    assert outcome["outcome"] == status
    assert [req.prompt for req in adapter.calls] == ["retry me"]
    assert read_rows(results) == []
    assert ledger.batch_progress(job_id)["calls"] == 1
    job = ledger.get_batch_job(job_id)
    assert job["pause_kind"] == ("owner" if status == "paused" else None)


@pytest.mark.parametrize(
    ("max_calls", "max_cost_usd", "n_sent", "reason"),
    [
        (1, None, 1, "max_calls"),
        (None, 0.25, 1, "max_cost"),
        (1, 0.25, 1, "max_calls"),
        (0, None, 0, "max_calls"),
        (None, 0.0, 0, "max_cost"),
        (None, None, 2, None),
        (2, 0.5, 2, None),
    ],
)
async def test_per_job_limits(ledger, tmp_path, max_calls, max_cost_usd, n_sent, reason):
    prompts = ["first", "second"]
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": prompt, "prompt": prompt} for prompt in prompts]
    )
    if max_calls is not None or max_cost_usd is not None:
        assert ledger.set_batch_limits(job_id, max_calls=max_calls, max_cost_usd=max_cost_usd)
    adapter = ScriptedPiAdapter({"batch": PiScript(usage=Usage(1, 2, 0.25))})

    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=adapter, clock=lambda: NOW)

    assert outcome["outcome"] == ("paused" if reason else "done")
    assert outcome["items_done"] == ledger.batch_progress(job_id)["calls"] == n_sent
    assert outcome["cost_usd"] == 0.25 * n_sent
    assert [req.prompt for req in adapter.calls] == prompts[:n_sent]
    assert [row["id"] for row in read_rows(results)] == prompts[:n_sent]
    job = ledger.get_batch_job(job_id)
    assert job["pause_reason"] == reason and job["pause_kind"] == ("limit" if reason else None)


async def test_per_job_limit_drains_in_flight_calls(ledger, tmp_path):
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": i, "prompt": i} for i in "abc"], concurrency=2
    )
    assert ledger.set_batch_limits(job_id, max_calls=1)
    adapter = HoldingAdapter()
    task = asyncio.create_task(run_job(ledger, {}, tmp_path, job_id, adapter=adapter))
    try:
        await asyncio.wait_for(adapter.two_active.wait(), 5)
        assert adapter.started == ["a", "b"]
        assert ledger.batch_progress(job_id)["calls"] == 0
    finally:
        adapter.release.set()
        outcome = await asyncio.wait_for(task, 5)

    assert adapter.started == ["a", "b"]
    assert {row["id"] for row in read_rows(results)} == {"a", "b"}
    assert ledger.batch_progress(job_id)["calls"] == outcome["items_done"] == 2
    assert outcome["outcome"] == "paused"
    job = ledger.get_batch_job(job_id)
    assert job["pause_reason"] == "max_calls" and job["pause_kind"] == "limit"


@pytest.mark.parametrize("transient", [False, True])
async def test_limit_blocks_item_follow_up(ledger, tmp_path, transient):
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": "a", "prompt": "judge this"}], expect="json"
    )
    assert ledger.set_batch_limits(job_id, max_calls=1)
    first = quota("429 Too Many Requests") if transient else PiScript(final_text="not JSON")
    adapter = ScriptedPiAdapter(prompts={"judge this": [first, PiScript(final_text="42")]})
    sleep = FakeSleep()

    for _ in range(2):
        outcome = await run_job(
            ledger, {}, tmp_path, job_id, adapter=adapter, clock=lambda: NOW, sleep=sleep
        )
        assert sleep.calls == []
        assert [req.prompt for req in adapter.calls] == ["judge this"]
        assert ledger.batch_progress(job_id)["calls"] == 1
        assert read_rows(results) == []
        assert outcome["outcome"] == "paused" and outcome["items_done"] == 0
        job = ledger.get_batch_job(job_id)
        assert job["pause_reason"] == "max_calls" and job["pause_kind"] == "limit"
        assert ledger.move_batch_job(job_id, "queued", from_=["paused"])
        assert ledger.claim_batch_job(job_id, os.getpid())

    assert ledger.set_batch_limits(job_id, max_calls=2)
    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=adapter, clock=lambda: NOW)
    assert [req.prompt for req in adapter.calls] == ["judge this", "judge this"]
    (row,) = read_rows(results)
    assert row["parsed_json"] == 42 and row["parse_retries"] == row["retries"] == 0
    assert outcome["outcome"] == "done" and ledger.batch_progress(job_id)["calls"] == 2


async def test_limit_rechecked_after_transient_wait(ledger, tmp_path):
    job_id, results = seed_job(ledger, tmp_path, [{"id": "a", "prompt": "judge this"}])
    adapter = ScriptedPiAdapter(prompts={"judge this": [quota("429"), PiScript()]})

    async def sleep(_seconds):
        assert ledger.set_batch_limits(job_id, max_calls=1)

    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=adapter, sleep=sleep)

    assert [req.prompt for req in adapter.calls] == ["judge this"]
    assert read_rows(results) == []
    assert outcome["outcome"] == "paused"
    assert ledger.get_batch_job(job_id)["pause_reason"] == "max_calls"


@pytest.mark.parametrize("stop_at", [0.9, None])
async def test_subscription_stop_at(ledger, tmp_path, monkeypatch, stop_at):
    job_id, results = seed_job(ledger, tmp_path, [{"id": "a", "prompt": "judge this"}])
    config = {"subscriptions": {"example": {"stop_at": stop_at, "warn_at": 0.8}}}
    reads = []

    def live_for(_ledger, _config, now):
        reads.append(now)
        return {"example": {"5h": {"fraction": 0.9 if stop_at else 1.0}}}

    monkeypatch.setattr(spend, "live_for", live_for)
    adapter = ScriptedPiAdapter()
    outcome = await run_job(ledger, config, tmp_path, job_id, adapter=adapter, clock=lambda: NOW)

    job = ledger.get_batch_job(job_id)
    if stop_at is not None:
        assert outcome["outcome"] == "paused"
        assert job["pause_reason"] == "usage:example:5h" and job["pause_kind"] == "usage"
        assert reads == [NOW]
        assert adapter.calls == [] and read_rows(results) == []
        assert ledger.batch_progress(job_id)["calls"] == 0
    else:
        assert outcome["outcome"] == "done"
        assert job["pause_reason"] is None and job["pause_kind"] is None
        assert reads == []
        assert [req.prompt for req in adapter.calls] == ["judge this"]
        assert ledger.batch_progress(job_id)["calls"] == 1


async def test_owner_cancel_during_usage_refresh_stops_dispatch(ledger, tmp_path, monkeypatch):
    job_id, results = seed_job(ledger, tmp_path, [{"id": "a", "prompt": "judge this"}])
    config = {"subscriptions": {"example": {"stop_at": 0.9}}}

    def live_for(ledger, _config, _now):
        assert ledger.move_batch_job(job_id, "cancelled", from_=["running"])
        return {"example": {"5h": {"fraction": 0.8}}}

    monkeypatch.setattr(spend, "live_for", live_for)
    adapter = ScriptedPiAdapter()
    outcome = await run_job(ledger, config, tmp_path, job_id, adapter=adapter, clock=lambda: NOW)

    assert outcome["outcome"] == "cancelled"
    assert adapter.calls == [] and read_rows(results) == []
    assert ledger.batch_progress(job_id)["calls"] == 0


async def test_interrupt_during_usage_refresh_stops_dispatch(ledger, tmp_path, monkeypatch):
    job_id, results = seed_job(ledger, tmp_path, [{"id": "a", "prompt": "judge this"}])
    config = {"subscriptions": {"example": {"stop_at": 0.9}}}

    def live_for(_ledger, _config, _now):
        task.cancel()
        return {"example": {"5h": {"fraction": 0.8}}}

    monkeypatch.setattr(spend, "live_for", live_for)
    adapter = ScriptedPiAdapter()
    task = asyncio.create_task(
        run_job(ledger, config, tmp_path, job_id, adapter=adapter, clock=lambda: NOW)
    )

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)

    assert adapter.calls == [] and read_rows(results) == []
    assert ledger.batch_progress(job_id)["calls"] == 0
    job = ledger.get_batch_job(job_id)
    assert job["status"] == "paused"
    assert job["pause_reason"] == "interrupted" and job["pause_kind"] == "system"


async def test_subscription_usage_check_interval(ledger, tmp_path, monkeypatch):
    prompts = ["first", "second", "third", "fourth"]
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": prompt, "prompt": prompt} for prompt in prompts]
    )
    config = {"subscriptions": {"example": {"stop_at": 0.9}}}
    clock = FakeClock(NOW)
    checks = []
    usage = spend.usage

    def record_usage(ledger, config, now, *, live):
        checks.append(now)
        return usage(ledger, config, now, live=live)

    def live_for(_ledger, _config, now):
        return {"example": {"week": {"fraction": 0.8 if now == NOW else 0.95}}}

    monkeypatch.setattr(spend, "usage", record_usage)
    monkeypatch.setattr(spend, "live_for", live_for)

    def advance(seconds):
        return PiScript(action=lambda _cwd: clock.advance(seconds))

    adapter = ScriptedPiAdapter(
        prompts={"first": advance(10), "second": advance(19), "third": advance(1)}
    )
    outcome = await run_job(ledger, config, tmp_path, job_id, adapter=adapter, clock=clock)

    assert checks == [NOW, NOW + 30]
    assert [req.prompt for req in adapter.calls] == prompts[:3]
    assert [row["id"] for row in read_rows(results)] == prompts[:3]
    assert outcome["outcome"] == "paused" and outcome["items_done"] == 3
    job = ledger.get_batch_job(job_id)
    assert job["pause_reason"] == "usage:example:week" and job["pause_kind"] == "usage"


@pytest.mark.parametrize(("bypass", "max_calls"), [("switch", 1), ("flag", 1), (None, 0)])
async def test_bypassing_subscription_caps_keeps_job_limits(
    ledger, tmp_path, monkeypatch, bypass, max_calls
):
    job_id, results = seed_job(ledger, tmp_path, [{"id": i, "prompt": i} for i in "ab"])
    assert ledger.set_batch_limits(
        job_id, max_calls=max_calls, max_cost_usd=0 if not bypass else None
    )
    if bypass == "switch":
        ledger.set_caps_switch("off")
    config = {"subscriptions": {"example": {"stop_at": 0.9}}}
    reads = []
    usage = spend.usage

    def record_usage(ledger, config, now, *, live):
        reads.append(now)
        return usage(ledger, config, now, live=live)

    monkeypatch.setattr(spend, "usage", record_usage)
    monkeypatch.setattr(spend, "live_for", lambda *_: {"example": {"5h": {"fraction": 1.0}}})
    adapter = ScriptedPiAdapter()
    outcome = await run_job(
        ledger,
        config,
        tmp_path,
        job_id,
        adapter=adapter,
        clock=lambda: NOW,
        no_caps=bypass == "flag",
    )

    assert reads == []
    assert len(adapter.calls) == len(read_rows(results)) == max_calls
    assert outcome["outcome"] == "paused" and outcome["items_done"] == max_calls
    job = ledger.get_batch_job(job_id)
    assert job["pause_reason"] == "max_calls" and job["pause_kind"] == "limit"


def call_errors(first, last):
    return {
        f"item {n:02d}": PiScript(
            ok=False, error_kind="provider", error_message=f"invalid model {n}"
        )
        for n in range(first, last + 1)
    }


async def test_consecutive_errors_fail_job(ledger, tmp_path):
    scripts = call_errors(1, 11)
    prompts = list(scripts)
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": prompt, "prompt": prompt} for prompt in prompts]
    )
    adapter = ScriptedPiAdapter(prompts=scripts)
    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=adapter)

    assert [req.prompt for req in adapter.calls] == prompts[:10]
    assert [row["id"] for row in read_rows(results)] == prompts[:10]
    assert outcome["outcome"] == "failed"
    assert outcome["items_done"] == outcome["items_failed"] == 10
    assert (
        ledger.get_batch_job(job_id)["error"] == "10 consecutive errors: provider: invalid model 10"
    )


async def test_success_resets_consecutive_errors(ledger, tmp_path):
    scripts = call_errors(1, 9) | {"good item": PiScript()} | call_errors(10, 20)
    prompts = list(scripts)
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": prompt, "prompt": prompt} for prompt in prompts]
    )
    adapter = ScriptedPiAdapter(prompts=scripts)
    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=adapter)

    assert [req.prompt for req in adapter.calls] == prompts[:-1]
    rows = read_rows(results)
    assert [row["id"] for row in rows] == prompts[:-1]
    assert rows[9]["id"] == "good item" and rows[9]["error"] is None
    assert outcome["outcome"] == "failed"
    assert outcome["items_done"] == 20 and outcome["items_failed"] == 19
    assert (
        ledger.get_batch_job(job_id)["error"] == "10 consecutive errors: provider: invalid model 19"
    )


async def test_parse_failure_does_not_change_error_streak(ledger, tmp_path):
    bad_json = "bad json item"
    scripts = call_errors(1, 9) | {bad_json: PiScript(final_text="not JSON")} | call_errors(10, 11)
    prompts = list(scripts)
    job_id, results = seed_job(
        ledger, tmp_path, [{"id": prompt, "prompt": prompt} for prompt in prompts], expect="json"
    )
    adapter = ScriptedPiAdapter(prompts=scripts)
    outcome = await run_job(ledger, {}, tmp_path, job_id, adapter=adapter)

    assert [req.prompt for req in adapter.calls] == prompts[:10] + [
        f"{bad_json}\n\n{PARSE_RETRY_NOTE}",
        prompts[10],
    ]
    rows = read_rows(results)
    assert [row["id"] for row in rows] == prompts[:-1]
    assert rows[9]["error"] is None
    assert rows[9]["parse_error"]["raw_texts"] == ["not JSON"] * 2
    assert outcome["outcome"] == "failed"
    assert outcome["items_done"] == outcome["items_failed"] == 11
    assert (
        ledger.get_batch_job(job_id)["error"] == "10 consecutive errors: provider: invalid model 10"
    )
