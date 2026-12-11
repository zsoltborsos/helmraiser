"""Observe the snapshot directly after a CLI command, without polling to refresh it."""

import json
import os

import pytest
from typer.testing import CliRunner

from helmraiser.cli import app, monitor
from helmraiser.config import SUBSCRIPTION_TEMPLATES, save_config
from helmraiser.loop import status as status_module
from tests.cli.test_add_intake_queue import COMPLETE, use_adapter, write_task

runner = CliRunner()


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    path = tmp_path / "data"
    monkeypatch.setenv("HELMRAISER_DATA_DIR", str(path))
    return path


@pytest.fixture
def cli_env(tmp_path, monkeypatch, configured_config, data_dir):
    save_config(configured_config)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    return runtime / "helmraiser" / "status.json"


def invoke(*args, data_dir):
    return runner.invoke(app, [*args, "--data-dir", str(data_dir)])


def invoke_json(*args, data_dir):
    result = invoke(*args, "--json", data_dir=data_dir)
    assert result.exit_code == 0, result.output or repr(result.exception)
    return json.loads(result.output)


def read_status(path):
    return json.loads(path.read_bytes())


def file_state(path):
    return path.read_bytes(), path.stat().st_mtime_ns


def test_add_publishes_draft(cli_env, data_dir, tmp_project):
    task = write_task(tmp_project, COMPLETE)
    invoke_json("add", str(task), data_dir=data_dir)
    assert read_status(cli_env)["drafts"] == {str(tmp_project): 1}


@pytest.mark.parametrize("option", ["--yes", "--propose"])
def test_intake_publishes_task(cli_env, data_dir, tmp_project, monkeypatch, option):
    use_adapter(monkeypatch, None)
    task = write_task(tmp_project, COMPLETE)
    if option == "--yes":
        invoke_json("add", str(task), data_dir=data_dir)
    outcome = invoke_json("intake", str(task), option, data_dir=data_dir)
    snapshot = read_status(cli_env)
    if option == "--yes":
        assert snapshot["drafts"] == {}
        assert snapshot["queued_count"] == 1
        assert [row["task_id"] for row in snapshot["queue_next"]] == [outcome["task_id"]]
    else:
        assert snapshot["drafts"] == {str(tmp_project): 1}
        assert snapshot["queued_count"] == 0


def test_status_poll_does_not_rewrite(cli_env, data_dir, monkeypatch, configured_config):
    configured_config["subscriptions"] = {"openai-codex": SUBSCRIPTION_TEMPLATES["openai-codex"]}
    save_config(configured_config)
    week = 7 * 86400
    start = 1_791_158_400.0
    now = start + 0.46 * week
    live = {"openai-codex": {"week": {"fraction": 0.28, "resets_at": start + week}}}
    monkeypatch.setattr(monitor.time, "time", lambda: now)
    monkeypatch.setattr(status_module, "live_for", lambda *args, **kwargs: live)

    before = invoke_json("status", data_dir=data_dir)
    os.utime(cli_env, (1, 1))
    snapshot = file_state(cli_env)
    now = start + 0.47 * week
    after = invoke_json("status", data_dir=data_dir)

    assert after["updated_at"] > before["updated_at"]
    earlier = before["routing"]["headroom"]["openai-codex"]
    later = after["routing"]["headroom"]["openai-codex"]
    assert earlier["has_headroom"] is later["has_headroom"] is True
    assert later["week"]["elapsed"] > earlier["week"]["elapsed"]
    assert later["week"]["headroom"] > earlier["week"]["headroom"]
    assert file_state(cli_env) == snapshot
