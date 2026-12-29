"""A task's estimate doesn't stop work; its global safety allowance does."""

import json
import subprocess

import pytest
from typer.testing import CliRunner

from helmraiser.cli import app, commands, monitor
from helmraiser.loop.runner import GovernedRun
from helmraiser.pi.protocol import PiEvent, Usage
from helmraiser.task.loader import parse_task
from helmraiser.task.project import load_project_defaults
from tests.loop.conftest import assistant_message_end
from tests.loop.test_evidence_review_merge import verdict_text
from tests.mocks.scripted_pi_adapter import PiScript, ScriptedPiAdapter

PASS = PiScript(final_text=verdict_text("pass"))


@pytest.fixture(autouse=True)
def low_ceiling(config, monkeypatch):
    config["run_cost_ceiling_usd"] = 1.0
    monkeypatch.setattr(commands, "load_config", lambda: config)
    monkeypatch.setattr(monitor, "load_config", lambda: config)


@pytest.fixture
def invoke(data_dir):
    cli = CliRunner()

    def call(command, run, *args):
        result = cli.invoke(
            app, [command, run.run_id, *args, "--json", "--data-dir", str(data_dir)]
        )
        assert result.exit_code == 0, result.output
        return json.loads(result.output)

    return call


@pytest.fixture
def resume(config, ledger, data_dir):
    def start(run, adapter):
        return GovernedRun.resume(
            run.run_id,
            config=config,
            ledger=ledger,
            data_dir=data_dir,
            adapter_factory=lambda state, isolation: adapter,
            pi_version="fake",
            auth_check=lambda model: None,
        )

    return start


def paid(cost, **kwargs):
    return PiScript(usage=Usage(10, 5, cost), events=[assistant_message_end(cost)], **kwargs)


def git(cwd, *args):
    return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()


async def test_first_session_can_exceed_the_estimate(make_task, make_run, ledger):
    task = make_task(max_cost_usd=0.25)
    adapter = ScriptedPiAdapter(
        {"implement": paid(0.5, files=[("done.txt", "done")]), "review": PASS}
    )
    run, _ = make_run(task, adapter)

    outcome = await run.run()

    assert (outcome.status, outcome.pending_approval) == ("awaiting_approval", "merge")
    assert outcome.cost_usd == 0.5
    assert len(adapter.calls_for("implement")) == 1
    (attempt,) = ledger.iterations(run.run_id)
    assert attempt["verify_passed"] and attempt["commit_sha"] == outcome.head_commit
    assert git(run.worktree, "show", f"{outcome.head_commit}:done.txt") == "done"
    assert ledger.events(run.run_id, types=("budget_exceeded",)) == []


async def test_review_fix_can_exceed_the_estimate(make_task, make_run, ledger):
    task = make_task(max_cost_usd=0.25)
    severe = [{"severity": "severe", "file": "done.txt", "line": 1, "note": "Replace bad output"}]
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                paid(0.125, files=[("done.txt", "bad")]),
                paid(0.375, files=[("done.txt", "fixed")]),
            ],
            "review": [PiScript(final_text=verdict_text("concerns", severe)), PASS],
        }
    )
    run, _ = make_run(task, adapter)

    outcome = await run.run()

    assert (outcome.status, outcome.pending_approval) == ("awaiting_approval", "merge")
    assert outcome.cost_usd == 0.5 and outcome.review_rounds == 1
    assert len(adapter.calls_for("review")) == 2 and outcome.verdict["verdict"] == "pass"
    assert ledger.get_run(run.run_id)["head_commit"] == outcome.head_commit
    assert git(run.worktree, "show", f"{outcome.head_commit}:done.txt") == "fixed"
    assert ledger.events(run.run_id, types=("review_round_abandoned", "budget_exceeded")) == []


async def test_streaming_stop_then_retry_gets_a_full_new_allowance(
    make_task, make_run, ledger, invoke, resume
):
    class LeavesWorkBeforeStreaming(ScriptedPiAdapter):
        async def run(self, req, on_event, run_id):
            (req.cwd / "done.txt").write_text("from stopped session")
            return await super().run(req, on_event, run_id)

    task = make_task([("marker", "test -f done.txt && test -f final.txt")], max_cost_usd=0.25)
    source = task.source_path.read_bytes()
    run, _ = make_run(task, LeavesWorkBeforeStreaming({"implement": paid(1.25)}))
    stopped = await run.run()

    assert (stopped.status, stopped.failure_reason) == ("failed", "budget:cost")
    assert stopped.cost_usd == 1.25

    def streaming_stops():
        return [
            event["payload"]
            for event in ledger.events(run.run_id, types=("budget_exceeded",))
            if event["payload"].get("during") == "session"
        ]

    assert streaming_stops() == [{"kind": "cost", "during": "session"}]
    assert git(run.worktree, "status", "--porcelain") == "?? done.txt"
    assert git(run.worktree, "rev-parse", "HEAD") == stopped.base_commit

    assert invoke("retry", run, "--implement")["stage"] == "implement"
    assert task.source_path.read_bytes() == source
    shown = invoke("show", run)
    assert shown["status"] == "resuming"
    assert shown["limits"]["cost_usd"] == {"used": 1.25, "estimate": 0.25, "limit": 2.25}

    def check_retry_commit(cwd):
        assert git(cwd, "show", "HEAD:done.txt") == "from stopped session"
        assert "uncommitted work of" in git(cwd, "log", "-1", "--format=%s")

    adapter = ScriptedPiAdapter(
        {
            "implement": [
                paid(1.0, action=check_retry_commit, files=[("progress.txt", "started")]),
                paid(0.25, files=[("final.txt", "finished but over limit")]),
            ]
        }
    )
    retried = await resume(run, adapter).run()

    assert len(adapter.calls_for("implement")) == 2
    assert (retried.status, retried.failure_reason) == ("failed", "budget:cost")
    assert retried.cost_usd == ledger.get_run(run.run_id)["cost_usd"] == 2.5
    first, at_limit, over_limit = ledger.iterations(run.run_id)
    assert not first["verify_results"] and not over_limit["verify_results"]
    assert at_limit["verify_results"][0]["name"] == "marker" and not at_limit["verify_passed"]
    assert streaming_stops() == [{"kind": "cost", "during": "session"}] * 2


async def test_rework_resets_cost_but_scope_approval_and_pi_events_do_not(
    make_task, make_run, ledger, invoke, resume
):
    task = make_task(paths=("done.txt",), max_cost_usd=0.25)
    run, _ = make_run(
        task,
        ScriptedPiAdapter({"implement": paid(0.75, files=[("done.txt", "first")]), "review": PASS}),
    )
    first = await run.run()
    assert first.pending_approval == "merge" and first.cost_usd == 0.75
    assert invoke("rework", run, "--note", "Extend the fix")["status"] == "resuming"

    request = "SCOPE: extra.txt — completing the fix needs a second file"
    script = paid(0.75, final_text=request, files=[("done.txt", "updated")])
    # The forwarded pi record has the latest ID but is not a hand-back.
    pi_reset = {"type": "run_cost_reset", "cost_before_usd": 100.0}
    script.events.append(PiEvent("run_cost_reset", pi_reset))
    reworker = ScriptedPiAdapter({"implement": script})
    parked = await resume(run, reworker).run()

    assert (parked.status, parked.pending_approval) == ("awaiting_approval", "scope")
    assert parked.cost_usd == 1.5 and parked.scope_request["paths"] == ["extra.txt"]
    assert invoke("approve", run, "--paths", "extra.txt")["status"] == "resuming"
    assert invoke("show", run)["limits"]["cost_usd"] == {
        "used": 1.5,
        "estimate": 0.25,
        "limit": 1.75,
    }

    resumed = resume(run, ScriptedPiAdapter({"implement": paid(0.5, files=[("extra.txt", "ok")])}))
    stopped = await resumed.run()

    assert resumed.guard.cost_limit_usd == 1.75
    assert (stopped.status, stopped.failure_reason, stopped.cost_usd) == (
        "failed",
        "budget:cost",
        2.0,
    )
    resets = ledger.events(run.run_id, types=("run_cost_reset",))
    assert [(event["source"], event["payload"]) for event in resets] == [
        ("helmraiser", {"cost_before_usd": 0.75}),
        ("pi", pi_reset),
    ]


async def test_plan_approval_does_not_reset_cost(make_task, make_run, ledger, invoke, resume):
    task = make_task(policy="approve-plan-first")
    plan = ScriptedPiAdapter(
        {"plan": paid(0.75, final_text="# Plan\n\nCreate done.txt and verify.")}
    )
    run, _ = make_run(task, plan)
    parked = await run.run()
    assert parked.pending_approval == "plan" and parked.cost_usd == 0.75
    assert invoke("approve", run)["status"] == "resuming"
    assert invoke("show", run)["limits"]["cost_usd"]["limit"] == 1.0

    resumed = resume(run, ScriptedPiAdapter({"implement": paid(0.5, files=[("done.txt", "done")])}))
    stopped = await resumed.run()

    assert resumed.guard.cost_limit_usd == 1.0
    assert (stopped.status, stopped.failure_reason, stopped.cost_usd) == (
        "failed",
        "budget:cost",
        1.25,
    )
    assert ledger.events(run.run_id, types=("run_cost_reset",)) == []


async def test_task_cannot_raise_the_global_safety_limit(make_task, make_run, ledger, config):
    task = make_task(max_cost_usd=20)
    text = task.source_path.read_text().replace(
        "budget:\n", "run_cost_ceiling_usd: 100\nbudget:\n  run_cost_ceiling_usd: 100\n"
    )
    task.source_path.write_text(text)
    parsed = parse_task(text, task.source_path, config)
    ledger.upsert_task(parsed, text)
    run, _ = make_run(
        parsed, ScriptedPiAdapter({"implement": paid(1.25, files=[("done.txt", "done")])})
    )

    outcome = await run.run()

    assert run.guard.cost_limit_usd == 1.0
    assert (outcome.status, outcome.failure_reason) == ("failed", "budget:cost")
    assert outcome.cost_usd == 1.25 < parsed.budget.max_cost_usd == 20.0


def test_project_config_refuses_the_global_safety_setting(tmp_project):
    path = tmp_project / ".helmraiser" / "project.toml"
    path.parent.mkdir(exist_ok=True)
    path.write_text("run_cost_ceiling_usd = 100\n")
    with pytest.raises(ValueError, match=r"project\.toml: unknown key\(s\) run_cost_ceiling_usd"):
        load_project_defaults(tmp_project)
