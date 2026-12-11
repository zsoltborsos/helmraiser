import json
from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from helmraiser.ledger import db
from helmraiser.ledger.db import Ledger, default_db_path
from helmraiser.loop.batch import (
    JOB_ID_PATTERN,
    BatchInputError,
    UnknownBatchJob,
    batch_dir,
    batch_payload,
    estimate,
    model_prices,
    new_job_id,
    notes_for,
    pi_agent_dir,
    read_items,
    refusal,
    snapshot_items,
)


def test_read_items_valid(tmp_path: Path) -> None:
    source = tmp_path / "source.jsonl"
    source.write_text(
        '\n{"id":" one ","prompt":" é ","system":"","metadata":[null,4]}\n'
        ' \t\n{"id":"one","prompt":"go"}',
        encoding="utf-8",
    )
    assert read_items(source) == [
        {"id": " one ", "prompt": " é ", "system": "", "metadata": [None, 4]},
        {"id": "one", "prompt": "go"},
    ]


def test_read_items_reports_problems(tmp_path: Path) -> None:
    source = tmp_path / "source.jsonl"
    source.write_bytes(
        b'{"id":"a","prompt":"go"}\n\n{broken\n42\n'
        b'{"id":" ","prompt":3,"system":null,"prompts":"go"}\n'
        b'{"id":"a","prompt":" "}\n'
        b'{"id":"b","prompt":"go","metadata":[NaN]}\n'
        b'{"id":"b","prompt":"\xff"}\n'
    )
    with pytest.raises(BatchInputError) as caught:
        read_items(source)
    errors = caught.value.errors
    assert errors[0].startswith("line 3: invalid JSON:")
    assert errors[1:8] == [
        "line 4: expected an object",
        "line 5: id must be a non-blank string",
        "line 5: prompt must be a non-blank string",
        "line 5: system must be a string",
        "line 5: unknown key 'prompts'",
        "line 6: duplicate id 'a'",
        "line 6: prompt must be a non-blank string",
    ]
    assert errors[8] == "line 7: invalid JSON: non-JSON constant NaN"
    assert errors[9].startswith("line 8: invalid JSON:")
    assert len(errors) == 10
    assert str(caught.value) == "\n".join(errors)
    for blank in (b"", b"\n \t\r\n"):
        source.write_bytes(blank)
        with pytest.raises(BatchInputError, match="^line 1: no items$"):
            read_items(source)


def test_read_items_limits_problems(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "source.jsonl"
    original_open = Path.open

    def physical_lines() -> Iterator[bytes]:
        yield from [b"{}\n"] * 10
        pytest.fail("read past the 20th problem")

    def open_lines(path, *args, **kwargs):
        if path == source:
            return nullcontext(physical_lines())
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_lines)
    with pytest.raises(BatchInputError) as caught:
        read_items(source)
    assert len(caught.value.errors) == 20
    assert caught.value.errors[-1] == "line 10: prompt must be a non-blank string"


def test_snapshot_items(tmp_path: Path) -> None:
    source = tmp_path / "source.jsonl"
    first = b' { "id" : "1", "prompt": "first" }  \r\n'
    last = b'{"id":"2","prompt":"second"}'
    source.write_bytes(first + b"\r\n \t\n" + last)
    items = read_items(source)
    source.write_bytes(b"changed")
    job = new_job_id()
    assert JOB_ID_PATTERN.fullmatch(job)
    with pytest.raises(ValueError, match="invalid batch job ID"):
        batch_dir(tmp_path, "../escape")
    path = snapshot_items(tmp_path, job, items, "system\r\n")
    assert path == tmp_path / "batches" / job / "items.jsonl"
    assert path.read_bytes() == first + last
    assert path.with_name("system.txt").read_bytes() == b"system\r\n"
    assert not path.with_name("results.jsonl").exists()
    with pytest.raises(FileExistsError):
        snapshot_items(tmp_path, job, [], None)
    assert path.read_bytes() == first + last

    ordinary = snapshot_items(tmp_path, new_job_id(), list(items), None)
    assert read_items(ordinary) == items
    assert not ordinary.with_name("system.txt").exists()

    failed_job = new_job_id()
    with pytest.raises(TypeError):
        snapshot_items(tmp_path, failed_job, [{"metadata": object()}], None)
    assert not batch_dir(tmp_path, failed_job).exists()


@pytest.fixture(autouse=True)
def agent_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "pi-agent"
    directory.mkdir()
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(directory))
    return directory


def test_pi_agent_dir(agent_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert pi_agent_dir() == agent_dir
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", "~/override")
    assert pi_agent_dir() == tmp_path / "override"
    monkeypatch.delenv("PI_CODING_AGENT_DIR")
    assert pi_agent_dir() == tmp_path / ".pi" / "agent"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", "")
    assert pi_agent_dir() == tmp_path / ".pi" / "agent"


@pytest.mark.parametrize(
    "contents",
    [
        None,
        "{bad",
        "null",
        "{}",
        '{"provider":{"models":[{"id":"other"}]}}',
        '{"provider":{"models":[{"id":"id"}]}}',
    ],
)
def test_model_prices_unpriced(agent_dir: Path, contents: str | None) -> None:
    if contents is not None:
        (agent_dir / "models-store.json").write_text(contents, encoding="utf-8")
    assert model_prices("provider/id:high") is None


@pytest.mark.parametrize(
    "cost",
    [
        None,
        {"input": 1},
        {"input": "1", "output": 2},
        {"input": True, "output": 2},
        {"input": 1, "output": -2},
        {"input": 1, "output": float("inf")},
        {"input": 1, "output": 2, "tiers": None},
        {"input": 1, "output": 2, "tiers": [{"inputTokensAbove": True, "input": 1, "output": 2}]},
        {"input": 1, "output": 2, "tiers": [{"inputTokensAbove": 10, "input": 1}]},
        {"input": 1, "output": 2, "tiers": [{"inputTokensAbove": -1, "input": 1, "output": 2}]},
    ],
)
def test_model_prices_invalid_cost(agent_dir: Path, cost) -> None:
    store = {"provider": {"models": [{"id": "id", "cost": cost}]}}
    (agent_dir / "models-store.json").write_text(json.dumps(store), encoding="utf-8")
    assert model_prices("provider/id", agent_dir) is None


def test_estimate(agent_dir: Path) -> None:
    items = [
        {"prompt": "abc", "system": ""},  # 1 token, no job-system fallback
        {"prompt": "abcd"},  # 2 tokens, exactly on the lower threshold
        {"prompt": "abcdef", "system": "123456"},  # 3 tokens, lower tier
        {"prompt": "abcdefghijklmno"},  # 5 tokens, higher tier
    ]
    base = {"input": 2, "output": 8, "cacheRead": 500}
    tiers = [
        {"inputTokensAbove": 4, "input": 13, "output": 17},
        {"inputTokensAbove": 2, "input": 5, "output": 11},
    ]
    store = {
        "provider": {
            "models": [
                {"id": "base", "cost": base},
                {"id": "nested/id", "cost": {**base, "tiers": tiers}},
                {"id": "free", "cost": {"input": 0, "output": 0}},
            ]
        },
        "other": {"models": [{"id": "nested/id", "cost": {"input": 100, "output": 200}}]},
    }
    (agent_dir / "models-store.json").write_text(json.dumps(store), encoding="utf-8")
    prices = model_prices("provider/nested/id:high")
    assert prices == {"input": 2, "output": 8, "tiers": tiers}
    unpriced = {
        "items": 4,
        "input_tokens": 11,
        "output_tokens": 28,
        "cost_usd": None,
        "price_basis": None,
    }
    assert estimate(items, "sys!", max_output=7, prices=None) == unpriced
    assert estimate(items, "sys!", max_output=7, prices=prices) == {
        **unpriced,
        "cost_usd": pytest.approx((58 + 60 + 92 + 184) / 1e6),
        "price_basis": "pi models store: provider/nested/id",
    }
    base_prices = model_prices("provider/base")
    assert base_prices == {"input": 2, "output": 8, "tiers": []}
    assert estimate(items, "sys!", max_output=7, prices=base_prices) == {
        **unpriced,
        "cost_usd": pytest.approx((11 * 2 + 28 * 8) / 1e6),
        "price_basis": "pi models store: provider/base",
    }
    assert estimate(items, "sys!", max_output=7, prices=model_prices("provider/free")) == {
        **unpriced,
        "cost_usd": 0.0,
        "price_basis": "pi models store: provider/free",
    }
    assert model_prices("other/nested/id") == {"input": 100, "output": 200, "tiers": []}


def test_refusal() -> None:
    sub = {
        "default_monthly_limit_usd": 64,
        "monthly_limit_usd": {"id": 16},
        "window_share": {"5h": 0.25, "week": 0.5},
        "stop_at": 0.75,
        "projection_usd": 0.01,
    }
    config = {"subscriptions": {"provider": sub}}
    five_hour = {"fraction": 0.5, "resets_at": 789}
    week = {"fraction": 0.625, "resets_at": 800}
    usage = {"provider": {"week": week, "5h": five_hour}}
    model = "provider/id:high"
    assert refusal(config, usage, "provider", model, 0.9999) is None
    assert refusal(config, usage, "provider", model, 1.0) == {
        "reason": "usage:provider:5h",
        "until": 789,
        "fraction": 0.5,
        "projected": 0.25,
        "stop_at": 0.75,
    }
    assert refusal(config, {"provider": {"week": week}}, "provider", model, 1.0) == {
        "reason": "usage:provider:week",
        "until": 800,
        "fraction": 0.625,
        "projected": 0.125,
        "stop_at": 0.75,
    }
    assert refusal(config, usage, "provider", "provider/default", 1.0) is None
    assert refusal(config, usage, "provider", model, None) is None
    assert refusal(config, usage, "unsubscribed", model, 10.0) is None
    assert (
        refusal({"subscriptions": {"provider": {"stop_at": 0.75}}}, usage, "provider", model, 10.0)
        is None
    )
    sub["stop_at"] = None
    assert refusal(config, usage, "provider", model, 10.0) is None


def test_refusal_at_decimal_boundary() -> None:
    config = {
        "subscriptions": {
            "provider": {
                "monthly_limit_usd": {"id": 20},
                "window_share": {"5h": 0.5},
                "stop_at": 0.8,
            }
        }
    }
    usage = {"provider": {"5h": {"fraction": 0.7, "resets_at": 800}}}
    assert refusal(config, usage, "provider", "provider/id", 0.9999999999999999) is None
    assert refusal(config, usage, "provider", "provider/id", 1.0) == {
        "reason": "usage:provider:5h",
        "until": 800,
        "fraction": 0.7,
        "projected": 0.1,
        "stop_at": 0.8,
    }


def test_notes_for() -> None:
    config = {
        "subscriptions": {
            "live": {"stop_at": 0.5},
            "priced": {"default_monthly_limit_usd": 20, "stop_at": 0.9, "warn_at": None},
            "no-stop": {"default_monthly_limit_usd": 20},
        }
    }
    usage = {
        "live": {"week": {"fraction": 0.85, "resets_at": 0, "warn_at": 0.99}},
        "priced": {"5h": {"fraction": 1.0, "warn_at": 0.8}},
        "outsider": {"5h": {"fraction": 1.0, "warn_at": 0.8}},
    }
    assert notes_for(config, usage, "live", unpriced_model="live/id") == (
        ["live has no stop_at: this job is not capped by subscription usage"],
        ["live week usage 85% (warn at 80%), resets Thu 00:00 UTC"],
    )
    assert usage["live"]["week"]["warn_at"] == 0.99
    assert notes_for(config, usage, "no-stop") == (
        ["no-stop has no stop_at: this job is not capped by subscription usage"],
        [],
    )
    assert notes_for(config, usage, "priced", unpriced_model="priced/id:low") == (
        ["stop_at not checked: no price for priced/id:low in pi's models store"],
        [],
    )
    assert notes_for(config, usage, "priced") == ([], [])
    assert notes_for(config, usage, "outsider", unpriced_model="outsider/id") == ([], [])


def test_batch_payload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db, "time", SimpleNamespace(time=lambda: 0.0))
    job = "batch-0000000a"
    model = "provider/id:high"
    frozen_estimate = {
        "items": 3,
        "input_tokens": 10,
        "output_tokens": 15,
        "cost_usd": 0.25,
        "price_basis": "pi models store: provider/id",
    }
    directory = batch_dir(tmp_path, job)
    directory.mkdir(parents=True)
    (directory / "results.jsonl").write_bytes(b"not a JSON object\n")
    with Ledger(default_db_path(tmp_path)) as ledger:
        ledger.create_batch_job(
            {
                "job_id": job,
                "priority": 1,
                "model": model,
                "provider": "provider",
                "items_total": 3,
                "concurrency": 2,
                "expect": "json",
                "max_calls": 7,
                "max_cost_usd": 0.5,
                "estimate": frozen_estimate,
                "options": {"max_output": 5},
            }
        )
        assert ledger.claim_batch_job(job, pid=2345)
        ledger.set_batch_items(job, 2, 1)
        ledger.record_batch_call(
            job, "a", model, tokens_in=3, tokens_out=5, cost_usd=0.125, ok=True
        )
        ledger.record_batch_call(
            job, "b", model, tokens_in=4, tokens_out=1, cost_usd=0.25, ok=False
        )
        assert batch_payload(ledger, tmp_path, job) == {
            "job_id": job,
            "status": "running",
            "model": model,
            "expect": "json",
            "concurrency": 2,
            "priority": "high",
            "items_total": 3,
            "items_done": 2,
            "items_failed": 1,
            "calls": 2,
            "tokens_in": 7,
            "tokens_out": 6,
            "cost_usd": 0.375,
            "estimate": frozen_estimate,
            "max_calls": 7,
            "max_cost_usd": 0.5,
            "pause_reason": None,
            "pause_kind": None,
            "error": None,
            "queued_at": "1970-01-01T00:00:00+00:00",
            "started_at": "1970-01-01T00:00:00+00:00",
            "ended_at": None,
            "items_path": str(directory / "items.jsonl"),
            "results_path": str(directory / "results.jsonl"),
        }
        with pytest.raises(UnknownBatchJob, match="batch-0000000b"):
            batch_payload(ledger, tmp_path, "batch-0000000b")
