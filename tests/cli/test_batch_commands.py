"""Batch commands manage snapshots and ledger rows, without calling a model."""

import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest
from typer import Exit
from typer.testing import CliRunner, Result

from helmraiser.cli import app, batch_commands, caps_commands
from helmraiser.ledger import db
from helmraiser.ledger.db import Ledger, default_db_path
from helmraiser.loop import spend
from helmraiser.pi.adapter import PiJsonAdapter
from tests.conftest import configured_test_config
from tests.ledger.test_db import make_v12_ledger
from tests.mocks.scripted_pi_adapter import ScriptedPiAdapter

runner = CliRunner()


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "data"


@pytest.fixture(autouse=True)
def agent_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "pi-agent"
    directory.mkdir()
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(directory))
    return directory


@pytest.fixture(autouse=True)
def forbid_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(*args, **kwargs):
        pytest.fail("a batch management command constructed a model adapter")

    monkeypatch.setattr(PiJsonAdapter, "__init__", unexpected)


def invoke(data_dir: Path, command: str, *args: str, as_json: bool = True) -> Result:
    flags = ["--json"] if as_json else []
    return runner.invoke(app, ["batch", command, "--data-dir", str(data_dir), *flags, *args])


def seed_job(ledger: Ledger, job_id: str, *, priority: int = 2) -> None:
    ledger.create_batch_job(
        {
            "job_id": job_id,
            "priority": priority,
            "model": "provider/id",
            "provider": "provider",
            "items_total": 1,
            "concurrency": 2,
            "estimate": {
                "items": 1,
                "input_tokens": 2,
                "output_tokens": 500,
                "cost_usd": None,
                "price_basis": None,
            },
            "options": {"max_output": 500},
        }
    )


def test_batch_status_missing_ledger(data_dir: Path) -> None:
    result = invoke(data_dir, "status")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"jobs": []}
    result = invoke(data_dir, "status", "batch-00000001")
    assert result.exit_code == 4, result.output
    assert json.loads(result.stdout) == {"error": "unknown batch job: batch-00000001"}
    assert not data_dir.exists()


def test_batch_status_exact_and_newest_first(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Ledger(default_db_path(data_dir)) as ledger:
        times = iter((10, 20, 20))
        monkeypatch.setattr(db, "time", SimpleNamespace(time=lambda: next(times)))
        seed_job(ledger, "batch-00000001", priority=0)
        seed_job(ledger, "batch-00000002", priority=1)
        seed_job(ledger, "batch-00000003", priority=3)
    result = invoke(data_dir, "status")
    assert result.exit_code == 0, result.output
    jobs = json.loads(result.stdout)["jobs"]
    assert [job["job_id"] for job in jobs] == ["batch-00000003", "batch-00000002", "batch-00000001"]
    assert [job["priority"] for job in jobs] == ["low", "high", "critical"]
    exact = invoke(data_dir, "status", "batch-00000002")
    assert exact.exit_code == 0, exact.output
    assert json.loads(exact.stdout) == jobs[1]
    for unknown in ("batch-0000000", "../batch-00000002", "batch-00000004"):
        result = invoke(data_dir, "status", unknown)
        assert result.exit_code == 4, result.output
        assert json.loads(result.stdout) == {"error": f"unknown batch job: {unknown}"}


def test_batch_status_reports_ledger_failure(data_dir: Path) -> None:
    data_dir.mkdir()
    default_db_path(data_dir).write_bytes(b"not a database" * 100)
    result = invoke(data_dir, "status")
    assert result.exit_code == 1, result.output
    assert set(json.loads(result.stdout)) == {"error"}


def test_batch_status_help(data_dir: Path) -> None:
    result = runner.invoke(app, ["batch", "status", "--help"], env={"COLUMNS": "120"})
    assert result.exit_code == 0, result.output
    output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert "--json" in output
    assert "--data-dir" in output
    assert not data_dir.exists()


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    value = configured_test_config()
    monkeypatch.setattr(batch_commands, "load_config", lambda: value)
    monkeypatch.setattr(caps_commands, "load_config", lambda: value)
    return value


@pytest.fixture(autouse=True)
def live_usage(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    value: dict[str, Any] = {}
    monkeypatch.setattr(spend, "live_for", lambda *args, **kwargs: value)
    return value


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "input.jsonl"
    path.write_bytes(b' { "id": "a", "prompt": "go" }')
    return path


def write_prices(agent_dir: Path, *, input_rate: float, output_rate: float) -> None:
    price = {"input": input_rate, "output": output_rate}
    store = {"provider": {"models": [{"id": "id", "cost": price}]}}
    (agent_dir / "models-store.json").write_text(json.dumps(store), encoding="utf-8")


def test_batch_submit_and_status(
    data_dir: Path, source: Path, agent_dir: Path, config: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = source.parent
    monkeypatch.setenv("HOME", str(home))
    write_prices(agent_dir, input_rate=2, output_rate=6)
    content = b' { "id": "a", "prompt": "go" }\r\n\n{"id":"b","prompt":"abcd","system":""}'
    source.write_bytes(content)
    system = home / "system.txt"
    system.write_bytes(b"sys\r\n")
    result = invoke(
        data_dir,
        "submit",
        str(source),
        "--model",
        "provider/id:high",
        "--expect",
        "json",
        "--system-file",
        str(system),
        "--max-output",
        "3",
        "--concurrency",
        "4",
        "--max-calls",
        "0",
        "--max-cost",
        "0",
        "--out",
        "~/output/results.jsonl",
        "--priority",
        "low",
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["status"] == "queued"
    assert payload["model"] == "provider/id:high"
    assert payload["expect"] == "json"
    assert payload["priority"] == "low"
    assert payload["concurrency"] == 4
    assert payload["max_calls"] == payload["max_cost_usd"] == 0
    assert payload["items_total"] == 2
    assert payload["items_done"] == payload["items_failed"] == payload["calls"] == 0
    assert payload["estimate"] == {
        "items": 2,
        "input_tokens": 3,
        "output_tokens": 6,
        "cost_usd": pytest.approx(42e-6),
        "price_basis": "pi models store: provider/id",
    }
    assert payload.pop("notes") == []
    assert payload.pop("warnings") == []
    source.write_bytes(b"edited")
    system.write_bytes(b"edited")
    write_prices(agent_dir, input_rate=10, output_rate=20)
    path = Path(payload["items_path"])
    assert path.read_bytes() == content.replace(b"\r\n\n", b"\r\n")
    assert path.with_name("system.txt").read_bytes() == b"sys\r\n"
    assert not Path(payload["results_path"]).exists()
    assert not (home / "output").exists()
    with Ledger(default_db_path(data_dir), read_only=True) as ledger:
        job = ledger.get_batch_job(payload["job_id"])
        assert job is not None
        assert job["provider"] == "provider"
        assert job["options"] == {"max_output": 3, "out": str(home / "output" / "results.jsonl")}
    status = invoke(data_dir, "status", payload["job_id"])
    assert status.exit_code == 0, status.output
    assert json.loads(status.stdout) == payload


def assert_no_jobs(data_dir: Path) -> None:
    assert json.loads(invoke(data_dir, "status").stdout) == {"jobs": []}
    batches = data_dir / "batches"
    assert not batches.exists() or not list(batches.iterdir())


def test_batch_submit_rejects_unrepresentable_metadata(data_dir: Path, source: Path) -> None:
    source.write_bytes(b'\n{"id":"a","prompt":"go","metadata":{"scores":[1e400]}}\n')
    result = invoke(data_dir, "submit", str(source), "--model", "provider/id")
    assert result.exit_code == 2, result.output
    error = json.loads(result.stdout)["error"]
    assert "line 2:" in error and "1e400" in error
    assert_no_jobs(data_dir)


@pytest.mark.parametrize("field", ["id", "prompt", "system"])
def test_batch_submit_rejects_non_utf8_item_text(data_dir: Path, source: Path, field: str) -> None:
    item = {"id": "a", "prompt": "go", field: "\ud800"}
    source.write_text("\n" + json.dumps(item) + "\n", encoding="utf-8")

    result = invoke(data_dir, "submit", str(source), "--model", "provider/id")

    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout) == {"error": f"line 2: {field} must be valid UTF-8"}
    assert_no_jobs(data_dir)


def test_batch_submit_reports_input_errors(data_dir: Path, source: Path, config: dict) -> None:
    source.write_bytes(b'{broken\n\n{"id":"","prompt":false,"prompts":"wrong key"}\n')
    result = invoke(data_dir, "submit", str(source), "--model", "provider/id")
    assert result.exit_code == 2, result.output
    error = json.loads(result.stdout)["error"].splitlines()
    assert error[0].startswith("line 1: invalid JSON:")
    assert error[1:] == [
        "line 3: id must be a non-blank string",
        "line 3: prompt must be a non-blank string",
        "line 3: unknown key 'prompts'",
    ]
    assert_no_jobs(data_dir)
    for items, options in (
        (source.with_name("absent"), []),
        (source, ["--system-file", "missing"]),
    ):
        source.write_bytes(b'{"id":"a","prompt":"go"}')
        result = invoke(data_dir, "submit", str(items), "--model", "provider/id", *options)
        assert result.exit_code == 2, result.output
        assert set(json.loads(result.stdout)) == {"error"}
        assert_no_jobs(data_dir)


@pytest.mark.parametrize(
    "options, text",
    [
        ([], "--model"),
        (["--model", "profile"], "provider/id"),
        (["--model", "provider/"], "provider/id"),
        (["--model", "/id"], "provider/id"),
        (["--model", "provider/id:"], "provider/id"),
        (["--model", "provider/i d"], "provider/id"),
        (["--model", "provider/id", "--expect", "xml"], "--expect"),
        (["--model", "provider/id", "--priority", "urgent"], "--priority"),
        (["--model", "provider/id", "--max-output", "0"], "--max-output"),
        (["--model", "provider/id", "--concurrency", "0"], "--concurrency"),
        (["--model", "provider/id", "--concurrency", "5"], "between 1 and 4"),
        (["--model", "provider/id", "--concurrency", "bad"], "--concurrency"),
        (["--model", "provider/id", "--max-calls", "-1"], "--max-calls"),
        (["--model", "provider/id", "--max-cost", "nan"], "--max-cost"),
        (["--model", "provider/id", "--max-cost", "inf"], "--max-cost"),
        (["--model", "provider/id", "--max-cost", "-0.1"], "--max-cost"),
        (["--model", "provider/id", "--unknown"], "--unknown"),
    ],
)
def test_batch_submit_invalid_option(
    data_dir: Path, source: Path, config: dict, options, text
) -> None:
    result = invoke(data_dir, "submit", str(source), *options)
    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    assert set(payload) == {"error"}
    assert text in payload["error"]
    assert_no_jobs(data_dir)


def test_batch_submit_json_after_terminator_is_not_a_flag(data_dir: Path) -> None:
    result = invoke(data_dir, "submit", "--", "--json", as_json=False)
    assert result.exit_code == 2, result.output
    assert result.stdout.startswith("Error: ")
    assert "--model" in result.stdout


def test_batch_submit_refusal_force_and_caps_off(
    data_dir: Path, source: Path, agent_dir: Path, config: dict, live_usage: dict
) -> None:
    write_prices(agent_dir, input_rate=500_000, output_rate=1000)
    config["subscriptions"] = {
        "provider": {
            "monthly_limit_usd": {"id": 8},
            "window_share": {"5h": 0.5},
            "stop_at": 0.75,
            "warn_at": 0.5,
        }
    }
    live_usage["provider"] = {"5h": {"fraction": 0.5, "resets_at": 1234}}
    args = (str(source), "--model", "provider/id", "--max-cost", "0.01")
    result = invoke(data_dir, "submit", *args)
    assert result.exit_code == 3, result.output
    payload = json.loads(result.stdout)
    assert set(payload) == {"error", "block"}
    assert "--force" in payload["error"]
    assert payload["block"] == {
        "reason": "usage:provider:5h",
        "until": 1234.0,
        "fraction": 0.5,
        "projected": 0.25,
        "stop_at": 0.75,
    }
    assert_no_jobs(data_dir)
    forced = invoke(data_dir, "submit", *args, "--force")
    assert forced.exit_code == 0, forced.output
    forced_job = json.loads(forced.stdout)
    assert forced_job["estimate"]["cost_usd"] == 1.0
    assert forced_job["concurrency"] == 2
    assert forced_job["notes"] == []
    assert forced_job["warnings"] == ["provider 5h usage 50% (warn at 50%), resets Thu 00:20 UTC"]
    caps = runner.invoke(app, ["caps", "off", "--json", "--data-dir", str(data_dir)])
    assert caps.exit_code == 0, caps.output
    assert json.loads(caps.stdout)["enforced"] is False
    normal = invoke(data_dir, "submit", *args)
    assert normal.exit_code == 0, normal.output
    normal_job = json.loads(normal.stdout)
    assert normal_job["warnings"] == forced_job["warnings"]
    with Ledger(default_db_path(data_dir), read_only=True) as ledger:
        jobs = {job["job_id"]: job for job in ledger.list_batch_jobs()}
        assert len(jobs) == 2
        assert jobs[forced_job["job_id"]]["options"] == {"max_output": 500, "forced": True}
        assert jobs[normal_job["job_id"]]["options"] == {"max_output": 500}


def test_batch_submit_note_for_live_only_stop_at(
    data_dir: Path, source: Path, config: dict, live_usage: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    config["subscriptions"] = {"provider": {"stop_at": 0.75}}
    live_usage["provider"] = {"5h": {"fraction": 1.0, "resets_at": 1234}}
    result = invoke(data_dir, "submit", str(source), "--model", "provider/id")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["notes"] == [
        "provider is live-only: no submit-time cost projection; stop_at applies at runtime when caps are on"
    ]
    assert payload["warnings"] == ["provider 5h usage 100% (warn at 80%), resets Thu 00:20 UTC"]

    adapter = ScriptedPiAdapter()
    monkeypatch.setattr(batch_commands, "get_batch_adapter", lambda _config: adapter)
    run = invoke(data_dir, "run", payload["job_id"])
    assert run.exit_code == 0, run.output
    assert json.loads(run.stdout)["outcome"] == "paused"
    assert adapter.calls == []


def test_batch_submit_refuses_at_summed_decimal_cost(
    data_dir: Path, source: Path, agent_dir: Path, config: dict, live_usage: dict
) -> None:
    source.write_text("".join(json.dumps({"id": str(i), "prompt": "go"}) + "\n" for i in range(10)))
    write_prices(agent_dir, input_rate=0, output_rate=200)  # 500 output tokens: $0.10 per item.
    config["subscriptions"] = {
        "provider": {"default_monthly_limit_usd": 8, "window_share": {"5h": 0.5}, "stop_at": 0.8}
    }
    live_usage["provider"] = {"5h": {"fraction": 0.55, "resets_at": 1234}}
    result = invoke(data_dir, "submit", str(source), "--model", "provider/id")
    assert result.exit_code == 3, result.output
    assert json.loads(result.stdout)["block"] == {
        "reason": "usage:provider:5h",
        "until": 1234.0,
        "fraction": 0.55,
        "projected": 0.25,
        "stop_at": 0.8,
    }
    assert_no_jobs(data_dir)


def test_batch_submit_unpriced(
    data_dir: Path, source: Path, config: dict, live_usage: dict
) -> None:
    config["subscriptions"] = {"provider": {"default_monthly_limit_usd": 8, "stop_at": 0.75}}
    live_usage["provider"] = {"5h": {"fraction": 1.0}}
    result = invoke(data_dir, "submit", str(source), "--model", "provider/unknown:low")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["estimate"] == {
        "items": 1,
        "input_tokens": 1,
        "output_tokens": 500,
        "cost_usd": None,
        "price_basis": None,
    }
    assert payload["notes"] == [
        "stop_at not checked: no price for provider/unknown:low in pi's models store"
    ]
    assert not Path(payload["items_path"]).with_name("system.txt").exists()


def test_batch_submit_rejects_nonfinite_estimate(
    data_dir: Path, source: Path, agent_dir: Path, config: dict
) -> None:
    write_prices(agent_dir, input_rate=1, output_rate=1e308)
    result = invoke(data_dir, "submit", str(source), "--model", "provider/id")
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout) == {"error": "estimated batch cost is not finite"}
    assert_no_jobs(data_dir)
    assert not (data_dir / "batches").exists()


@pytest.mark.parametrize("limit, share", [(0, 0.5), (10, 0)])
@pytest.mark.parametrize("prior_spend", [False, True])
def test_batch_submit_invalid_usage_allowance(
    data_dir: Path,
    source: Path,
    agent_dir: Path,
    config: dict,
    monkeypatch: pytest.MonkeyPatch,
    limit: int,
    share: float,
    prior_spend: bool,
) -> None:
    write_prices(agent_dir, input_rate=1, output_rate=2)
    config["subscriptions"] = {
        "provider": {
            "monthly_limit_usd": {"id": limit},
            "window_share": {"5h": share},
            "stop_at": 0.8,
        }
    }
    if prior_spend:
        now = 1_800_000_040.0
        monkeypatch.setattr(batch_commands, "time", SimpleNamespace(time=lambda: now))
        monkeypatch.setattr(spend, "cost_entries", lambda *args: [(now, "provider/id", 1.0)])
    result = invoke(data_dir, "submit", str(source), "--model", "provider/id")
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert set(payload) == {"error"}
    if prior_spend:
        assert "invalid subscription allowance" in payload["error"]
    else:
        assert "subscription provider" in payload["error"]
    assert_no_jobs(data_dir)


@pytest.mark.parametrize(
    "subscriptions",
    [
        ["provider"],
        {"provider": {"default_monthly_limit_usd": 10, "window_share": [0.5]}},
        {"provider": {"default_monthly_limit_usd": 10, "warn_at": {}}},
    ],
)
def test_batch_submit_malformed_subscription_config(
    data_dir: Path, source: Path, config: dict, subscriptions
) -> None:
    config["subscriptions"] = subscriptions
    result = invoke(data_dir, "submit", str(source), "--model", "provider/id")
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert set(payload) == {"error"}
    assert "subscription" in payload["error"]
    assert_no_jobs(data_dir)


def test_batch_submit_cleans_up_failed_insert(
    data_dir: Path, source: Path, config: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_insert(self, job):
        assert (data_dir / "batches" / job["job_id"] / "items.jsonl").is_file()
        raise sqlite3.OperationalError("insert failed")

    monkeypatch.setattr(Ledger, "create_batch_job", fail_insert)
    result = invoke(data_dir, "submit", str(source), "--model", "provider/id")
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout) == {"error": "insert failed"}
    assert_no_jobs(data_dir)


def test_batch_submit_upgrade_pending(data_dir: Path, source: Path, config: dict) -> None:
    data_dir.mkdir()
    path = default_db_path(data_dir)
    make_v12_ledger(path, run_status="running")
    for command, args in (("submit", (str(source), "--model", "provider/id")), ("status", ())):
        result = invoke(data_dir, command, *args)
        assert result.exit_code == 2, result.output
        assert json.loads(result.stdout)["error"].startswith("upgrade_pending: ledger upgrade")
    with Ledger(path, read_only=True) as ledger:
        assert ledger.schema_version == 12
    assert not (data_dir / "batches").exists()


def test_batch_lifecycle(data_dir: Path) -> None:
    job = "batch-00000001"
    with Ledger(default_db_path(data_dir)) as ledger:
        seed_job(ledger, job)
        assert ledger.set_batch_limits(job, max_calls=10, max_cost_usd=2)
    paused = invoke(data_dir, "pause", job)
    assert paused.exit_code == 0, paused.output
    first = json.loads(paused.stdout)
    assert first["status"] == "paused"
    assert first["pause_reason"] == first["pause_kind"] == "owner"
    assert first["started_at"] is None
    resumed = invoke(data_dir, "resume", job, "--max-calls", "20")
    assert resumed.exit_code == 0, resumed.output
    queued = json.loads(resumed.stdout)
    assert queued["status"] == "queued"
    assert queued["max_calls"] == 20
    assert queued["max_cost_usd"] == 2
    assert queued["pause_reason"] is queued["pause_kind"] is None
    with Ledger(default_db_path(data_dir)) as ledger:
        assert ledger.claim_batch_job(job, pid=2345)
    paused_running = invoke(data_dir, "pause", job)
    assert paused_running.exit_code == 0, paused_running.output
    running_payload = json.loads(paused_running.stdout)
    assert running_payload["status"] == "paused"
    assert running_payload["pause_reason"] == running_payload["pause_kind"] == "owner"
    assert running_payload["started_at"] is not None
    invalid = invoke(data_dir, "resume", job, "--max-calls", "25", "--max-cost", "nan")
    assert invalid.exit_code == 2, invalid.output
    assert "--max-cost" in json.loads(invalid.stdout)["error"]
    assert json.loads(invoke(data_dir, "status", job).stdout) == running_payload
    resumed = invoke(data_dir, "resume", job, "--max-calls", "0", "--max-cost", "0.5")
    assert resumed.exit_code == 0, resumed.output
    second = json.loads(resumed.stdout)
    assert second["status"] == "queued"
    assert second["max_calls"] == 0 and second["max_cost_usd"] == 0.5
    assert second["pause_reason"] is second["pause_kind"] is None
    cancelled = invoke(data_dir, "cancel", job)
    assert cancelled.exit_code == 0, cancelled.output
    final = json.loads(cancelled.stdout)
    assert final["status"] == "cancelled"
    assert final["started_at"] == running_payload["started_at"]
    assert final["ended_at"] is not None
    assert json.loads(invoke(data_dir, "status", job).stdout) == final
    assert not (data_dir / "batches").exists()


def test_competing_resumes_keep_winners_limits(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = "batch-00000001"
    with Ledger(default_db_path(data_dir)) as ledger:
        seed_job(ledger, job)
        assert ledger.move_batch_job(job, "paused", pause_kind="owner")

    first_checked, second_finished = Event(), Event()
    set_limits = Ledger.set_batch_limits

    def interleave(ledger, job_id, **limits):
        if limits["max_calls"] == 1:
            # Give the second resume a chance to finish after the first saw 'paused'.
            # With serialization it can't finish until the first releases the lock.
            first_checked.set()
            second_finished.wait(timeout=0.5)
        return set_limits(ledger, job_id, **limits)

    monkeypatch.setattr(Ledger, "set_batch_limits", interleave)

    def resume(limit):
        # CliRunner redirects process-wide stdio; call the command directly in threads.
        try:
            batch_commands.batch_resume(
                job, max_calls=limit, max_cost=limit, as_json=True, data_dir=data_dir
            )
        except Exit as exc:
            return exc.exit_code
        return 0

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(resume, 1)
        assert first_checked.wait(timeout=10)
        try:
            second_code = resume(2)
        finally:
            second_finished.set()
        codes = [first.result(), second_code]
    assert sorted(codes) == [0, 5]
    winner = codes.index(0) + 1
    status = json.loads(invoke(data_dir, "status", job).stdout)
    assert status["status"] == "queued"
    assert status["max_calls"] == status["max_cost_usd"] == winner


@pytest.mark.parametrize(
    "status, command, options",
    [
        ("queued", "resume", ("--max-calls", "3", "--max-cost", "1")),
        ("running", "resume", ("--max-calls", "3")),
        ("paused", "pause", ()),
        ("cancelled", "pause", ()),
        ("cancelled", "resume", ("--max-cost", "1")),
        ("cancelled", "cancel", ()),
        ("done", "cancel", ()),
        ("failed", "resume", ("--max-calls", "3")),
    ],
)
def test_batch_illegal_transition(
    data_dir: Path, status: str, command: str, options: tuple
) -> None:
    job = "batch-00000001"
    with Ledger(default_db_path(data_dir)) as ledger:
        seed_job(ledger, job)
        assert ledger.set_batch_limits(job, max_calls=10, max_cost_usd=2)
        if status in ("running", "done", "failed"):
            assert ledger.claim_batch_job(job, pid=2345)
        if status not in ("queued", "running"):
            assert ledger.move_batch_job(job, status, pause_kind="owner", pause_reason="owner")
        before = ledger.get_batch_job(job)
    result = invoke(data_dir, command, job, *options)
    assert result.exit_code == 5, result.output
    assert f"from {status}" in json.loads(result.stdout)["error"]
    with Ledger(default_db_path(data_dir), read_only=True) as ledger:
        assert ledger.get_batch_job(job) == before


@pytest.mark.parametrize("command", ["pause", "resume", "cancel"])
def test_batch_move_unknown_job(data_dir: Path, command: str) -> None:
    result = invoke(data_dir, command, "batch-00000001")
    assert result.exit_code == 4, result.output
    assert json.loads(result.stdout) == {"error": "unknown batch job: batch-00000001"}
    assert not data_dir.exists()
    with Ledger(default_db_path(data_dir)) as ledger:
        seed_job(ledger, "batch-00000002")
    result = invoke(data_dir, command, "batch-00000001")
    assert result.exit_code == 4, result.output


def test_batch_transition_reports_stale_source(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = "batch-00000001"
    with Ledger(default_db_path(data_dir)) as ledger:
        seed_job(ledger, job)
    move = Ledger.move_batch_job

    def claim_before_move(ledger: Ledger, job_id: str, to: str, **kwargs) -> bool:
        assert ledger.claim_batch_job(job_id, pid=2345)
        return move(ledger, job_id, to, **kwargs)

    monkeypatch.setattr(Ledger, "move_batch_job", claim_before_move)
    result = invoke(data_dir, "pause", job)
    assert result.exit_code == 5, result.output
    assert "status changed" in json.loads(result.stdout)["error"]
    assert json.loads(invoke(data_dir, "status", job).stdout)["status"] == "running"


def test_batch_results(data_dir: Path) -> None:
    job = "batch-00000001"
    with Ledger(default_db_path(data_dir)) as ledger:
        seed_job(ledger, job)
        ledger.set_batch_items(job, 7, 2)
    path = data_dir / "batches" / job / "results.jsonl"
    expected = {
        "job_id": job,
        "status": "queued",
        "results_path": str(path),
        "count": 0,
        "rows": [],
    }
    empty = invoke(data_dir, "results", job, as_json=False)
    assert empty.exit_code == 0, empty.output
    assert empty.stdout_bytes == b""
    assert json.loads(invoke(data_dir, "results", job).stdout) == expected
    assert not path.parent.exists()

    path.parent.mkdir(parents=True)
    content = ' {"id":"b", "text":"é"}\r\n\n\t{"id":"a","error":"bad"}'.encode()
    path.write_bytes(content)
    raw = invoke(data_dir, "results", job, as_json=False)
    assert raw.exit_code == 0, raw.output
    assert raw.stdout_bytes == content
    result = invoke(data_dir, "results", job)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        **expected,
        "count": 2,
        "rows": [{"id": "b", "text": "é"}, {"id": "a", "error": "bad"}],
    }
    assert json.loads(invoke(data_dir, "status", job).stdout)["items_done"] == 7
    unknown = invoke(data_dir, "results", "batch-00000002")
    assert unknown.exit_code == 4, unknown.output
    assert json.loads(unknown.stdout) == {"error": "unknown batch job: batch-00000002"}

    for malformed in (b"{bad", b"[]", b'{"text":"\xff"}', b'{"value":NaN}'):
        broken = b'{"id":"valid"}\n\n' + malformed
        path.write_bytes(broken)
        result = invoke(data_dir, "results", job)
        assert result.exit_code == 1, result.output
        assert set(json.loads(result.stdout)) == {"error"}
        assert invoke(data_dir, "results", job, as_json=False).stdout_bytes == broken
        assert path.read_bytes() == broken

    path.unlink()
    path.mkdir()
    result = invoke(data_dir, "results", job)
    assert result.exit_code == 1, result.output
    assert set(json.loads(result.stdout)) == {"error"}


def test_batch_group_help() -> None:
    result = runner.invoke(app, ["batch", "--help"], env={"COLUMNS": "120"})
    assert result.exit_code == 0, result.output
    output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    for command in ("submit", "status", "pause", "resume", "cancel", "results"):
        assert re.search(rf"\b{command}\b", output)
    assert re.search(r"\brun\b", output)
