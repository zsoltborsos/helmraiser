"""Governed runs through the checkout-backed fake SSH host."""

import shlex
from dataclasses import replace
from pathlib import Path

import pytest

from helmraiser.isolation.process import ProcessIsolation
from helmraiser.loop.remote_steps import project_key
from tests.loop.test_remote_steps import _fake_ssh_fixture, batch, ssh_log  # noqa: F401
from tests.loop.test_remote_steps import remote_host as remote_host
from tests.loop.test_services_run import REVIEW_PASS
from tests.mocks.scripted_pi_adapter import PiScript, ScriptedPiAdapter

VERIFY = 'test -f done.txt && printf "%s\\n" "$HELMRAISER_WORKTREE"'


@pytest.fixture
def runner_host(remote_host, config, make_task, make_run, monkeypatch):
    config["hosts"] = remote_host.config["hosts"]
    config["isolation"] = {
        **config.get("isolation", {}),
        "srt": str(remote_host.host.root.parent / "srt"),
    }
    monkeypatch.setattr(ProcessIsolation, "check_available", lambda self: None)

    def create(*, opted_in=True, verify=VERIFY, **task_options):
        config["remote_projects"] = remote_host.config["remote_projects"] if opted_in else {}
        task = replace(make_task(verify=[("marker", verify)], **task_options), isolation="process")
        adapter = ScriptedPiAdapter(
            {
                "implement": PiScript(files=[("done.txt", "ok\n")]),
                "review": PiScript(final_text=REVIEW_PASS),
            }
        )
        run, _ = make_run(task, adapter)
        return run

    return create


def _host_events(run):
    return [e for e in run.ledger.events(run.run_id) if e["type"].startswith("host_")]


def _verify_iteration(run):
    (iteration,) = run.ledger.iterations(run.run_id)
    (result,) = iteration["verify_results"]
    return iteration, result


def _host_worktree(remote, run):
    return remote.host.root / "worktrees" / project_key(run.task.project) / run.run_id


async def test_opted_in_verify_runs_on_host(runner_host, remote_host):
    run = runner_host()
    outcome = await run.run()

    assert outcome.status == "awaiting_approval", outcome
    iteration, result = _verify_iteration(run)
    assert iteration["verify_passed"] == 1
    assert result["tail"] == str(_host_worktree(remote_host, run))
    (event,) = _host_events(run)
    assert event["type"] == "host_batch"
    assert event["payload"]["kind"] == "verify"
    assert event["payload"]["log_prefix"] == "verify-1"
    assert event["payload"]["host"] == "lab"
    assert event["stage"] == "implement" and event["session_id"] == iteration["session_id"]

    calls = remote_host.ssh_log.read_text()
    (mechanical,) = run._run_verify(iteration["session_id"], 1, mechanical=True)
    assert mechanical.passed and mechanical.tail == str(run.worktree)
    assert remote_host.ssh_log.read_text() == calls


async def test_non_opted_in_run_is_local(runner_host, remote_host):
    run = runner_host(opted_in=False)
    outcome = await run.run()

    assert outcome.status == "awaiting_approval", outcome
    iteration, result = _verify_iteration(run)
    assert iteration["verify_passed"] == 1 and result["tail"] == str(run.worktree)
    assert not _host_events(run)
    assert not remote_host.ssh_log.read_text()


async def test_unreachable_host_falls_back_to_local(runner_host, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_UNREACHABLE", "1")
    run = runner_host()
    outcome = await run.run()

    assert outcome.status == "awaiting_approval", outcome
    iteration, result = _verify_iteration(run)
    assert iteration["verify_passed"] == 1 and result["tail"] == str(run.worktree)
    (event,) = _host_events(run)
    assert event["type"] == "host_fallback" and event["payload"]["kind"] == "verify"
    assert "Connection refused" in event["payload"]["reason"]


async def test_host_step_failure_is_not_rerun_locally(runner_host, remote_host):
    root = shlex.quote(str(remote_host.host.root))
    verify = (
        f'case "$HELMRAISER_WORKTREE" in {root}/*) echo remote failure; exit 7;; esac; '
        "touch local-rerun"
    )
    run = runner_host(verify=verify, max_iterations=1, fallback=False)
    outcome = await run.run()

    assert outcome.status == "failed", outcome
    iteration, result = _verify_iteration(run)
    assert iteration["verify_passed"] == 0 and result["exit_code"] == 7
    assert result["tail"] == "remote failure"
    log = Path(result["log"])
    assert log.is_relative_to(run.rundir.logs) and "remote failure" in log.read_text()
    assert [event["type"] for event in _host_events(run)] == ["host_batch"]
    assert not (run.worktree / "local-rerun").exists()


async def test_path_scope_failure_skips_remote_verify(runner_host, remote_host):
    run = runner_host(paths=("allowed/**",), max_iterations=1, fallback=False)
    outcome = await run.run()

    assert outcome.status == "failed", outcome
    iteration, result = _verify_iteration(run)
    assert iteration["verify_passed"] == 0 and result["name"] == "task-paths"
    assert "done.txt" in result["tail"]
    assert not _host_events(run)
    assert not remote_host.ssh_log.read_text()
