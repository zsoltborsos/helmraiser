import asyncio
import fcntl
import json
import re
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from helmraiser.cli import app, batch_commands
from helmraiser.ledger.db import Ledger, default_db_path
from helmraiser.loop import batch_run
from helmraiser.loop.batch import batch_dir
from helmraiser.loop.batch_run import BATCH_OUTCOME_KEYS
from helmraiser.pi.protocol import Usage
from tests.ledger.test_db import make_v12_ledger
from tests.mocks.scripted_pi_adapter import PiScript, ScriptedPiAdapter

runner = CliRunner()


def batch_args(data_dir, command, *args, as_json=True):
    return ["batch", command, "--data-dir", str(data_dir), *(["--json"] if as_json else []), *args]


def one_object(result, exit_code):
    assert result.exit_code == exit_code, result.output
    assert len(result.stdout.splitlines()) == 1, result.output
    return json.loads(result.stdout)


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi-agent"))
    return tmp_path / "data"


def submit(data_dir, *args):
    items = data_dir.parent / "input.jsonl"
    items.write_text(
        '{"id":"a","prompt":"first item"}\n{"id":"b","prompt":"second item"}\n',
        encoding="utf-8",
    )
    result = runner.invoke(
        app, batch_args(data_dir, "submit", str(items), "--model", "example/judge:low", *args)
    )
    return one_object(result, 0)["job_id"]


def test_batch_run_json_from_module(data_dir, fake_pi):
    system = data_dir.parent / "system.txt"
    system.write_bytes(b"Only answer the question.\r\n")
    job = submit(data_dir, "--system-file", str(system), "--concurrency", "1")
    system.unlink()
    fake_pi.write_script(
        {
            "prompts": {
                "first item": {"text": "answer A", "cost": 0.25, "response_model": "served"},
                "second item": {"text": "answer B", "cost": 0.5, "thinking_level": "medium"},
            }
        }
    )
    result = subprocess.run(
        [sys.executable, "-m", "helmraiser", *batch_args(data_dir, "run", job)],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(result.stdout.splitlines()) == 1
    payload = json.loads(result.stdout)
    assert payload.keys() == BATCH_OUTCOME_KEYS
    assert payload == {
        "job_id": job,
        "outcome": "done",
        "items_done": 2,
        "items_failed": 0,
        "cost_usd": 0.75,
        "results_path": str(batch_dir(data_dir, job) / "results.jsonl"),
    }
    rows = [json.loads(line) for line in Path(payload["results_path"]).read_text().splitlines()]
    assert [(row["id"], row["raw_text"]) for row in rows] == [("a", "answer A"), ("b", "answer B")]
    assert rows[0]["response_model"] == "served" and rows[1]["thinking"] == "medium"
    calls = fake_pi.calls()
    assert [call["prompt"] for call in calls] == ["first item", "second item"]
    for call in calls:
        argv = call["argv"]
        assert argv[argv.index("--mode") + 1] == "json"
        assert {"--no-session", "--no-tools", "--no-skills", "--no-context-files"} <= set(argv)
        assert "--session-id" not in argv and "--append-system-prompt" not in argv
        assert call["session_id"] is None
        system_path = Path(argv[argv.index("--system-prompt") + 1])
        assert system_path == Path(call["cwd"]).parent / "run" / "system.md"
        assert not system_path.exists()

    assert set(one_object(runner.invoke(app, batch_args(data_dir, "run", job)), 5)) == {"error"}
    assert fake_pi.calls() == calls


@pytest.mark.parametrize("flag", [True, False])
def test_batch_run_passes_no_caps(data_dir, monkeypatch, flag):
    job = submit(data_dir)
    adapter = ScriptedPiAdapter()
    monkeypatch.setattr(batch_commands, "get_batch_adapter", lambda _config: adapter)
    run_job = batch_run.run_job
    forwarded = []

    async def observe_run_job(*args, **kwargs):
        forwarded.append(kwargs["no_caps"])
        return await run_job(*args, **kwargs)

    monkeypatch.setattr(batch_run, "run_job", observe_run_job)
    args = ["--no-caps"] if flag else []
    outcome = one_object(runner.invoke(app, batch_args(data_dir, "run", job, *args)), 0)

    (no_caps,) = forwarded
    assert no_caps is flag
    assert outcome.keys() == BATCH_OUTCOME_KEYS
    assert outcome["job_id"] == job and outcome["outcome"] == "done"
    assert outcome["items_done"] == 2 and outcome["items_failed"] == 0
    assert [req.prompt for req in adapter.calls] == ["first item", "second item"]


@pytest.mark.parametrize("file_like", [True, False], ids=["leading-at", "nul"])
def test_batch_run_passes_special_prompt_literally(data_dir, fake_pi, file_like):
    if file_like:
        host_file = data_dir.parent / "not-a-prompt.txt"
        host_file.write_text("not the submitted prompt", encoding="utf-8")
        prompt = f"@{host_file}"
    else:
        prompt = "prompt with a \x00 in it"
    items = data_dir.parent / "input.jsonl"
    items.write_text(json.dumps({"id": "a", "prompt": prompt}) + "\n", encoding="utf-8")
    submitted = runner.invoke(
        app, batch_args(data_dir, "submit", str(items), "--model", "example/judge:low")
    )
    job = one_object(submitted, 0)["job_id"]

    result = runner.invoke(app, batch_args(data_dir, "run", job))
    payload = one_object(result, 0)
    assert payload["outcome"] == "done"
    assert payload["items_failed"] == 0
    (call,) = fake_pi.calls()
    assert call["prompt"] == prompt


def test_batch_run_unknown(data_dir, fake_pi):
    result = runner.invoke(app, batch_args(data_dir, "run", "batch-00000000"))
    assert one_object(result, 4) == {"error": "unknown batch job: batch-00000000"}
    assert not default_db_path(data_dir).exists()
    submit(data_dir)
    result = runner.invoke(app, batch_args(data_dir, "run", "../wrong"))
    assert one_object(result, 4) == {"error": "unknown batch job: ../wrong"}
    assert fake_pi.calls() == []


def test_batch_run_upgrade_pending(data_dir, fake_pi):
    data_dir.mkdir()
    make_v12_ledger(default_db_path(data_dir), run_status="running")
    result = runner.invoke(app, batch_args(data_dir, "run", "batch-00000000"))
    assert one_object(result, 2)["error"].startswith("upgrade_pending:")
    assert fake_pi.calls() == []


def test_batch_run_lock_blocks_claim_while_draining(data_dir, fake_pi):
    job = submit(data_dir)
    lock_path = data_dir / f".{job}.run.lock"
    with lock_path.open("ab") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = runner.invoke(app, batch_args(data_dir, "run", job))
        assert "active invocation" in one_object(result, 5)["error"]
        with Ledger(default_db_path(data_dir)) as ledger:
            assert ledger.get_batch_job(job)["status"] == "queued"
        assert fake_pi.calls() == []
    result = runner.invoke(app, batch_args(data_dir, "run", job))
    assert one_object(result, 0)["outcome"] == "done"
    assert len(fake_pi.calls()) == 2
    assert lock_path.exists()


def test_batch_run_checks_claim_result(data_dir, monkeypatch, fake_pi):
    job = submit(data_dir)
    monkeypatch.setattr(Ledger, "claim_batch_job", lambda *args: False)
    result = runner.invoke(app, batch_args(data_dir, "run", job))
    assert "could not claim" in one_object(result, 5)["error"]
    assert fake_pi.calls() == []


@pytest.mark.parametrize("owner_cancels", [False, True])
def test_batch_run_interrupt_during_executor_startup(data_dir, monkeypatch, fake_pi, owner_cancels):
    job = submit(data_dir)

    def interrupt_startup(coro):
        with Ledger(default_db_path(data_dir)) as ledger:
            assert ledger.get_batch_job(job)["status"] == "running"
            if owner_cancels:
                assert ledger.move_batch_job(job, "cancelled", from_=["running"])
        raise KeyboardInterrupt

    monkeypatch.setattr(batch_commands.asyncio, "run", interrupt_startup)
    with pytest.raises(KeyboardInterrupt):
        batch_commands.batch_run(job, as_json=False, data_dir=data_dir)

    assert fake_pi.calls() == []
    assert not (batch_dir(data_dir, job) / "results.jsonl").exists()
    with Ledger(default_db_path(data_dir)) as ledger:
        stored = ledger.get_batch_job(job)
        if owner_cancels:
            assert stored["status"] == "cancelled" and stored["pause_reason"] is None
        else:
            assert stored["status"] == "paused" and stored["pause_reason"] == "interrupted"


def test_batch_run_config_error_does_not_claim(data_dir, monkeypatch, fake_pi):
    job = submit(data_dir)

    def invalid_config():
        raise ValueError("bad config")

    monkeypatch.setattr(batch_commands, "load_config", invalid_config)
    result = runner.invoke(app, batch_args(data_dir, "run", job))
    assert one_object(result, 1) == {"error": "bad config"}
    with Ledger(default_db_path(data_dir)) as ledger:
        assert ledger.get_batch_job(job)["status"] == "queued"
    assert fake_pi.calls() == []


def test_batch_run_keeps_original_ledger_diagnostic(data_dir, monkeypatch, fake_pi):
    job = submit(data_dir)
    transitions = []

    def fail_record(self, *args, **kwargs):
        raise sqlite3.OperationalError("cannot record call")

    def fail_move(self, job_id, status, *, from_, error):
        transitions.append((job_id, status, from_, error))
        raise sqlite3.OperationalError("cannot persist status")

    monkeypatch.setattr(Ledger, "record_batch_call", fail_record)
    monkeypatch.setattr(Ledger, "move_batch_job", fail_move)
    result = runner.invoke(app, batch_args(data_dir, "run", job))
    assert one_object(result, 1) == {"error": "cannot record call"}
    [(job_id, status, sources, detail)] = transitions
    assert (job_id, status, list(sources)) == (job, "failed", ["running"])
    assert "cannot record call" in detail


def test_batch_run_reports_result_write_error_after_quota_pause(data_dir, monkeypatch):
    job = submit(data_dir, "--concurrency", "2")
    results_path = batch_dir(data_dir, job) / "results.jsonl"
    sibling_started = asyncio.Event()
    quota_paused = asyncio.Event()
    move = Ledger.move_batch_job
    open_path = Path.open

    class GatedAdapter(ScriptedPiAdapter):
        async def run(self, req, on_event, run_id):
            if req.prompt == "first item":
                await asyncio.wait_for(sibling_started.wait(), 5)
            else:
                sibling_started.set()
                await asyncio.wait_for(quota_paused.wait(), 5)
            return await super().run(req, on_event, run_id)

    adapter = GatedAdapter(
        prompts={
            "first item": PiScript(
                ok=False, error_kind="quota", error_message="usage limit reached"
            ),
            "second item": PiScript(usage=Usage(1, 2, 0.25)),
        }
    )

    def signal_quota_pause(self, job_id, status, **kwargs):
        moved = move(self, job_id, status, **kwargs)
        if moved and kwargs.get("pause_kind") == "quota":
            quota_paused.set()
        return moved

    @contextmanager
    def broken_output(path):
        with open_path(path, "a+b") as stream:
            output = MagicMock(wraps=stream)
            output.__iter__.side_effect = lambda: iter(stream)
            output.write.side_effect = OSError("cannot append result row")
            yield output

    def open_results(path, mode="r", *args, **kwargs):
        if path == results_path and mode == "a+b":
            return broken_output(path)
        return open_path(path, mode, *args, **kwargs)

    monkeypatch.setattr(batch_commands, "get_batch_adapter", lambda _config: adapter)
    monkeypatch.setattr(Ledger, "move_batch_job", signal_quota_pause)
    monkeypatch.setattr(Path, "open", open_results)

    result = runner.invoke(app, batch_args(data_dir, "run", job))

    assert one_object(result, 1) == {"error": "cannot append result row"}
    assert [req.prompt for req in adapter.calls] == ["first item", "second item"]
    assert results_path.read_bytes() == b""
    with Ledger(default_db_path(data_dir)) as ledger:
        stored = ledger.get_batch_job(job)
        assert stored["status"] == "paused" and stored["pause_kind"] == "quota"
        assert stored["pause_reason"] == "quota:example" and stored["error"] is None
        assert stored["items_done"] == 0
        progress = ledger.batch_progress(job)
        assert progress["calls"] == 2 and progress["cost_usd"] == 0.25


def test_raising_adapter_settles_claim_and_reports_error(data_dir, monkeypatch):
    job = submit(data_dir, "--concurrency", "1")
    adapter = ScriptedPiAdapter({"batch": PiScript(side_effect=RuntimeError("adapter stopped"))})
    monkeypatch.setattr(batch_commands, "get_batch_adapter", lambda config: adapter)

    result = runner.invoke(app, batch_args(data_dir, "run", job))

    with Ledger(default_db_path(data_dir)) as ledger:
        stored = ledger.get_batch_job(job)
        assert stored["status"] == "failed"
        assert "adapter stopped" in stored["error"]
        assert ledger.batch_progress(job)["calls"] == 0
    assert "adapter stopped" in one_object(result, 1)["error"]
    assert [req.prompt for req in adapter.calls] == ["first item"]


def test_batch_run_missing_snapshot(data_dir, fake_pi):
    job = submit(data_dir)
    (batch_dir(data_dir, job) / "items.jsonl").unlink()
    result = runner.invoke(app, batch_args(data_dir, "run", job))
    payload = one_object(result, 1)
    assert payload.keys() == BATCH_OUTCOME_KEYS
    assert payload["outcome"] == "failed"
    assert payload["items_done"] == 0
    assert fake_pi.calls() == []


def test_batch_run_human_output_includes_prior_rows(data_dir, fake_pi):
    job = submit(data_dir)
    path = batch_dir(data_dir, job) / "results.jsonl"
    path.write_text('{"id":"a","cost":0.25,"latency_ms":12}\n', encoding="utf-8")
    fake_pi.write_script({"prompts": {"second item": {"cost": 0.5}}})
    result = runner.invoke(app, batch_args(data_dir, "run", job, as_json=False))
    assert result.exit_code == 0, result.output
    first, second, summary = result.stdout.splitlines()
    assert first == "done a $0.250000 12 ms"
    assert re.fullmatch(r"done b \$0\.500000 \d+ ms", second)
    assert summary == f"{job} done: 2 items done, 0 failed, $0.500000"
    assert [call["prompt"] for call in fake_pi.calls()] == ["second item"]


def test_batch_run_escapes_control_characters_in_display_only(data_dir, fake_pi):
    item_id = "first\nsecond\r\x1b[2J\x85\u2028"
    items = data_dir.parent / "input.jsonl"
    items.write_text(json.dumps({"id": item_id, "prompt": "judge"}) + "\n", encoding="utf-8")
    submitted = runner.invoke(app, batch_args(data_dir, "submit", str(items), "--model", "p/m"))
    job = one_object(submitted, 0)["job_id"]

    result = runner.invoke(app, batch_args(data_dir, "run", job, as_json=False))

    assert result.exit_code == 0, result.output
    line, summary = result.stdout.splitlines()
    assert line.startswith(f"done {item_id!r} $")
    assert summary.startswith(f"{job} done: 1 items done, 0 failed,")
    assert json.loads((batch_dir(data_dir, job) / "results.jsonl").read_bytes())["id"] == item_id


def test_batch_run_human_output_when_results_unreadable(data_dir, fake_pi):
    job = submit(data_dir)
    (batch_dir(data_dir, job) / "results.jsonl").mkdir()
    result = runner.invoke(app, batch_args(data_dir, "run", job, as_json=False))
    assert result.exit_code == 1, result.output
    assert f"{job} failed: 0 items done, 0 failed, $0.000000" in result.stdout
    assert "Error:" in result.stdout and "results.jsonl" in result.stdout
    assert fake_pi.calls() == []


def test_batch_run_human_output_skips_unrenderable_rows_on_failure(data_dir, fake_pi):
    job = submit(data_dir)
    path = batch_dir(data_dir, job) / "results.jsonl"
    path.write_text('{"id":"a","cost":0.25,"latency_ms":12}\n{"cost":1}\n', encoding="utf-8")

    result = runner.invoke(app, batch_args(data_dir, "run", job, as_json=False))

    assert result.exit_code == 1, result.output
    row, summary, diagnostic = result.stdout.splitlines()
    assert row == "done a $0.250000 12 ms"
    assert summary.startswith(f"{job} failed:")
    assert diagnostic == f"Error: {path}: line 2: expected a result with a snapshot item ID"
    assert fake_pi.calls() == []
