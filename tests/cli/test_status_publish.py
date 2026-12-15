"""Observe the snapshot directly after a CLI command, without polling to refresh it."""

import json
import os
import time

import pytest
from typer.testing import CliRunner

from helmraiser.cli import app, monitor
from helmraiser.config import SUBSCRIPTION_TEMPLATES, save_config
from helmraiser.ledger.db import Ledger
from helmraiser.loop import live_usage, spend
from helmraiser.loop import status as status_module
from tests.cli.test_add_intake_queue import COMPLETE, use_adapter, write_task
from tests.cli.test_approve_reject import queue_and_run
from tests.cli.test_experiment_forking import queue_task, start_experiment
from tests.cli.test_pair_lifecycle import script, work_once
from tests.cli.test_record_landed import failed_run, merge_by_hand
from tests.cli.test_retry import blocked_run
from tests.cli.test_scope_request import REQUEST, park_on_scope
from tests.cli.test_scout_drafts import candidate, intake_proposal
from tests.loop.test_preflight import srt_log  # noqa: F401 -- mock sandbox fixture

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


def stale_snapshot(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"stale": true}\n', encoding="utf-8")
    os.utime(path, (1, 1))
    return file_state(path)


def test_queue_remove_publishes_draft(cli_env, data_dir, tmp_project, monkeypatch):
    use_adapter(monkeypatch, None)
    task = write_task(tmp_project, COMPLETE)
    queued = invoke_json("intake", str(task), "--yes", data_dir=data_dir)
    invoke_json("queue", "remove", queued["id"], data_dir=data_dir)
    snapshot = read_status(cli_env)
    assert snapshot["drafts"] == {str(tmp_project): 1}
    assert snapshot["queue_next"] == []
    assert snapshot["queued_count"] == 0

    previous = stale_snapshot(cli_env)
    refused = invoke("queue", "remove", queued["id"], "--json", data_dir=data_dir)
    assert refused.exit_code == 2, refused.output
    assert file_state(cli_env) == previous


def test_queue_pause_publishes_reason(cli_env, data_dir):
    invoke_json("queue", "pause", "--reason", "maintenance", data_dir=data_dir)
    assert read_status(cli_env)["paused"] == {"reason": "maintenance", "until": None}


def test_queue_resume_clears_pause_and_holds(cli_env, data_dir):
    ledger = Ledger(data_dir / "helmraiser.db")
    ledger.hold_provider("openai-codex", time.time() + 3600, "weekly limit")
    invoke_json("queue", "pause", data_dir=data_dir)
    assert "openai-codex" in read_status(cli_env)["held_providers"]
    invoke_json("queue", "resume", data_dir=data_dir)
    snapshot = read_status(cli_env)
    assert snapshot["paused"] is None
    assert snapshot["held_providers"] == {}


def test_manual_hold_remains_in_queue_resume_response_and_snapshot(cli_env, data_dir):
    ledger = Ledger(data_dir / "helmraiser.db")
    until = time.time() + 3600
    ledger.pause_queue("maintenance")
    ledger.hold_provider("openai-codex", until, "weekly limit")
    ledger.hold_provider("opencode-go", until, "saving for eval", manual=True)
    expected = {"opencode-go": {"until": until, "detail": "saving for eval", "manual": True}}

    assert invoke_json("queue", "resume", data_dir=data_dir) == {
        "paused": None,
        "held_providers": expected,
    }
    snapshot = read_status(cli_env)
    assert snapshot["paused"] is None
    assert snapshot["held_providers"] == expected


def test_alternate_data_dir_preserves_runtime_snapshot(cli_env, data_dir, tmp_path):
    invoke_json("queue", "pause", "--reason", "runtime", data_dir=data_dir)
    previous = file_state(cli_env)
    alternate = tmp_path / "eval"
    invoke_json("queue", "pause", "--reason", "eval", data_dir=alternate)
    assert read_status(alternate / "status.json")["paused"]["reason"] == "eval"
    assert file_state(cli_env) == previous


@pytest.mark.parametrize(
    ("switch", "initial", "expected"),
    [
        ("on", "off", True),
        ("off", "on", False),
        ("reset", "off", True),
    ],
)
def test_caps_switch_publishes(cli_env, data_dir, switch, initial, expected):
    Ledger(data_dir / "helmraiser.db").set_caps_switch(initial)
    invoke_json("queue", "pause", data_dir=data_dir)
    assert read_status(cli_env)["caps_enforced"] is not expected
    invoke_json("caps", switch, data_dir=data_dir)
    assert read_status(cli_env)["caps_enforced"] is expected


def test_drafts_drop_publishes_count(cli_env, data_dir, tmp_project):
    task = write_task(tmp_project, COMPLETE)
    draft = invoke_json("add", str(task), data_dir=data_dir)
    assert read_status(cli_env)["drafts"] == {str(tmp_project): 1}
    invoke_json("drafts", "drop", draft["id"], "--reason", "not needed", data_dir=data_dir)
    assert read_status(cli_env)["drafts"] == {}


def test_drafts_request_and_cancel_publish_pending(
    cli_env, data_dir, tmp_project, configured_config
):
    configured_config["routing"]["scout"]["focus_projects"] = [str(tmp_project)]
    save_config(configured_config)
    args = ("drafts", "request", str(tmp_project), "--lens", "docs")
    invoke_json(*args, data_dir=data_dir)
    (pending,) = read_status(cli_env)["scouts"]["pending"]
    assert (pending["project"], pending["lens"]) == (str(tmp_project), "docs")
    previous = stale_snapshot(cli_env)
    invoke_json(*args, data_dir=data_dir)
    assert file_state(cli_env) == previous

    invoke_json(*args, "--cancel", data_dir=data_dir)
    assert read_status(cli_env)["scouts"]["pending"] == []


def test_drafts_settings_publish_lens(cli_env, data_dir):
    invoke_json("drafts", "settings", "set", "docs", "--auto", "on", data_dir=data_dir)
    docs = read_status(cli_env)["scouts"]["lenses"]["docs"]
    assert docs["auto"] is True
    assert docs["source"]["auto"] == "ledger"
    invoke_json("drafts", "settings", "reset", "docs", data_dir=data_dir)
    docs = read_status(cli_env)["scouts"]["lenses"]["docs"]
    assert docs["auto"] is False
    assert docs["source"]["auto"] == "default"


@pytest.mark.usefixtures("srt_log")
def test_scout_publishes_drafts_and_recent_outcome(
    cli_env, data_dir, tmp_project, fake_pi, monkeypatch, configured_config
):
    configured_config["subscriptions"]["openai-codex"] = {"live": False}
    save_config(configured_config)
    monkeypatch.setattr(
        spend,
        "live_for",
        lambda ledger, config, now, *, refresh: {
            "openai-codex": {"week": {"fraction": 0.10, "resets_at": now + spend.WEEK_SECONDS / 2}}
        },
    )
    fake_pi.write_script(
        {
            "sessions": {
                "*-scout": {"text": json.dumps([candidate(files=["tests/new_test.py"])])},
                "*-intake": {"text": intake_proposal()},
            }
        }
    )
    missing_test = "ERROR: file or directory not found: tests/new_test.py"
    monkeypatch.setattr(
        "helmraiser.loop.intake.run_preflight_steps",
        lambda *args, **kwargs: {
            "commands": [
                {
                    "name": "tests",
                    "exit_code": 1,
                    "passed": False,
                    "seconds": 0.2,
                    "output": missing_test,
                    "tail": missing_test,
                    "hints": [],
                }
            ],
            "error": None,
        },
    )

    scout = invoke_json("scout", str(tmp_project), "--force", data_dir=data_dir)

    snapshot = read_status(cli_env)
    assert snapshot["drafts"] == {str(tmp_project): 1}
    (recent,) = snapshot["scouts"]["recent"]
    assert (recent["scout_id"], recent["ok"], recent["drafts"]) == (scout["scout_id"], True, 1)


def test_refused_scout_does_not_publish(cli_env, data_dir, tmp_project):
    previous = stale_snapshot(cli_env)
    result = invoke("scout", str(tmp_project), "--lens", "invalid", "--json", data_dir=data_dir)
    assert result.exit_code == 2, result.output
    assert file_state(cli_env) == previous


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


@pytest.mark.parametrize("approval", ["plan", "scope", "decline"])
def test_approval_publishes_resuming_run(cli_env, data_dir, tmp_project, fake_pi, approval):
    if approval == "plan":
        outcome = queue_and_run(tmp_project, data_dir, fake_pi, policy="approve-plan-first")
    else:
        outcome, _ = park_on_scope(tmp_project, data_dir, fake_pi)
    args = ("--decline", "--note", "keep the original scope") if approval == "decline" else ()
    run_id = outcome["run_id"]
    assert read_status(cli_env)["awaiting_count"] == 1

    invoke_json("approve", run_id, *args, data_dir=data_dir)

    snapshot = read_status(cli_env)
    assert snapshot["awaiting_count"] == 0
    (run,) = snapshot["resuming"]
    assert (run["run_id"], run["stage"]) == (run_id, "implement")


def test_rework_publishes_resuming_run(cli_env, data_dir, tmp_project, fake_pi):
    run_id = queue_and_run(tmp_project, data_dir, fake_pi)["run_id"]
    assert read_status(cli_env)["awaiting_count"] == 1
    invoke_json("rework", run_id, "--note", "revise the implementation", data_dir=data_dir)
    snapshot = read_status(cli_env)
    assert snapshot["awaiting_count"] == 0
    (run,) = snapshot["resuming"]
    assert (run["run_id"], run["stage"]) == (run_id, "implement")
    (rework,) = snapshot["reworks"]
    assert (rework["run_id"], rework["rework_rounds"]) == (run_id, 1)


def test_retry_publishes_resuming_run(cli_env, data_dir, tmp_project, fake_pi):
    run_id = blocked_run(tmp_project, data_dir, fake_pi, clean=True)["run_id"]
    assert read_status(cli_env)["failed_24h_count"] == 1
    invoke_json("retry", run_id, data_dir=data_dir)
    snapshot = read_status(cli_env)
    assert snapshot["failed_24h_count"] == 0
    (run,) = snapshot["resuming"]
    assert (run["run_id"], run["stage"]) == (run_id, "start")


@pytest.mark.parametrize("command", ["approve", "abort"])
def test_parked_run_settlement_publishes(cli_env, data_dir, tmp_project, fake_pi, command):
    run_id = queue_and_run(tmp_project, data_dir, fake_pi)["run_id"]
    assert read_status(cli_env)["awaiting_count"] == 1
    if command == "abort":
        result = runner.invoke(app, ["abort", run_id, "--project-dir", str(tmp_project)])
        assert result.exit_code == 0, result.output or repr(result.exception)
    else:
        invoke_json("approve", run_id, data_dir=data_dir)
    assert read_status(cli_env)["awaiting_count"] == 0


def test_record_landed_publishes_cleared_failure(cli_env, data_dir, tmp_project, fake_pi):
    outcome = failed_run(tmp_project, data_dir, fake_pi)
    assert read_status(cli_env)["failed_24h_count"] == 1
    commit = merge_by_hand(tmp_project, outcome)
    invoke_json(
        "record-landed",
        outcome["run_id"],
        "--commit",
        commit,
        "--note",
        "merged by hand",
        data_dir=data_dir,
    )
    assert read_status(cli_env)["failed_24h_count"] == 0


def test_inspection_commands_leave_stale_snapshot_untouched(
    cli_env, data_dir, tmp_project, fake_pi
):
    run_id = queue_and_run(tmp_project, data_dir, fake_pi)["run_id"]
    previous = stale_snapshot(cli_env)
    for args in (
        ("show", run_id),
        ("log", run_id),
        ("queue", "list"),
        ("queue", "next"),
        ("drafts", "list"),
        ("wait", run_id, "--timeout", "0"),
    ):
        result = invoke(*args, "--json", data_dir=data_dir)
        assert result.exit_code == 0, (args, result.output, result.exception)
        assert file_state(cli_env) == previous, args


def test_reject_publishes_after_pick_by_failure_once(
    cli_env, data_dir, tmp_project, fake_pi, monkeypatch, configured_config
):
    configured_config["subscriptions"]["openai-codex"] = {
        "live": None,
        "stop_at": None,
        "warn_at": None,
    }
    save_config(configured_config)
    monkeypatch.setattr(
        live_usage,
        "live_usage",
        lambda *args, **kwargs: {"openai-codex": {"week": {"fraction": 0.2, "resets_at": None}}},
    )
    task_id = queue_task(tmp_project, data_dir, extra='paths: ["done.txt"]\n')
    start_experiment(data_dir)
    script(fake_pi)
    winner = work_once(data_dir)
    fake_pi.write_script(
        {"sessions": {"*-implement": {"text": REQUEST, "files": [["done.txt", "part\n"]]}}}
    )
    rejected = work_once(data_dir)
    assert winner["pending_approval"] == "merge"
    assert rejected["pending_approval"] == "scope"

    write = status_module.write_status_atomic
    publishes = []

    def record_publish(payload, path):
        publishes.append(path)
        return write(payload, path)

    monkeypatch.setattr(status_module, "write_status_atomic", record_publish)
    invoke_json("reject", rejected["run_id"], data_dir=data_dir)

    assert publishes == [cli_env]
    with Ledger(data_dir / "helmraiser.db") as ledger:
        pair = ledger.pair_for_task(task_id)
        assert (pair["pick"], pair["decided_by"]) == ("X", "failure")
        assert ledger.get_run(winner["run_id"])["status"] == "awaiting_approval"
    snapshot = read_status(cli_env)
    assert snapshot["awaiting_count"] == 1
    assert snapshot["awaiting_pick_count"] == 0
