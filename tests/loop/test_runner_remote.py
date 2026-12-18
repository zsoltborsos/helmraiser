"""Governed runs through the checkout-backed fake SSH host."""

import json
import shlex
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest

from helmraiser.isolation.process import ProcessIsolation
from helmraiser.loop import runner
from helmraiser.loop.budget import BudgetGuard
from helmraiser.loop.prompts import REBASE_NOTE
from helmraiser.loop.remote_steps import project_key
from helmraiser.loop.transitions import settle_run
from helmraiser.task.loader import render_task
from tests.loop.conftest import FakeClock
from tests.loop.test_evidence_review_merge import _git
from tests.loop.test_remote_steps import _fake_ssh_fixture, batch, ssh_log  # noqa: F401
from tests.loop.test_remote_steps import remote_host as remote_host
from tests.loop.test_rework import hand_back_rework, resume_rework
from tests.loop.test_rework_rebase import park_run, rework_adapter
from tests.loop.test_rework_rebase_mechanical import move_base_cleanly
from tests.loop.test_services_run import REVIEW_PASS
from tests.mocks.scripted_pi_adapter import PiScript, ScriptedPiAdapter

VERIFY = 'test -f done.txt && printf "%s\\n" "$HELMRAISER_WORKTREE"'
SETUP = "mkdir -p .venv; echo setup >> .venv/setup-calls"
EVIDENCE = {
    "name": "where",
    "run": 'test "$(wc -l < .venv/setup-calls)" -eq 1 && '
    'printf "%s\\n" "$HELMRAISER_WORKTREE" > "$HELMRAISER_EVIDENCE_DIR/where.txt"',
    "artifacts": ["where.txt"],
    "criteria": "Identifies the worktree used for evidence.",
}


@pytest.fixture
def runner_host(remote_host, config, make_task, make_run, ledger, monkeypatch):
    config["hosts"] = remote_host.config["hosts"]
    config["isolation"] = {
        **config.get("isolation", {}),
        "srt": str(remote_host.host.root.parent / "srt"),
    }
    monkeypatch.setattr(ProcessIsolation, "check_available", lambda self: None)

    def create(*, opted_in=True, verify=VERIFY, task_only=False, evidence=None, **task_options):
        config["remote_projects"] = remote_host.config["remote_projects"] if opted_in else {}
        task = replace(
            make_task(
                verify=[("marker", verify)],
                setup=SETUP,
                evidence=[EVIDENCE] if evidence is None else evidence,
                **task_options,
            ),
            isolation="process",
        )
        if task_only:
            # Resume loads the task from the ledger snapshot.
            snapshot = render_task(task)
            task.source_path.write_text(snapshot, encoding="utf-8")
            ledger.upsert_task(task, snapshot)
            return task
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


def _host_run_dir(remote, run):
    return remote.host.root / "runs" / run.run_id


def _assert_evidence(run, worktree):
    assert (run.rundir.evidence / "where.txt").read_text().strip() == str(worktree)
    (evidence,) = run.ledger.evidence(run.run_id)
    assert evidence["name"] == "where" and evidence["ok"] == 1
    assert evidence["artifacts"] == ["where.txt"]
    assert "+++ b/done.txt\n" in run.rundir.diff_patch.read_text()


@pytest.fixture
def queue_mechanical_rework(runner_host, remote_host, make_run, ledger):
    async def queue(*, opted_in=True, verify=VERIFY):
        project = str(remote_host.batch.project.resolve())
        remote_host.config["remote_projects"][project] = {"verify": ["lab"]}
        task, run_id, parked = await park_run(
            partial(runner_host, opted_in=opted_in, verify=verify, task_only=True), make_run
        )
        moved = move_base_cleanly(task.project)
        hand_back_rework(ledger, run_id, task, note=REBASE_NOTE, rebase=True, mechanical=True)
        return run_id, parked, moved, ledger.events(run_id)[-1]["id"]

    return queue


async def test_remote_mechanical_verify_runs_on_opted_in_host(
    queue_mechanical_rework, remote_host, config, ledger, data_dir
):
    run_id, parked, moved, since_id = await queue_mechanical_rework()
    adapter = rework_adapter(PiScript())
    resumed = resume_rework(run_id, adapter, config, ledger, data_dir)
    outcome = await resumed.run()

    assert adapter.calls_for("implement") == []
    assert outcome.iterations == parked.iterations
    assert outcome.status == "awaiting_approval", outcome.failure_reason
    assert ledger.pending_approval(run_id)["kind"] == "merge"
    (batch_event,) = ledger.events(run_id, since_id=since_id, types=("host_batch",))
    assert batch_event["stage"] == "verify"
    assert batch_event["payload"]["kind"] == "verify"
    assert batch_event["payload"]["host"] == "lab"
    (result,) = outcome.verify_results
    worktree = _host_worktree(remote_host, resumed)
    assert result["passed"] and result["tail"] == str(worktree)
    (rebased,) = ledger.events(run_id, since_id=since_id, types=("rebased",))
    assert rebased["payload"]["mechanical"] is True
    assert rebased["payload"]["base_commit"] == moved
    ref = f"refs/helmraiser/runs/{run_id}"
    assert _git(remote_host.mirror, "rev-parse", f"{ref}/head") == outcome.head_commit
    assert _git(remote_host.mirror, "rev-parse", f"{ref}/base") == moved
    assert (worktree / ".venv/setup-calls").read_text() == "setup\n"


async def test_remote_mechanical_verify_unreachable_host_falls_back_locally(
    queue_mechanical_rework, config, ledger, data_dir, monkeypatch
):
    run_id, _, _, since_id = await queue_mechanical_rework()
    monkeypatch.setenv("FAKE_SSH_UNREACHABLE", "1")
    adapter = rework_adapter(PiScript())
    outcome = await resume_rework(run_id, adapter, config, ledger, data_dir).run()

    (fallback,) = ledger.events(run_id, since_id=since_id, types=("host_fallback",))
    assert fallback["stage"] == "verify"
    assert fallback["payload"]["kind"] == "verify"
    assert fallback["payload"]["host"] == "lab"
    assert "Connection refused" in fallback["payload"]["reason"]
    (result,) = outcome.verify_results
    assert result["passed"] and result["tail"] == outcome.worktree_path
    assert adapter.calls_for("implement") == []
    assert not ledger.events(run_id, since_id=since_id, types=("rebase_mechanical_fallback",))
    assert outcome.status == "awaiting_approval", outcome.failure_reason
    assert ledger.pending_approval(run_id)["kind"] == "merge"


async def test_remote_mechanical_verify_without_opt_in_stays_local(
    queue_mechanical_rework, remote_host, config, ledger, data_dir
):
    run_id, _, _, _ = await queue_mechanical_rework(opted_in=False)
    adapter = rework_adapter(PiScript())
    resumed = resume_rework(run_id, adapter, config, ledger, data_dir)
    outcome = await resumed.run()

    (result,) = outcome.verify_results
    assert result["passed"] and result["tail"] == outcome.worktree_path
    assert adapter.calls_for("implement") == []
    assert outcome.status == "awaiting_approval", outcome.failure_reason
    assert ledger.pending_approval(run_id)["kind"] == "merge"
    assert not _host_events(resumed)
    assert not remote_host.ssh_log.read_text()


async def test_remote_mechanical_verify_host_step_failure_reaches_implementer(
    queue_mechanical_rework, remote_host, config, ledger, data_dir
):
    root = shlex.quote(str(remote_host.host.root))
    verify = (
        "if test -f upstream.txt && ! grep -q fixed done.txt; then "
        f'case "$HELMRAISER_WORKTREE" in {root}/*) echo remote compatibility failure; exit 7;; '
        "esac; touch .venv/local-rerun; fi; " + VERIFY
    )
    run_id, _, _, since_id = await queue_mechanical_rework(verify=verify)
    adapter = rework_adapter(PiScript(files=[("done.txt", "task version fixed\n")]))
    resumed = resume_rework(run_id, adapter, config, ledger, data_dir)
    outcome = await resumed.run()

    (batch_event,) = (
        event
        for event in ledger.events(run_id, since_id=since_id, types=("host_batch",))
        if event["stage"] == "verify"
    )
    assert batch_event["payload"]["kind"] == "verify"
    assert batch_event["payload"]["host"] == "lab"
    (failure,) = (
        event
        for event in ledger.events(run_id, since_id=since_id, types=("verify_result",))
        if event["stage"] == "verify"
    )
    assert not failure["payload"]["passed"]
    (result,) = failure["payload"]["results"]
    assert result["exit_code"] == 7 and result["tail"] == "remote compatibility failure"
    (fallback,) = ledger.events(run_id, since_id=since_id, types=("rebase_mechanical_fallback",))
    assert fallback["payload"]["reason"] == "verify_failed"
    assert fallback["payload"]["detail"] == "marker"
    assert not ledger.events(run_id, since_id=since_id, types=("host_fallback",))
    assert not (resumed.worktree / ".venv/local-rerun").exists()
    (implement,) = adapter.calls_for("implement")
    assert "integrated the base without conflicts" in implement.prompt
    assert "### marker (exit 7)" in implement.prompt
    assert "remote compatibility failure" in implement.prompt
    assert outcome.status == "awaiting_approval", outcome.failure_reason
    assert ledger.pending_approval(run_id)["kind"] == "merge"


async def test_opted_in_verify_and_evidence_run_on_host(runner_host, remote_host):
    run = runner_host()
    outcome = await run.run()

    assert outcome.status == "awaiting_approval", outcome
    iteration, result = _verify_iteration(run)
    assert iteration["verify_passed"] == 1
    worktree = _host_worktree(remote_host, run)
    assert result["tail"] == str(worktree)
    verify, evidence = _host_events(run)
    assert verify["type"] == evidence["type"] == "host_batch"
    assert verify["payload"]["kind"] == "verify" and evidence["payload"]["kind"] == "evidence"
    assert verify["payload"]["log_prefix"] == "verify-1"
    assert evidence["payload"]["log_prefix"] == "evidence"
    assert verify["payload"]["host"] == evidence["payload"]["host"] == "lab"
    assert verify["stage"] == "implement" and verify["session_id"] == iteration["session_id"]
    assert evidence["stage"] == "implement" and evidence["session_id"] is None
    _assert_evidence(run, worktree)
    (setup,) = run.ledger.events(run.run_id, types=("setup_result",))
    assert setup["payload"]["ok"]
    assert (run.worktree / ".venv/setup-calls").read_text() == "setup\n"
    assert (worktree / ".venv/setup-calls").read_text() == "setup\n"

    calls = remote_host.ssh_log.read_text()
    (mechanical,) = run._run_verify(iteration["session_id"], 1, mechanical=True)
    assert mechanical.passed and mechanical.tail == str(worktree)
    updated_calls = remote_host.ssh_log.read_text()
    assert updated_calls.startswith(calls)
    commands = [
        shlex.split(json.loads(line)[-1]) for line in updated_calls[len(calls) :].splitlines()
    ]
    assert sum(argv[1:3] == ["host-exec", "run"] for argv in commands) == 1


async def test_remote_stage_verify_only_runner(runner_host, remote_host):
    project = str(remote_host.batch.project.resolve())
    remote_host.config["remote_projects"][project] = {"verify": ["lab"]}
    run = runner_host()
    outcome = await run.run()

    assert outcome.status == "awaiting_approval", outcome
    iteration, result = _verify_iteration(run)
    assert iteration["verify_passed"] == 1
    assert result["tail"] == str(_host_worktree(remote_host, run))
    assert [(e["type"], e["payload"]["kind"]) for e in _host_events(run)] == [
        ("host_batch", "verify")
    ]
    _assert_evidence(run, run.worktree)


async def test_runner_passes_project_refs_to_batches(runner_host, remote_host, monkeypatch):
    path = remote_host.batch.project / ".helmraiser" / "project.toml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        '[remote]\nrefs = ["refs/remotes/origin/release/*", "refs/tags/*"]\n', encoding="utf-8"
    )
    batches = []
    run_remote_batch = runner.run_remote_batch

    def record_batch(step_batch, *args, **kwargs):
        batches.append((step_batch.kind, step_batch.remote_refs))
        return run_remote_batch(step_batch, *args, **kwargs)

    monkeypatch.setattr(runner, "run_remote_batch", record_batch)
    run = runner_host()
    outcome = await run.run()

    assert outcome.status == "awaiting_approval", outcome
    assert [(e["type"], e["payload"]["kind"]) for e in _host_events(run)] == [
        ("host_batch", "verify"),
        ("host_batch", "evidence"),
    ]
    patterns = ("refs/remotes/origin/release/*", "refs/tags/*")
    assert batches == [("verify", patterns), ("evidence", patterns)]


async def test_non_opted_in_run_is_local(runner_host, remote_host):
    run = runner_host(opted_in=False)
    outcome = await run.run()

    assert outcome.status == "awaiting_approval", outcome
    iteration, result = _verify_iteration(run)
    assert iteration["verify_passed"] == 1 and result["tail"] == str(run.worktree)
    _assert_evidence(run, run.worktree)
    assert not _host_events(run)
    assert not remote_host.ssh_log.read_text()


async def test_unreachable_host_falls_back_to_local(runner_host, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_UNREACHABLE", "1")
    run = runner_host()
    outcome = await run.run()

    assert outcome.status == "awaiting_approval", outcome
    iteration, result = _verify_iteration(run)
    assert iteration["verify_passed"] == 1 and result["tail"] == str(run.worktree)
    _assert_evidence(run, run.worktree)
    events = _host_events(run)
    assert [(e["type"], e["payload"]["kind"]) for e in events] == [
        ("host_fallback", "verify"),
        ("host_fallback", "evidence"),
    ]
    assert all("Connection refused" in e["payload"]["reason"] for e in events)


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
    assert not _host_worktree(remote_host, run).exists()
    assert not _host_run_dir(remote_host, run).exists()


async def test_next_remote_close_prunes_a_finished_run_but_keeps_its_own(runner_host, remote_host):
    first = runner_host()
    assert (await first.run()).status == "awaiting_approval"
    worktree = _host_worktree(remote_host, first)
    run_dir = _host_run_dir(remote_host, first)
    assert worktree.is_dir() and run_dir.is_dir()

    settle_run(
        first.ledger, first.run_id, "failed", "rejected", state=first.state, data_dir=first.data_dir
    )
    assert worktree.is_dir() and run_dir.is_dir()

    second = runner_host(task_id="next-run")
    assert (await second.run()).status == "awaiting_approval"
    assert not worktree.exists() and not run_dir.exists()
    assert _host_worktree(remote_host, second).is_dir()
    assert _host_run_dir(remote_host, second).is_dir()


async def test_rejection_during_prune_is_not_overwritten_in_summary(runner_host, monkeypatch):
    run = runner_host()

    def reject_during_prune(config, ledger, host_names, on_event):
        assert ledger.get_run(run.run_id)["status"] == "awaiting_approval"
        settle_run(ledger, run.run_id, "failed", "rejected", state=run.state, data_dir=run.data_dir)

    monkeypatch.setattr(runner, "prune_remote_runs", reject_during_prune)
    await run.run()

    assert run.ledger.get_run(run.run_id)["failure_reason"] == "rejected"
    assert run.rundir.summary_md.read_text().splitlines()[0] == f"## {run.task.title} — failed"


def test_close_snapshots_minutes_before_remote_cleanup(runner_host, monkeypatch):
    run = runner_host()
    clock = FakeClock()
    run.clock = clock
    run.started_at = clock() - 120
    run.guard = BudgetGuard(run.task.budget, run.started_at, clock, prior_minutes=3)
    run.ledger.create_run(
        runner.run_record(
            run.task, run.run_id, pi_version=run.pi_version, started_at=run.started_at
        )
    )
    run._event("host_batch", {"host": "lab", "kind": "verify"})
    cleanup = []

    def slow_drop(*args):
        cleanup.append("drop")
        clock.advance(600)

    def slow_prune(*args):
        cleanup.append("prune")
        clock.advance(600)

    monkeypatch.setattr(runner, "drop_remote_run", slow_drop)
    monkeypatch.setattr(runner, "prune_remote_runs", slow_prune)
    outcome = run._close("failed", "verify_failed: marker")

    (closed,) = run.ledger.events(run.run_id, types=("run_end",))
    assert cleanup == ["drop", "prune"]
    assert closed["payload"]["active_minutes"] == 2
    assert outcome.minutes == 5
    assert ", 5.0 min\n" in run.rundir.summary_md.read_text()


async def test_path_scope_failure_skips_remote_verify(runner_host, remote_host):
    run = runner_host(paths=("allowed/**",), max_iterations=1, fallback=False)
    outcome = await run.run()

    assert outcome.status == "failed", outcome
    iteration, result = _verify_iteration(run)
    assert iteration["verify_passed"] == 0 and result["name"] == "task-paths"
    assert "done.txt" in result["tail"]
    assert not _host_events(run)
    assert not remote_host.ssh_log.read_text()
