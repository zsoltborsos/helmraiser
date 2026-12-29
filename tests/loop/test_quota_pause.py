"""Quota errors hold one provider and may escalate to a fallback provider."""

from __future__ import annotations

import copy
import json
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from typer.testing import CliRunner

from helmraiser.cli import app, caps_commands, commands, monitor
from helmraiser.config import SUBSCRIPTION_TEMPLATES
from helmraiser.ledger.db import Ledger
from helmraiser.loop.budget import PAUSE_SECONDS
from helmraiser.loop.runner import GovernedRun
from helmraiser.pi.adapter import session_id_for
from helmraiser.pi.protocol import Usage
from helmraiser.task.model import ModelSpec
from tests.conftest import FakePi, configured_test_config
from tests.loop.conftest import FakeClock
from tests.loop.test_evidence_review_merge import SHOTS_MET, verdict_text
from tests.loop.test_review_feedback import SEVERE, _pool_decisions
from tests.loop.test_rework import hand_back_rework
from tests.mocks.scripted_pi_adapter import PiScript, ScriptedPiAdapter

runner = CliRunner()

TASK = """---
id: fix-widget
title: Fix the widget
project: {project}
status: draft
policy: review
isolation: none
{models}{budget}verify:
  - name: marker
    run: test -f done.txt
---
## Goal

Make the widget work.
"""


async def test_quota_escalates_to_fallback_on_another_provider(make_task, make_run, ledger):
    task = make_task()
    task.models["implement"] = ModelSpec.parse("opencode-go/implement")
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(ok=False, error_kind="quota", error_message="429 rate limit hit"),
                PiScript(files=[("done.txt", "ok\n")]),
            ]
        }
    )
    clock = FakeClock(time.time())
    run, sleep = make_run(task, adapter, clock=clock)

    outcome = await run.run()

    assert outcome.status == "awaiting_approval"
    assert outcome.escalated and outcome.iterations == 2
    assert outcome.paused is None and ledger.is_paused() is None
    assert ledger.provider_holds(clock.now) == {
        "opencode-go": {
            "until": clock.now + PAUSE_SECONDS,
            "detail": "429 rate limit hit",
            "manual": False,
        }
    }
    implement_calls = adapter.calls_for("implement")
    assert [call.model.render() for call in implement_calls] == [
        "opencode-go/implement",
        "openai-codex/gpt-6-astra:high",
    ]
    assert implement_calls[1].session_id == f"{run.run_id}-implement-2"
    assert sleep.calls == []
    events = ledger.events(run.run_id)
    assert "provider_held" in [event["type"] for event in events]
    escalated = next(event for event in events if event["type"] == "escalated")
    assert escalated["payload"]["reason"] == "quota"


@pytest.mark.parametrize("fallback", [True, False])
async def test_quota_without_cross_provider_fallback_fails(make_task, make_run, ledger, fallback):
    task = make_task(fallback=fallback)
    adapter = ScriptedPiAdapter(
        {"implement": PiScript(ok=False, error_kind="quota", error_message="429 rate limit hit")}
    )
    clock = FakeClock(time.time())
    run, _ = make_run(task, adapter, clock=clock)

    outcome = await run.run()

    assert outcome.status == "failed"
    assert outcome.failure_reason == "quota: 429 rate limit hit"
    assert outcome.paused is None and ledger.is_paused() is None
    assert ledger.provider_holds(clock.now)["openai-codex"]["until"] == pytest.approx(
        clock.now + PAUSE_SECONDS
    )
    assert len(adapter.calls) == 1


def _set_review_pool(config, *, enabled=True):
    config["routing"]["implement"]["pool"] = {
        "enabled": enabled,
        "entries": [{"model": "opencode-go/implement:high", "weight": 1}],
        "fallback": "openai-codex/fix:high",
        "control_share": 0,
    }


def _review_quota():
    return PiScript(ok=False, error_kind="quota", error_message="429 review quota")


@pytest.mark.parametrize("enabled", [True, False])
async def test_reviewer_park_review_quota(make_task, make_run, ledger, config, enabled):
    _set_review_pool(config, enabled=enabled)
    clock = FakeClock(time.time())
    task = make_task()
    task.models["implement"] = ModelSpec.parse("opencode-go/implement:high")
    adapter = ScriptedPiAdapter(
        {
            "implement": PiScript(files=[("done.txt", "ok\n")], action=lambda _: clock.advance(90)),
            "review": _review_quota(),
        }
    )
    run, _ = make_run(task, adapter, clock=clock)

    outcome = await run.run()

    row = ledger.get_run(run.run_id)
    (held,) = ledger.events(run.run_id, types=("provider_held",))
    until = clock.now + PAUSE_SECONDS
    assert held["payload"] == {
        "provider": "openai-codex",
        "until": until,
        "detail": "429 review quota",
    }
    parked = ledger.events(run.run_id, types=("run_parked",))
    assert len(adapter.calls_for("review")) == 1
    if enabled:
        assert (
            outcome.status == row["status"] == ledger.get_task(task.task_id)["status"] == "resuming"
        )
        assert outcome.failure_reason is row["failure_reason"] is row["ended_at"] is None
        assert row["stage"] == "review" and outcome.pending_approval is None
        assert row["head_commit"] == outcome.head_commit and outcome.head_commit
        assert (Path(row["worktree_path"]) / "done.txt").read_text() == "ok\n"
        assert (
            subprocess.check_output(
                ["git", "rev-parse", row["branch_name"]], cwd=task.project, text=True
            ).strip()
            == row["head_commit"]
        )
        assert parked[0]["payload"] == {
            "stage": "review",
            "provider": "openai-codex",
            "until": until,
            "reason": "quota",
        }
        (end,) = ledger.events(run.run_id, types=("run_end",))
        assert end["payload"] == {
            "status": "resuming",
            "failure_reason": None,
            "active_minutes": 1.5,
        }
        assert run.rundir.summary_md.read_text().splitlines()[0].endswith("— resuming")
    else:
        assert outcome.status == row["status"] == "failed"
        assert outcome.failure_reason == "quota: 429 review quota"
        assert not parked


async def test_reviewer_park_already_held(make_task, make_run, ledger, config):
    _set_review_pool(config)
    clock = FakeClock(time.time())
    until = clock.now + 900
    ledger.hold_provider("openai-codex", until, "already held")
    task = make_task()
    task.models["implement"] = ModelSpec.parse("opencode-go/implement:high")
    adapter = ScriptedPiAdapter({"implement": PiScript(files=[("done.txt", "ok\n")])})
    run, _ = make_run(task, adapter, clock=clock)

    assert (await run.run()).status == "resuming"
    assert adapter.calls_for("review") == [] and run.review_count == 0
    assert not run.rundir.review_directives_md.exists()
    assert ledger.events(run.run_id, types=("provider_held",)) == []
    (parked,) = ledger.events(run.run_id, types=("run_parked",))
    assert parked["payload"] == {
        "stage": "review",
        "provider": "openai-codex",
        "until": until,
        "reason": "held",
    }
    assert ledger.provider_holds(clock.now)["openai-codex"]["until"] == until


@pytest.mark.parametrize("abort_status", ["aborting", "aborted"])
async def test_reviewer_park_abort_during_service_shutdown(
    make_task, make_run, ledger, config, park_clock, monkeypatch, abort_status
):
    _set_review_pool(config)
    task = make_task(policy="auto")
    adapter = ScriptedPiAdapter(
        {"implement": PiScript(files=[("done.txt", "ok\n")]), "review": _review_quota()}
    )
    run, _ = make_run(task, adapter, clock=park_clock)
    stop = run._stop_services
    dropped = []

    def stop_with_abort():
        stop()
        request = run.state.request_abort(run.run_id)
        assert request is not None and request.status == "aborting"
        if abort_status == "aborted":
            run.state.update_run_status(run.run_id, "aborted")
        ledger.append_event(run.run_id, "helmraiser", "host_batch", {"host": "remote"})

    monkeypatch.setattr(run, "_stop_services", stop_with_abort)
    monkeypatch.setattr(
        "helmraiser.loop.runner.drop_remote_run",
        lambda config, project, run_id, hosts, emit: dropped.append((run_id, list(hosts))),
    )
    monkeypatch.setattr("helmraiser.loop.runner.prune_remote_runs", lambda *args: None)
    outcome = await run.run()

    row = ledger.get_run(run.run_id)
    assert outcome.status == row["status"] == ledger.get_task(task.task_id)["status"] == "aborted"
    assert outcome.failure_reason == row["failure_reason"] == "aborted: while parking"
    assert row["ended_at"] is not None and row["stage"] is None
    assert run.state.get_run(run.run_id)["status"] == "aborted"
    assert run.state.get_lock(task.id) is None
    assert ledger.events(run.run_id, types=("run_parked",)) == []
    assert dropped == [(run.run_id, ["remote"])]
    summary = run.rundir.summary_md.read_text()
    assert summary.splitlines()[0].endswith("— aborted")
    assert "- failure: aborted: while parking" in summary
    park_clock.advance(PAUSE_SECONDS)
    assert ledger.next_resumable(config=config) is None


@pytest.fixture
def park_clock(monkeypatch):
    clock = FakeClock(time.time())
    monkeypatch.setattr("helmraiser.ledger.db.time", SimpleNamespace(time=clock))
    return clock


def _resume(run, adapter, clock):
    resumed = GovernedRun.resume(
        run.run_id,
        config=run.config,
        ledger=run.ledger,
        data_dir=run.data_dir,
        adapter_factory=lambda state, isolation: adapter,
        pi_version="fake",
        auth_check=lambda model: None,
        clock=clock,
    )
    assert resumed.claim_resume()
    return resumed


def _expire_review_hold(run, clock):
    assert run.ledger.next_resumable(config=run.config) is None
    clock.advance(PAUSE_SECONDS)
    assert run.ledger.next_resumable(config=run.config)["run_id"] == run.run_id


def _set_pool_models(task):
    task.models["implement"] = ModelSpec.parse("opencode-go/implement:high")
    task.models["fallback"] = ModelSpec.parse("openai-codex/fix:high")


def _inherit_models(task, config, ledger, *roles):
    snapshot = task.source_path.read_text()
    for role in roles:
        model = task.models[role].render()
        line = f"  {role}: {model}\n"
        assert line in snapshot
        snapshot = snapshot.replace(line, "")
        config["profiles"][role] = model
    task.source_path.write_text(snapshot)
    ledger.upsert_task(task, snapshot)


async def test_reviewer_park_records_new_reviewer_after_plan_approval(
    make_task, make_run, config, ledger, park_clock
):
    _set_review_pool(config)
    task = make_task(policy="approve-plan-first")
    _inherit_models(task, config, ledger, "implement", "review")
    planner = ScriptedPiAdapter({"plan": PiScript(final_text="# Plan\nFix the widget.")})
    run, _ = make_run(task, planner, clock=park_clock)
    assert (await run.run()).pending_approval == "plan"
    approval = ledger.pending_approval(run.run_id)
    assert ledger.decide_approval(approval["id"], "approved")
    assert ledger.hand_back(run.run_id, "implement")

    assert ledger.get_run(run.run_id)["model_review"] == task.models["review"].render()
    # The new implementer is the old reviewer; pinning it here would produce self-review.
    config["profiles"]["implement"] = task.models["review"].render()
    new_reviewer = ModelSpec.parse("otherco/new-reviewer:low")
    config["profiles"]["review"] = new_reviewer.render()
    worker = ScriptedPiAdapter(
        {"implement": PiScript(files=[("done.txt", "ok\n")]), "review": _review_quota()}
    )
    assert (await _resume(run, worker, park_clock).run()).status == "resuming"
    (implement,) = worker.calls_for("implement")
    assert implement.model == task.models["review"]
    assert ledger.get_run(run.run_id)["model_review"] == new_reviewer.render()
    (park,) = ledger.events(run.run_id, types=("run_parked",))
    assert park["payload"]["provider"] == "otherco"
    _expire_review_hold(run, park_clock)

    config["profiles"]["review"] = "thirdco/different-reviewer:high"
    reviewer = ScriptedPiAdapter({"review": PiScript(final_text=verdict_text("pass"))})
    outcome = await _resume(run, reviewer, park_clock).run()
    assert outcome.pending_approval == "merge"
    (before,) = worker.calls_for("review")
    (after,) = reviewer.calls
    assert before.model == after.model == new_reviewer
    assert before.model.model != implement.model.model


@pytest.mark.parametrize("evidence_state", ["saved", "missing", "failed"])
async def test_reviewer_park_resume_review_inputs(
    make_task, make_run, config, ledger, park_clock, evidence_state
):
    _set_review_pool(config)
    clock = park_clock
    task = make_task(
        verify=[("marker", "test -f done.txt && echo verified-output")],
        evidence=[
            {
                "name": "shots",
                "run": "echo evidence-output" + ("; exit 1" if evidence_state == "failed" else ""),
                "criteria": "show the recorded result",
            }
        ],
    )
    # Dispatch with an inherited reviewer so today's profile would change it on resume.
    _inherit_models(task, config, ledger, "review")
    adapter = ScriptedPiAdapter(
        {
            "implement": PiScript(files=[("done.txt", "ok\n")], action=lambda _: clock.advance(60)),
            "review": _review_quota(),
        }
    )
    run, _ = make_run(task, adapter, clock=clock)
    parked = await run.run()
    assert parked.status == "resuming"
    if evidence_state == "missing":
        with closing(sqlite3.connect(ledger.db_path)) as conn, conn:
            conn.execute(
                "DELETE FROM run_events WHERE run_id = ? AND type = 'evidence_result'",
                (run.run_id,),
            )
        assert ledger.evidence(run.run_id)[0]["name"] == "shots"

    step_types = ("iteration_start", "verify_result", "evidence_result")
    previous_steps = ledger.events(run.run_id, types=step_types)
    config["profiles"]["review"] = "otherco/new-reviewer:low"
    config["routing"]["implement"]["pool"]["enabled"] = False
    _expire_review_hold(run, clock)
    reviewer = ScriptedPiAdapter(
        {"review": PiScript(final_text=verdict_text("pass", evidence_checks=SHOTS_MET))}
    )
    resumed = _resume(run, reviewer, clock)
    outcome = await resumed.run()

    assert outcome.status == "awaiting_approval", outcome.failure_reason
    assert outcome.run_id == parked.run_id and outcome.worktree_path == parked.worktree_path
    assert outcome.head_commit == parked.head_commit and outcome.minutes == 1.0
    assert outcome.pending_approval == "merge"
    assert outcome.verdict["verdict"] == ("uncertain" if evidence_state == "failed" else "pass")
    (review,) = reviewer.calls
    assert review.stage == "review" and review.model == task.models["review"]
    assert review.session_id == session_id_for(run.run_id, "review")
    for text in ("verified-output", "evidence-output", "show the recorded result"):
        assert f"\n{text}" in review.prompt or f": {text}" in review.prompt
    (resume,) = ledger.events(run.run_id, types=("run_resume",))
    assert resume["payload"]["from"] == "park"
    more_steps = ledger.events(run.run_id, types=step_types)[len(previous_steps) :]
    if evidence_state == "missing":
        assert resume["payload"]["stage"] == "verify"
        assert [e["type"] for e in more_steps] == ["verify_result", "evidence_result"]
    else:
        assert resume["payload"]["stage"] == "review"
        assert more_steps == []
        assert outcome.evidence_results == parked.evidence_results


@pytest.mark.parametrize("change", ["committed", "dirty", "untracked"])
async def test_reviewer_park_reverifies_changed_worktree(
    make_task, make_run, config, ledger, park_clock, change
):
    _set_review_pool(config)
    task = make_task(
        verify=[("marker", "if test -f added.txt; then cat added.txt; else cat done.txt; fi")]
    )
    adapter = ScriptedPiAdapter(
        {
            "implement": PiScript(files=[("done.txt", "original-marker\n")]),
            "review": _review_quota(),
        }
    )
    run, _ = make_run(task, adapter, clock=park_clock)
    parked = await run.run()
    assert parked.status == "resuming" and parked.head_commit
    worktree = Path(parked.worktree_path)
    if change == "untracked":
        subprocess.run(
            ["git", "config", "--local", "status.showUntrackedFiles", "no"],
            cwd=worktree,
            check=True,
        )
        (worktree / "added.txt").write_text("changed-marker\n")
        assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=worktree)
    else:
        (worktree / "done.txt").write_text("changed-marker\n")
    if change == "committed":
        subprocess.run(["git", "commit", "-am", "edit while parked"], cwd=worktree, check=True)
        head = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=worktree, text=True
        ).strip()
        assert head != parked.head_commit

    _expire_review_hold(run, park_clock)
    reviewer = ScriptedPiAdapter({"review": PiScript(final_text=verdict_text("pass"))})
    outcome = await _resume(run, reviewer, park_clock).run()

    assert outcome.status == "awaiting_approval", outcome.failure_reason
    assert outcome.head_commit != parked.head_commit
    if change == "committed":
        assert outcome.head_commit == head
    elif change == "untracked":
        assert (
            subprocess.check_output(["git", "show", "HEAD:added.txt"], cwd=worktree, text=True)
            == "changed-marker\n"
        )
    (resume,) = ledger.events(run.run_id, types=("run_resume",))
    assert (resume["payload"]["from"], resume["payload"]["stage"]) == ("park", "verify")
    verify = ledger.events(run.run_id, types=("verify_result",))[-1]
    assert verify["id"] > resume["id"] and verify["stage"] == "verify"
    assert verify["payload"]["results"][0]["tail"].strip() == "changed-marker"
    (review,) = reviewer.calls
    assert review.stage == "review" and "\nchanged-marker\n" in review.prompt
    assert "\n+changed-marker\n" in review.prompt


async def test_reviewer_park_duplicate_evidence_cannot_hide_failure(
    make_task, make_run, config, ledger, park_clock
):
    _set_review_pool(config)
    task = make_task(
        policy="auto",
        evidence=[
            {"name": "shots", "run": "echo first-failed; exit 1", "criteria": "first check"},
            {"name": "shots", "run": "echo second-passed", "criteria": "second check"},
        ],
    )
    adapter = ScriptedPiAdapter(
        {"implement": PiScript(files=[("done.txt", "ok\n")]), "review": _review_quota()}
    )
    run, _ = make_run(task, adapter, clock=park_clock)
    assert (await run.run()).status == "resuming"
    _expire_review_hold(run, park_clock)

    reviewer = ScriptedPiAdapter(
        {"review": PiScript(final_text=verdict_text("pass", evidence_checks=SHOTS_MET))}
    )
    outcome = await _resume(run, reviewer, park_clock).run()
    assert outcome.status == "awaiting_approval" and outcome.pending_approval == "merge"
    assert outcome.verdict["verdict"] == "uncertain"
    assert outcome.verdict["forced"] == "evidence not ok: shots"
    assert [(r["name"], r["ok"], r["criteria"]) for r in outcome.evidence_results] == [
        ("shots", False, "first check"),
        ("shots", True, "second check"),
    ]
    (review,) = reviewer.calls
    assert "first-failed" in review.prompt and "second-passed" in review.prompt
    (resume,) = ledger.events(run.run_id, types=("run_resume",))
    assert (resume["payload"]["from"], resume["payload"]["stage"]) == ("park", "verify")


@pytest.mark.parametrize("during_fix_review", [False, True])
async def test_reviewer_park_resume_pool_feedback(
    make_task, make_run, config, ledger, park_clock, during_fix_review
):
    _set_review_pool(config)
    config["review_feedback_rounds"] = 1
    task = make_task()
    _set_pool_models(task)
    findings = PiScript(final_text=verdict_text("concerns", SEVERE))
    fix = PiScript(files=[("done.txt", "fixed\n")])
    adapter = ScriptedPiAdapter(
        {
            "implement": [PiScript(files=[("done.txt", "initial\n")]), fix],
            "review": [findings, _review_quota()] if during_fix_review else _review_quota(),
        }
    )
    run, _ = make_run(task, adapter, clock=park_clock, routing_decisions=_pool_decisions(task))
    parked = await run.run()
    assert parked.status == "resuming"
    assert parked.review_rounds == int(during_fix_review)

    _expire_review_hold(run, park_clock)
    reviewer = ScriptedPiAdapter({"implement": fix, "review": findings})
    resumed = _resume(run, reviewer, park_clock)
    outcome = await resumed.run()

    assert outcome.status == "awaiting_approval", outcome.failure_reason
    assert outcome.review_rounds == 1 and outcome.escalated and outcome.iterations == 2
    (feedback,) = ledger.events(run.run_id, types=("review_feedback",))
    assert feedback["payload"]["round"] == 1
    assert feedback["payload"]["model"] == task.models["fallback"].render()
    assert feedback["session_id"] == session_id_for(run.run_id, "implement", 2)
    attempts = reviewer.calls_for("implement")
    reviews = [r.session_id for r in reviewer.calls_for("review")]
    second_review = session_id_for(run.run_id, "review", 2)
    if during_fix_review:
        assert attempts == [] and reviews == [second_review]
        assert resumed.implement_attempt == 2 and resumed.implement_model == task.models["fallback"]
        assert outcome.head_commit == parked.head_commit
    else:
        (attempt,) = attempts
        assert attempt.model == task.models["fallback"] and attempt.attempt == 2
        assert attempt.session_id == feedback["session_id"]
        assert reviews == [session_id_for(run.run_id, "review"), second_review]
        assert outcome.head_commit != parked.head_commit


async def test_reviewer_park_resume_spent_rework_allowance(
    make_task, make_run, config, ledger, park_clock, monkeypatch
):
    _set_review_pool(config)
    config["run_cost_ceiling_usd"] = 1.0
    monkeypatch.setattr(monitor, "load_config", lambda: config)
    task = make_task(max_iterations=1)
    adapter = ScriptedPiAdapter(
        {
            "implement": PiScript(
                files=[("done.txt", "initial\n")],
                action=lambda _: park_clock.advance(60),
                usage=Usage(cost_usd=0.75),
            ),
            "review": PiScript(final_text=verdict_text("pass")),
        }
    )
    run, _ = make_run(task, adapter, clock=park_clock)
    assert (await run.run()).status == "awaiting_approval"
    hand_back_rework(ledger, run.run_id, task)
    reworker = ScriptedPiAdapter(
        {
            "implement": PiScript(
                files=[("done.txt", "reworked\n")],
                action=lambda _: park_clock.advance(120),
                usage=Usage(cost_usd=0.75),
            ),
            "review": _review_quota(),
        }
    )
    parked = await _resume(run, reworker, park_clock).run()
    assert parked.status == "resuming" and parked.cost_usd == 1.5
    # A second quota response must not lose the recovered rework allowance or charge the wait.
    _expire_review_hold(run, park_clock)
    assert (await _resume(run, reworker, park_clock).run()).status == "resuming"
    _expire_review_hold(run, park_clock)
    reviewer = ScriptedPiAdapter({"review": PiScript(final_text=verdict_text("concerns", SEVERE))})
    resumed = _resume(run, reviewer, park_clock)
    outcome = await resumed.run()

    assert outcome.status == "awaiting_approval", outcome.failure_reason
    assert outcome.iterations == resumed.rework_ceiling == 2
    assert resumed.guard.cost_limit_usd == 1.75
    assert outcome.review_rounds == 0 and outcome.minutes == 3.0
    (review,) = reviewer.calls
    assert review.stage == "review" and review.session_id == session_id_for(run.run_id, "review", 2)
    assert [a["decision"] for a in ledger.approvals(run.run_id)] == ["rework", "pending"]
    resumes = [e["payload"] for e in ledger.events(run.run_id, types=("run_resume",))]
    assert [(e["from"], e["rework_round"]) for e in resumes] == [
        ("rework", 1),
        ("park", 1),
        ("park", 1),
    ]
    shown = runner.invoke(app, ["show", run.run_id, "--json", "--data-dir", str(run.data_dir)])
    assert shown.exit_code == 0, shown.output
    limits = json.loads(shown.stdout)["limits"]
    assert limits["cost_usd"] == {"used": 1.5, "estimate": task.budget.max_cost_usd, "limit": 1.75}
    assert limits["iterations"] == {
        "used": 2,
        "limit": 2,
        "limit_source": "rework_allowance",
    }


@pytest.mark.parametrize("feedback", [False, True])
async def test_reviewer_park_held_fallback_does_not_park(
    make_task, make_run, config, ledger, park_clock, feedback
):
    _set_review_pool(config)
    task = make_task([("marker", "test -f done.txt && echo report > report.tmp")], max_iterations=1)
    _set_pool_models(task)
    until = park_clock.now + 900
    reviewed = []

    def hold_fallback(path):
        assert (path / "report.tmp").read_text() == "report\n"
        reviewed.append(
            subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()
        )
        ledger.hold_provider("openai-codex", until, "fallback unavailable")

    if feedback:
        implement = PiScript(files=[("done.txt", "reviewed\n")])
        review = PiScript(final_text=verdict_text("concerns", SEVERE), action=hold_fallback)
    else:
        ledger.hold_provider("openai-codex", until, "fallback unavailable")
        implement = PiScript(files=[("wrong.txt", "fails verify\n")])
        review = PiScript()
    adapter = ScriptedPiAdapter({"implement": implement, "review": review})
    run, _ = make_run(task, adapter, clock=park_clock, routing_decisions=_pool_decisions(task))
    outcome = await run.run()

    (call,) = adapter.calls_for("implement")
    assert call.model == task.models["implement"]
    assert ledger.events(run.run_id, types=("run_parked", "provider_held")) == []
    assert ledger.provider_holds(park_clock.now)["openai-codex"]["until"] == until
    if feedback:
        assert outcome.status == "awaiting_approval" and outcome.head_commit == reviewed[0]
        assert outcome.verdict["findings"] == SEVERE
        assert len(adapter.calls_for("review")) == 1
        (abandoned,) = ledger.events(run.run_id, types=("review_round_abandoned",))
        assert abandoned["payload"] == {
            "round": 1,
            "reason": "quota: fallback unavailable",
            "ref": None,
            "commit": None,
            "failed_steps": [],
        }
    else:
        assert (
            outcome.status == "failed" and outcome.failure_reason == "quota: fallback unavailable"
        )
        assert adapter.calls_for("review") == []


@pytest.fixture
def cli_config(monkeypatch: pytest.MonkeyPatch) -> dict:
    config = configured_test_config()
    config["subscriptions"] = copy.deepcopy(SUBSCRIPTION_TEMPLATES)
    monkeypatch.setattr(commands, "load_config", lambda: config)
    monkeypatch.setattr(caps_commands, "load_config", lambda: config)
    monkeypatch.setattr(commands, "get_intake_adapter", lambda config: None)
    return config


def _queue_task(
    tmp_project: Path, data_dir: Path, budget: str = "", *, models: dict | None = None
) -> str:
    path = tmp_project / "topics" / "fix-widget.md"
    path.parent.mkdir(exist_ok=True)
    model_block = yaml.safe_dump({"models": models}) if models else ""
    path.write_text(
        TASK.format(project=tmp_project, budget=budget, models=model_block), encoding="utf-8"
    )
    result = runner.invoke(
        app, ["intake", str(path), "--yes", "--json", "--data-dir", str(data_dir)]
    )
    assert result.exit_code == 0, result.output
    return str(json.loads(result.output)["task_id"])


def test_work_fails_without_pausing_when_pi_reports_quota(
    tmp_project: Path, data_dir: Path, fake_pi: FakePi, cli_config: dict
):
    task_id = _queue_task(tmp_project, data_dir)
    fake_pi.write_script(
        {"default": {"stop_reason": "error", "error_message": "429 Too Many Requests"}}
    )

    result = runner.invoke(app, ["work", "--once", "--json", "--data-dir", str(data_dir)])

    assert result.exit_code == 1, result.output
    lines = [json.loads(line) for line in result.output.strip().splitlines()]
    outcome = lines[0]
    assert outcome["status"] == "failed" and outcome["failure_reason"].startswith("quota:")
    assert lines[-1]["paused"] is None
    summary = lines[-1]["summary"]
    assert summary["counts"]["failed"] == 1
    assert summary["paused"] is None
    assert "openai-codex" in summary["held_providers"]
    ledger = Ledger(data_dir / "helmraiser.db")
    assert ledger.is_paused() is None
    assert "openai-codex" in ledger.provider_holds(time.time())
    assert ledger.get_task(task_id)["status"] == "failed"
    # Exactly one implement spawn; no 30 s retry for quota.
    assert [c["session_id"] for c in fake_pi.calls() if c["session_id"]] == [
        f"{outcome['run_id']}-implement"
    ]


@pytest.mark.parametrize("as_json", [True, False])
def test_reviewer_park_work_summary(
    tmp_project, data_dir, fake_pi, cli_config, monkeypatch, as_json
):
    _set_review_pool(cli_config)
    models = {"implement": "opencode-go/implement:high", "review": "openai-codex/check:high"}
    task_id = _queue_task(tmp_project, data_dir, models=models)
    adapter = ScriptedPiAdapter(
        {
            "implement": PiScript(files=[("done.txt", "ok\n")]),
            "review": _review_quota(),
        }
    )
    monkeypatch.setattr(
        commands, "make_adapter_factory", lambda config: lambda state, isolation: adapter
    )
    argv = ["work", "--once", "--data-dir", str(data_dir)]
    if as_json:
        argv.append("--json")
    result = runner.invoke(app, argv)

    assert result.exit_code == 0, result.output
    assert [call.stage for call in adapter.calls] == ["implement", "review"]
    if as_json:
        outcome, batch = [json.loads(line) for line in result.output.strip().splitlines()]
        assert outcome["status"] == "resuming" and outcome["task_id"] == task_id
        assert batch["summary"]["counts"]["resuming"] == 1
    else:
        assert "Batch: 1 run — 1 resuming" in result.output


def test_work_exits_3_when_already_paused(
    tmp_project: Path, data_dir: Path, fake_pi: FakePi, cli_config: dict
):
    _queue_task(tmp_project, data_dir)
    Ledger(data_dir / "helmraiser.db").pause_queue("manual")
    result = runner.invoke(app, ["work", "--data-dir", str(data_dir)])
    assert result.exit_code == 3
    assert "paused" in result.output.lower() and "manual" in result.output
    assert fake_pi.calls() == []


def test_work_skips_held_provider_and_runs_next_provider(
    tmp_project: Path,
    tmp_path: Path,
    data_dir: Path,
    fake_pi: FakePi,
    cli_config: dict,
    git_init,
):
    _use_go_profiles(cli_config)
    # This task must keep its provider when profiles change for the next task.
    skipped_task = _queue_task(tmp_project, data_dir, models=cli_config["profiles"])
    other = tmp_path / "other-provider"
    other.mkdir()
    git_init(other)
    cli_config["profiles"] = configured_test_config()["profiles"]
    codex_task = _queue_task(other, data_dir)
    ledger = Ledger(data_dir / "helmraiser.db")
    until = time.time() + 600
    ledger.hold_provider("opencode-go", until, "quota exhausted")
    fake_pi.write_script({"default": {"files": [["done.txt", "ok\n"]]}})

    result = runner.invoke(app, ["work", "--once", "--json", "--data-dir", str(data_dir)])

    assert result.exit_code == 0, result.output
    skipped, outcome, batch = [json.loads(line) for line in result.output.strip().splitlines()]
    assert skipped == {
        "skipped": skipped_task,
        "reason": "quota:opencode-go",
        "until": until,
    }
    assert ledger.get_run(outcome["run_id"])["task_id"] == codex_task
    assert batch["summary"]["skipped_task_ids"] == [skipped_task]
    assert "opencode-go" in batch["summary"]["held_providers"]


def test_manual_hold_skips_implement_provider(
    tmp_project: Path, data_dir: Path, fake_pi: FakePi, cli_config: dict
):
    models = {"implement": "opencode-go/implement", "review": "openai-codex/check"}
    task_id = _queue_task(tmp_project, data_dir, models=models)
    ledger = Ledger(data_dir / "helmraiser.db")
    until = time.time() + 600
    ledger.hold_provider("opencode-go", until, "saving for eval", manual=True)

    result = runner.invoke(app, ["work", "--once", "--json", "--data-dir", str(data_dir)])

    assert result.exit_code == 0, result.output
    skipped, batch = [json.loads(line) for line in result.output.strip().splitlines()]
    assert skipped == {"skipped": task_id, "reason": "quota:opencode-go", "until": until}
    assert batch["summary"]["skipped_task_ids"] == [task_id]
    assert ledger.get_task(task_id)["status"] == "queued"
    assert fake_pi.calls() == []


def test_work_skips_task_whose_review_provider_is_held(
    tmp_project: Path, data_dir: Path, fake_pi: FakePi, cli_config: dict
):
    cli_config["profiles"]["implement"]["model"] = "opencode-go/implement"
    task_id = _queue_task(tmp_project, data_dir)
    ledger = Ledger(data_dir / "helmraiser.db")
    ledger.hold_provider("openai-codex", time.time() + 600, "quota exhausted")

    result = runner.invoke(app, ["work", "--once", "--json", "--data-dir", str(data_dir)])

    assert result.exit_code == 0, result.output
    skipped = json.loads(result.output.strip().splitlines()[0])
    assert skipped["skipped"] == task_id and skipped["reason"] == "quota:openai-codex"
    assert fake_pi.calls() == []


def test_expired_hold_no_longer_blocks(
    tmp_project: Path, data_dir: Path, fake_pi: FakePi, cli_config: dict
):
    _use_go_profiles(cli_config)
    _queue_task(tmp_project, data_dir)
    ledger = Ledger(data_dir / "helmraiser.db")
    ledger.hold_provider("opencode-go", time.time() - 1, "quota exhausted")
    fake_pi.write_script({"default": {"files": [["done.txt", "ok\n"]]}})

    result = runner.invoke(app, ["work", "--once", "--json", "--data-dir", str(data_dir)])

    assert result.exit_code == 0, result.output
    assert any(call["session_id"].endswith("-implement") for call in fake_pi.calls())
    assert ledger.provider_holds(time.time()) == {}


def _use_go_profiles(config: dict) -> None:
    for name in ("implement", "fallback", "review"):
        config["profiles"][name]["model"] = f"opencode-go/{name}"


def _seed_go_spend(ledger: Ledger, task_id: str, project: Path, cost: float = 5.0) -> float:
    started = time.time() - 60
    ledger.create_run(
        {
            "run_id": "prior",
            "task_id": task_id,
            "project": str(project),
            "status": "landed",
            "policy": "review",
            "isolation": "none",
            "model_implement": "opencode-go/implement",
            "model_review": "opencode-go/review",
            "pi_version": "0.87.1",
            "cost_usd": cost,
            "started_at": started,
            "ended_at": started,
        }
    )
    return started


def test_work_skips_task_at_stop_at_and_runs_codex_task(
    tmp_project: Path,
    tmp_path: Path,
    data_dir: Path,
    fake_pi: FakePi,
    cli_config: dict,
    git_init,
):
    cli_config["subscriptions"]["opencode-go"]["stop_at"] = 0.9
    _use_go_profiles(cli_config)
    # This task must keep its provider when profiles change for the next task.
    task_id = _queue_task(tmp_project, data_dir, models=cli_config["profiles"])
    ledger = Ledger(data_dir / "helmraiser.db")
    # Unknown go model: default $15 monthly, 5h share 0.2 -> $3 allowance.
    # $2.85 is 95% of it.
    started = _seed_go_spend(ledger, task_id, tmp_project, cost=2.85)
    other = tmp_path / "other"
    other.mkdir()
    git_init(other)
    cli_config["profiles"] = configured_test_config()["profiles"]
    codex_task = _queue_task(other, data_dir)
    fake_pi.write_script({"default": {"files": [["done.txt", "ok\n"]]}})

    result = runner.invoke(app, ["work", "--once", "--json", "--data-dir", str(data_dir)])

    assert result.exit_code == 0, result.output
    skipped, outcome, _summary = [json.loads(line) for line in result.output.strip().splitlines()]
    assert skipped["skipped"] == task_id
    assert skipped["reason"] == "usage:opencode-go:5h"
    assert skipped["until"] == pytest.approx(started + 5 * 3600)
    assert ledger.is_paused() is None
    assert ledger.get_run(outcome["run_id"])["task_id"] == codex_task
    # The batch summary carries the usage warning for the 95% window.
    assert any(
        w.startswith("opencode-go 5h usage 95% (warn at 80%)")
        for w in _summary["summary"]["warnings"]
    )


def test_work_runs_go_task_at_95_percent_without_stop_at(
    tmp_project: Path, data_dir: Path, fake_pi: FakePi, cli_config: dict
):
    _use_go_profiles(cli_config)
    task_id = _queue_task(tmp_project, data_dir)
    _seed_go_spend(Ledger(data_dir / "helmraiser.db"), task_id, tmp_project, cost=2.85)
    fake_pi.write_script({"default": {"files": [["done.txt", "ok\n"]]}})

    result = runner.invoke(app, ["work", "--once", "--json", "--data-dir", str(data_dir)])

    assert result.exit_code == 0, result.output
    assert any(call["session_id"].endswith("-implement") for call in fake_pi.calls())


def test_go_task_under_stop_at_runs(
    tmp_project: Path, data_dir: Path, fake_pi: FakePi, cli_config: dict
):
    cli_config["subscriptions"]["opencode-go"]["stop_at"] = 0.9
    _use_go_profiles(cli_config)
    # $1 task budget: 5h projection is 1/3 of the $3 window allowance.
    task_id = _queue_task(tmp_project, data_dir, budget="budget: {max_cost_usd: 1.0}\n")
    _seed_go_spend(Ledger(data_dir / "helmraiser.db"), task_id, tmp_project, cost=0.5)
    fake_pi.write_script({"default": {"files": [["done.txt", "ok\n"]]}})

    result = runner.invoke(app, ["work", "--once", "--json", "--data-dir", str(data_dir)])

    assert result.exit_code == 0, result.output
    assert any(call["session_id"].endswith("-implement") for call in fake_pi.calls())


@pytest.mark.parametrize("override", ["switch", "flag"])
def test_caps_overrides_allow_work(
    tmp_project: Path,
    data_dir: Path,
    fake_pi: FakePi,
    cli_config: dict,
    override: str,
):
    cli_config["subscriptions"]["opencode-go"]["stop_at"] = 0.9
    _use_go_profiles(cli_config)
    task_id = _queue_task(tmp_project, data_dir)
    ledger = Ledger(data_dir / "helmraiser.db")
    _seed_go_spend(ledger, task_id, tmp_project)
    fake_pi.write_script({"default": {"files": [["done.txt", "ok\n"]]}})
    args = ["work", "--once", "--json", "--data-dir", str(data_dir)]
    if override == "switch":
        changed = runner.invoke(app, ["caps", "off", "--json", "--data-dir", str(data_dir)])
        assert json.loads(changed.output)["enforced"] is False
    else:
        args.insert(2, "--no-caps")

    result = runner.invoke(app, args)

    assert result.exit_code == 0, result.output
    assert any(call["session_id"].endswith("-implement") for call in fake_pi.calls())
    assert ledger.caps_switch() == ("off" if override == "switch" else None)


def _never_startable_config(config: dict, projection_usd: float) -> None:
    """A $15-limit model (the default), default window shares, stop_at 0.7."""
    config["subscriptions"]["opencode-go"]["stop_at"] = 0.7
    config["subscriptions"]["opencode-go"]["projection_usd"] = projection_usd
    _use_go_profiles(config)


def _write_task(tmp_project: Path) -> Path:
    path = tmp_project / "topics" / "fix-widget.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(TASK.format(project=tmp_project, budget="", models=""), encoding="utf-8")
    return path


def test_work_says_a_never_startable_task_will_never_start(
    tmp_project: Path, data_dir: Path, fake_pi: FakePi, cli_config: dict
):
    _never_startable_config(cli_config, projection_usd=1.0)
    task_id = _queue_task(tmp_project, data_dir)
    # Raised after queueing: $5 / ($15 * 0.2) = 167% of the 5h window at zero usage.
    cli_config["subscriptions"]["opencode-go"]["projection_usd"] = 5.0

    result = runner.invoke(app, ["work", "--once", "--json", "--data-dir", str(data_dir)])

    assert result.exit_code == 0, result.output
    skipped = json.loads(result.output.strip().splitlines()[0])
    assert skipped["skipped"] == task_id
    assert skipped["reason"] == "never_startable:opencode-go:5h"
    assert "until" not in skipped
    assert skipped["model"] == "opencode-go/implement"
    assert skipped["projected"] == pytest.approx(1.6667)
    assert fake_pi.calls() == []

    text = runner.invoke(app, ["work", "--once", "--data-dir", str(data_dir)])
    assert f"skipped {task_id}: never_startable:opencode-go:5h: will never start" in text.output


def test_intake_refuses_a_never_startable_task_when_caps_are_enforced(
    tmp_project: Path, data_dir: Path, cli_config: dict
):
    _never_startable_config(cli_config, projection_usd=5.0)
    path = _write_task(tmp_project)

    result = runner.invoke(app, ["intake", str(path), "--yes", "--data-dir", str(data_dir)])

    assert result.exit_code != 0
    for part in (
        "refusing to queue fix-widget",
        "never_startable:opencode-go:5h",
        "opencode-go/implement",
        "167%",
        "stop_at 70%",
        "projection_usd",
    ):
        assert part in result.output
    assert Ledger(data_dir / "helmraiser.db").list_tasks(status="queued") == []

    proposed = runner.invoke(
        app, ["intake", str(path), "--propose", "--json", "--data-dir", str(data_dir)]
    )
    assert proposed.exit_code == 0, proposed.output
    notes = json.loads(proposed.output)["notes"]
    assert any(
        n.startswith("never_startable:opencode-go:5h: will never start")
        and n.endswith("intake --yes will refuse it")
        for n in notes
    )


def test_intake_queues_at_the_default_projection(
    tmp_project: Path, data_dir: Path, cli_config: dict
):
    _never_startable_config(cli_config, projection_usd=1.0)

    task_id = _queue_task(tmp_project, data_dir)

    assert Ledger(data_dir / "helmraiser.db").get_task(task_id)["status"] == "queued"


def test_intake_warns_about_a_never_startable_task_when_caps_are_off(
    tmp_project: Path, data_dir: Path, cli_config: dict
):
    _never_startable_config(cli_config, projection_usd=5.0)
    changed = runner.invoke(app, ["caps", "off", "--json", "--data-dir", str(data_dir)])
    assert json.loads(changed.output)["enforced"] is False
    path = _write_task(tmp_project)

    result = runner.invoke(
        app, ["intake", str(path), "--yes", "--json", "--data-dir", str(data_dir)]
    )

    assert result.exit_code == 0, result.output
    out = json.loads(result.output)
    assert out["status"] == "queued"
    assert any(
        n.startswith("never_startable:opencode-go:5h (caps are not enforced") for n in out["notes"]
    )


def test_status_lists_never_startable_tasks(
    tmp_project: Path, data_dir: Path, cli_config: dict, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(monitor, "load_config", lambda: cli_config)
    _never_startable_config(cli_config, projection_usd=1.0)
    task_id = _queue_task(tmp_project, data_dir)

    quiet = json.loads(runner.invoke(app, ["status", "--json", "--data-dir", str(data_dir)]).output)
    assert quiet["never_startable"] == []

    cli_config["subscriptions"]["opencode-go"]["projection_usd"] = 5.0
    out = json.loads(runner.invoke(app, ["status", "--json", "--data-dir", str(data_dir)]).output)
    [row] = out["never_startable"]
    assert row["task_id"] == task_id and row["id"] == "fix-widget"
    assert row["reason"] == "never_startable:opencode-go:5h"
    assert row["stop_at"] == 0.7 and row["projection_usd"] == 5.0
    assert row["text"].startswith("will never start")

    text = runner.invoke(app, ["status", "--data-dir", str(data_dir)])
    # Rich wraps the long line; compare without whitespace.
    assert f"Neverstarts:{task_id}:willneverstart" in "".join(text.output.split())

    runner.invoke(app, ["caps", "off", "--json", "--data-dir", str(data_dir)])
    off = json.loads(runner.invoke(app, ["status", "--json", "--data-dir", str(data_dir)]).output)
    assert off["never_startable"] == []
