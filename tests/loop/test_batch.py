import json
from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path

import pytest

from helmraiser.loop.batch import (
    JOB_ID_PATTERN,
    BatchInputError,
    batch_dir,
    estimate,
    model_prices,
    new_job_id,
    pi_agent_dir,
    read_items,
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
