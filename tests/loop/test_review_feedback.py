from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest

from helmraiser.ledger.db import Ledger
from helmraiser.loop import runner
from helmraiser.loop.prompts import review_feedback_prompt
from helmraiser.loop.report import build_report, render_report
from helmraiser.loop.routing import pool_settings
from helmraiser.loop.runner import GovernedRun
from helmraiser.pi.protocol import Usage
from tests.loop.test_evidence_review_merge import EVIDENCE, SHOTS_MET, _git, verdict_text
from tests.mocks.scripted_pi_adapter import PiScript, ScriptedPiAdapter

SEVERE = [{"severity": "severe", "file": "done.txt", "line": 1, "note": "race remains"}]
MINOR = [{"severity": "minor", "file": "done.txt", "line": 2, "note": "clarify output"}]

FEEDBACK_OPENING = (
    "The independent review found issues. Fix every finding below, add a regression test "
    "for each where feasible, stay within the task's scope, and commit the fix."
)


def _pool_decisions(task):
    model = task.models["implement"].render()
    return [
        {
            "lever": "implement",
            "from": model,
            "to": model,
            "reason": "pool_selected",
            "headroom": {},
            "pool": {"outcome": "pool_selected"},
        }
    ]


@pytest.mark.parametrize(
    "findings,sections",
    [
        (SEVERE, "\n\n## Severe findings\n- done.txt:1: race remains"),
        (MINOR, "\n\n## Minor findings\n- done.txt:2: clarify output"),
        (
            MINOR + SEVERE,
            "\n\n## Severe findings\n- done.txt:1: race remains"
            "\n\n## Minor findings\n- done.txt:2: clarify output",
        ),
    ],
    ids=["severe", "minor", "mixed"],
)
def test_review_feedback_prompt_requires_every_finding(findings, sections):
    prompt = review_feedback_prompt(findings)
    assert prompt == FEEDBACK_OPENING + sections
    assert ("## Severe findings" in prompt) == (SEVERE[0] in findings)
    assert ("## Minor findings" in prompt) == (MINOR[0] in findings)
    assert "optional" not in prompt


def test_review_feedback_prompt_marks_only_recognized_origins():
    findings = [
        {**MINOR[0], "origin": "pre-existing"},
        {**SEVERE[0], "origin": "regression"},
        {"severity": "minor", "file": "a.py", "line": 3, "note": "clarify error"},
        {"severity": "severe", "note": "drops rows", "origin": "unknown"},
        {"severity": "minor", "file": "b.py", "line": 4, "note": "typo", "origin": ["regression"]},
    ]
    assert review_feedback_prompt(findings) == (
        FEEDBACK_OPENING + "\n\n## Severe findings\n"
        "- done.txt:1 (regression): race remains\n"
        "- ?:?: drops rows\n\n"
        "## Minor findings\n"
        "- done.txt:2 (pre-existing): clarify output\n"
        "- a.py:3: clarify error\n"
        "- b.py:4: typo"
    )


def test_review_feedback_prompt_without_findings():
    assert review_feedback_prompt([]) == FEEDBACK_OPENING


def test_pool_review_fix_config():
    pool = {
        "enabled": True,
        "entries": [{"model": "pool-provider/model", "weight": 1}],
        "fallback": "fallback-provider/model",
    }
    config = {"routing": {"implement": {"pool": pool}}}
    assert pool_settings(config).fix_minor is True
    pool["fix_minor"] = False
    assert pool_settings(config).fix_minor is False
    for invalid in ("true", 1, None):
        pool["fix_minor"] = invalid
        with pytest.raises(ValueError, match=r"pool\.fix_minor must be a boolean"):
            pool_settings(config)


async def test_pool_review_fix_severe_uses_fresh_fallback(make_task, make_run, ledger):
    task = make_task(max_iterations=3, paths=("done.txt",))
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(files=[("done.txt", "first\n")]),
                PiScript(files=[("done.txt", "fallback fix\n")]),
            ],
            "review": PiScript(final_text=verdict_text("concerns", SEVERE)),
        }
    )
    run, _ = make_run(task, adapter, routing_decisions=_pool_decisions(task))

    outcome = await run.run()

    assert outcome.status == "awaiting_approval"
    assert outcome.review_rounds == 1 and outcome.escalated
    assert outcome.verdict["findings"] == SEVERE
    assert len(adapter.calls_for("review")) == 2
    initial, fix = adapter.calls_for("implement")
    assert initial.model == task.models["implement"]
    assert fix.model == task.models["fallback"] and fix.attempt == 2
    assert fix.session_id == f"{run.run_id}-implement-2"
    for text in (
        "## Allowed paths\n\n- `done.txt`",
        task.body.strip(),
        "## Acceptance",
        "- marker: `test -f done.txt`",
        f"Start by reading the run's diff (`git diff {outcome.base_commit}`)",
        "Simplify the code added by this run where that preserves behaviour",
        "Stay within the task's allowed paths",
        "Do not refactor code outside the diff",
        "Never weaken, remove, or skip an assertion or test",
        review_feedback_prompt(SEVERE),
    ):
        assert text in fix.prompt
    assert "could not make verify pass" not in fix.prompt
    assert ledger.get_run(run.run_id)["escalated"] == 1
    (event,) = ledger.events(run.run_id, types=("escalated",))
    assert event["payload"] == {
        "reason": "pool_review",
        "model": task.models["fallback"].render(),
        "max_iterations": 2,
    }
    assert "escalated to fallback" in run.rundir.summary_md.read_text()


@pytest.mark.parametrize(
    "fix_minor,verdict,findings,checks,limit,expected_rounds",
    [
        pytest.param(None, "concerns", MINOR, None, 1, 1, id="minor-default"),
        pytest.param(False, "concerns", MINOR, None, 1, 0, id="minor-disabled"),
        pytest.param(False, "uncertain", MINOR, None, 1, 1, id="uncertain"),
        pytest.param(
            False, "pass", MINOR, [{"name": "shots", "meets_criteria": None}], 1, 1, id="forced"
        ),
        pytest.param(
            False,
            "concerns",
            MINOR,
            [{"name": "shots", "meets_criteria": False}],
            1,
            1,
            id="unmet-evidence",
        ),
        pytest.param(None, "uncertain", [], None, 1, 0, id="no-findings"),
        pytest.param(None, None, [], None, 1, 0, id="unparsed"),
        pytest.param(None, "concerns", SEVERE, None, 0, 0, id="feedback-disabled"),
    ],
)
async def test_pool_review_fix_triggers(
    make_task,
    make_run,
    config,
    ledger,
    fix_minor,
    verdict,
    findings,
    checks,
    limit,
    expected_rounds,
):
    config["review_feedback_rounds"] = limit
    task = make_task(evidence=EVIDENCE if checks is not None else None)
    if fix_minor is not None:
        config["routing"]["implement"]["pool"] = {
            "enabled": True,
            "entries": [{"model": task.models["implement"].render(), "weight": 1}],
            "fallback": task.models["fallback"].render(),
            "fix_minor": fix_minor,
        }
    first_review = (
        verdict_text(verdict, findings, evidence_checks=checks)
        if verdict is not None
        else "Could not produce a structured review."
    )
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(files=[("done.txt", "first\n")]),
                PiScript(files=[("done.txt", "fixed\n")]),
            ],
            "review": [
                PiScript(final_text=first_review),
                PiScript(
                    final_text=verdict_text("pass", evidence_checks=SHOTS_MET if checks else None)
                ),
            ],
        }
    )
    run, _ = make_run(task, adapter, routing_decisions=_pool_decisions(task))

    outcome = await run.run()

    assert outcome.status == "awaiting_approval", outcome.failure_reason
    assert outcome.review_rounds == expected_rounds
    calls = adapter.calls_for("implement")
    assert len(calls) == len(adapter.calls_for("review")) == expected_rounds + 1
    events = ledger.events(run.run_id, types=("escalated", "review_feedback"))
    if expected_rounds:
        assert calls[1].model == task.models["fallback"]
        assert calls[1].session_id == f"{run.run_id}-implement-2"
        assert [event["type"] for event in events] == ["escalated", "review_feedback"]
        assert events[0]["payload"]["reason"] == "pool_review"
    else:
        assert not events and not outcome.escalated
    if checks:
        first_verdict = ledger.events(run.run_id, types=("review_verdict",))[0]["payload"]
        assert first_verdict["evidence_checks"] == checks
        if verdict == "pass":
            assert first_verdict["forced"] == "evidence check shots not assessed"
        else:
            assert first_verdict["verdict"] == "concerns" and first_verdict["forced"] is None


@pytest.mark.parametrize("routing", ["pool", "arm", "ordinary"])
async def test_pool_review_fix_resume_excludes_arm(
    make_task, make_run, config, ledger, data_dir, routing
):
    task = make_task(policy="approve-plan-first")
    decisions = _pool_decisions(task) if routing != "ordinary" else []
    if routing == "arm":
        decisions[0]["arm"] = ""  # Key presence, not truthiness, excludes an arm.
    planner = ScriptedPiAdapter({"plan": PiScript(final_text="# Plan\nFix the widget.")})
    run, _ = make_run(task, planner, routing_decisions=decisions)
    parked = await run.run()
    assert parked.pending_approval == "plan"
    ledger.decide_approval(ledger.pending_approval(run.run_id)["id"], "approved", "approved plan")
    assert ledger.hand_back(run.run_id, "implement")
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(files=[("done.txt", "first\n")]),
                PiScript(files=[("done.txt", "fixed\n")]),
            ],
            "review": [
                PiScript(final_text=verdict_text("concerns", SEVERE)),
                PiScript(final_text=verdict_text("pass")),
            ],
        }
    )
    resumed = GovernedRun.resume(
        run.run_id,
        config=config,
        ledger=ledger,
        data_dir=data_dir,
        adapter_factory=lambda state, isolation: adapter,
        pi_version="fake",
        auth_check=lambda model: None,
    )

    outcome = await resumed.run()

    assert outcome.status == "awaiting_approval", outcome.failure_reason
    assert outcome.review_rounds == 1 and outcome.verdict["verdict"] == "pass"
    initial, fix = adapter.calls_for("implement")
    assert initial.model == task.models["implement"]
    assert initial.session_id == f"{run.run_id}-implement"
    assert len(adapter.calls_for("review")) == 2
    escalations = ledger.events(run.run_id, types=("escalated",))
    if routing == "pool":
        assert fix.model == task.models["fallback"]
        assert fix.session_id == f"{run.run_id}-implement-2"
        (event,) = escalations
        assert event["payload"]["reason"] == "pool_review"
    else:
        assert fix.model == initial.model and fix.session_id == initial.session_id
        assert fix.prompt == review_feedback_prompt(SEVERE)
        assert not escalations and not outcome.escalated


async def test_pool_review_fix_later_round_stays_on_fallback(make_task, make_run, config, ledger):
    config["review_feedback_rounds"] = 2
    task = make_task()
    adapter = ScriptedPiAdapter(
        {
            "implement": [PiScript(files=[("done.txt", f"version {n}\n")]) for n in range(3)],
            "review": [
                PiScript(final_text=verdict_text("concerns", SEVERE)),
                PiScript(final_text=verdict_text("concerns", SEVERE)),
                PiScript(final_text=verdict_text("pass")),
            ],
        }
    )
    run, _ = make_run(task, adapter, routing_decisions=_pool_decisions(task))

    outcome = await run.run()

    assert outcome.review_rounds == 2 and outcome.verdict["verdict"] == "pass"
    assert len(adapter.calls_for("review")) == 3
    _, first_fix, second_fix = adapter.calls_for("implement")
    for fix in (first_fix, second_fix):
        assert fix.model == task.models["fallback"]
        assert fix.session_id == f"{run.run_id}-implement-2"
    assert second_fix.prompt == review_feedback_prompt(SEVERE)
    (event,) = ledger.events(run.run_id, types=("escalated",))
    assert event["payload"]["reason"] == "pool_review"


async def test_severe_review_gets_fix_round_and_second_review(
    make_task, make_run, ledger: Ledger, data_dir: Path
):
    task = make_task()
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(files=[("done.txt", "first\n")]),
                PiScript(files=[("fixed.txt", "fixed\n")]),
            ],
            "review": [
                PiScript(final_text=verdict_text("concerns", SEVERE)),
                PiScript(final_text=verdict_text("pass")),
            ],
        }
    )
    run, _ = make_run(task, adapter)

    outcome = await run.run()

    assert outcome.review_rounds == 1
    assert outcome.verdict["verdict"] == "pass"
    assert len(adapter.calls_for("review")) == 2
    fix = adapter.calls_for("implement")[1]
    assert fix.session_id == f"{run.run_id}-implement"
    assert "done.txt:1" in fix.prompt and "race remains" in fix.prompt
    run_dir = data_dir / "runs" / run.run_id
    assert (run_dir / "review-1.md").is_file()
    assert '"pass"' in (run_dir / "review.md").read_text()
    event = next(e for e in ledger.events(run.run_id) if e["type"] == "review_feedback")
    assert event["payload"]["severe"] == 1


@pytest.mark.parametrize("verdict", ["concerns", "pass"])
async def test_minor_only_review_ends_without_round(make_task, make_run, ledger, verdict):
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(files=[("done.txt", "first\n")]),
                PiScript(files=[("done.txt", "clear output\n")]),
            ],
            "review": [
                PiScript(final_text=verdict_text(verdict, MINOR)),
                PiScript(final_text=verdict_text("pass")),
            ],
        }
    )
    run, _ = make_run(make_task(), adapter)

    outcome = await run.run()

    assert outcome.review_rounds == 0
    assert len(adapter.calls_for("implement")) == len(adapter.calls_for("review")) == 1
    assert outcome.status == "awaiting_approval" and outcome.failure_reason is None
    assert outcome.pending_approval == "merge"
    assert outcome.verdict["verdict"] == verdict
    assert outcome.verdict["findings"] == MINOR
    assert not [
        e for e in ledger.events(run.run_id) if e["type"] in {"review_feedback", "escalated"}
    ]


@pytest.mark.parametrize("verdict", ["concerns", "pass"])
async def test_minor_only_review_forced_uncertain_runs_round(
    make_task, make_run, ledger, data_dir, verdict
):
    first_review = verdict_text(
        verdict, MINOR, evidence_checks=[{"name": "shots", "meets_criteria": None}]
    )
    clean_review = verdict_text("pass", evidence_checks=SHOTS_MET)
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(files=[("done.txt", "first\n")]),
                PiScript(files=[("done.txt", "clear output\n")]),
            ],
            "review": [
                PiScript(final_text=first_review),
                PiScript(final_text=clean_review),
            ],
        }
    )
    run, _ = make_run(make_task(evidence=EVIDENCE), adapter)

    outcome = await run.run()

    assert outcome.status == "awaiting_approval" and outcome.failure_reason is None
    assert outcome.review_rounds == 1 and outcome.iterations == 2
    assert not outcome.escalated
    assert outcome.verdict["parsed"] and outcome.verdict["verdict"] == "pass"
    assert outcome.verdict["findings"] == []
    assert len(adapter.calls_for("implement")) == len(adapter.calls_for("review")) == 2
    initial, fix = adapter.calls_for("implement")
    assert fix.model == initial.model
    assert fix.model.render() == "openai-codex/gpt-6.1-sol:medium"
    assert fix.session_id == initial.session_id == f"{run.run_id}-implement"
    assert "done.txt:2: clarify output" in fix.prompt
    assert (Path(outcome.worktree_path) / "done.txt").read_text() == "clear output\n"
    run_dir = data_dir / "runs" / run.run_id
    assert (run_dir / "review-1.md").read_text() == first_review
    assert (run_dir / "review.md").read_text() == clean_review
    assert outcome.verify_results and all(result["passed"] for result in outcome.verify_results)
    events = ledger.events(run.run_id)
    first_verdict = next(e["payload"] for e in events if e["type"] == "review_verdict")
    assert first_verdict["verdict"] == "uncertain"
    assert first_verdict["forced"] == "evidence check shots not assessed"
    assert first_verdict["findings"] == MINOR
    feedback = [e for e in events if e["type"] == "review_feedback"]
    assert len(feedback) == 1 and feedback[0]["payload"]["severe"] == 0
    assert not [e for e in events if e["type"] == "escalated"]


async def test_minor_only_review_unmet_evidence_runs_round(make_task, make_run, ledger):
    unmet = [{"name": "shots", "meets_criteria": False}]
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(files=[("done.txt", "first\n")]),
                PiScript(files=[("done.txt", "clear output\n")]),
            ],
            "review": [
                PiScript(final_text=verdict_text("concerns", MINOR, evidence_checks=unmet)),
                PiScript(final_text=verdict_text("pass", evidence_checks=SHOTS_MET)),
            ],
        }
    )
    run, _ = make_run(make_task(evidence=EVIDENCE), adapter)

    outcome = await run.run()

    first_verdict = next(
        e["payload"] for e in ledger.events(run.run_id) if e["type"] == "review_verdict"
    )
    assert first_verdict["verdict"] == "concerns"
    assert first_verdict["forced"] is None
    assert first_verdict["evidence_checks"] == unmet
    assert outcome.review_rounds == 1
    assert len(adapter.calls_for("review")) == 2
    assert "done.txt:2: clarify output" in adapter.calls_for("implement")[1].prompt
    assert outcome.verdict["verdict"] == "pass"


@pytest.mark.parametrize("limit", [1, 2])
async def test_minor_feedback_respects_limit_without_fallback(
    make_task, make_run, config, ledger, limit
):
    config["review_feedback_rounds"] = limit
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(files=[("done.txt", f"version {iteration}\n")])
                for iteration in range(limit + 1)
            ],
            "review": PiScript(final_text=verdict_text("uncertain", MINOR)),
        }
    )
    task = make_task()
    assert task.models["fallback"] != task.models["implement"]
    run, _ = make_run(task, adapter)

    outcome = await run.run()

    assert outcome.status == "awaiting_approval" and outcome.failure_reason is None
    assert outcome.review_rounds == limit and outcome.iterations == limit + 1
    assert outcome.verdict["verdict"] == "uncertain" and outcome.verdict["findings"] == MINOR
    assert not outcome.escalated
    assert len(adapter.calls_for("implement")) == len(adapter.calls_for("review")) == limit + 1
    for call in adapter.calls_for("implement"):
        assert call.model == task.models["implement"]
        assert call.session_id == f"{run.run_id}-implement"
    assert (Path(outcome.worktree_path) / "done.txt").read_text() == f"version {limit}\n"
    assert outcome.verify_results and all(result["passed"] for result in outcome.verify_results)
    events = ledger.events(run.run_id)
    feedback = [e for e in events if e["type"] == "review_feedback"]
    assert len(feedback) == limit
    assert all(e["payload"]["severe"] == 0 for e in feedback)
    assert not [e for e in events if e["type"] == "escalated"]


async def test_remaining_severe_escalates_fallback_for_review(make_task, make_run, ledger):
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(files=[("done.txt", "first\n")]),
                PiScript(files=[("fixed.txt", "fixed\n")]),
                PiScript(files=[("fallback.txt", "fallback\n")]),
            ],
            "review": [
                PiScript(final_text=verdict_text("concerns", SEVERE)),
                PiScript(final_text=verdict_text("concerns", SEVERE)),
                PiScript(final_text=verdict_text("pass")),
            ],
        }
    )
    run, _ = make_run(make_task(), adapter)

    outcome = await run.run()

    assert outcome.review_rounds == 2 and outcome.escalated
    assert len(adapter.calls_for("review")) == 3
    fallback = adapter.calls_for("implement")[2]
    assert fallback.model.render() == "openai-codex/gpt-6-astra:high"
    assert fallback.session_id == f"{run.run_id}-implement-2"
    assert "race remains" in fallback.prompt
    event = next(e for e in ledger.events(run.run_id) if e["type"] == "escalated")
    assert event["payload"]["reason"] == "review"


@pytest.mark.parametrize("findings", [SEVERE, MINOR], ids=["severe", "minor"])
async def test_failed_review_fix_is_rolled_back(make_task, make_run, ledger, findings):
    task = make_task(verify=[("clean", "test ! -f broken.txt")], max_iterations=2)
    verdict = "uncertain" if findings == MINOR else "concerns"
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(files=[("done.txt", "first\n")]),
                PiScript(files=[("broken.txt", "bad\n")]),
                PiScript(files=[("broken.txt", "bad\n")]),
            ],
            "review": PiScript(final_text=verdict_text(verdict, findings)),
        }
    )
    run, _ = make_run(task, adapter)

    outcome = await run.run()

    assert outcome.status == "awaiting_approval" and outcome.failure_reason is None
    assert outcome.review_rounds == 1 and outcome.verdict["findings"] == findings
    assert not (Path(outcome.worktree_path) / "broken.txt").exists()
    abandoned = next(e for e in ledger.events(run.run_id) if e["type"] == "review_round_abandoned")
    assert abandoned["payload"]["reason"] == "verify_exhausted"


@pytest.mark.parametrize("cost_stop", [False, True], ids=["verify-failure", "cost-stop"])
async def test_pool_review_fix_abandonment_restores_reviewed_state(
    make_task, make_run, ledger, monkeypatch, cost_stop, config
):
    config["run_cost_ceiling_usd"] = 0.01
    task = make_task(verify=[("clean", "test ! -f broken.txt")], max_iterations=2)
    first_review = verdict_text("concerns", SEVERE)
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(files=[("done.txt", "reviewed\n")]),
                PiScript(
                    files=[("broken.txt", "bad\n")], usage=Usage(cost_usd=0.02 if cost_stop else 0)
                ),
            ],
            "review": PiScript(final_text=first_review),
        }
    )
    run, _ = make_run(task, adapter, routing_decisions=_pool_decisions(task))
    merge = Mock(wraps=run.decide_merge)
    monkeypatch.setattr(run, "decide_merge", merge)

    outcome = await run.run()

    assert outcome.status == "awaiting_approval" and outcome.pending_approval == "merge"
    assert outcome.review_rounds == 1 and outcome.escalated
    initial, fix = ledger.iterations(run.run_id)
    assert fix["session_id"] == f"{run.run_id}-implement-2"
    assert outcome.head_commit == initial["commit_sha"] == _git(run.worktree, "rev-parse", "HEAD")
    assert _git(run.worktree, "status", "--porcelain") == ""
    assert (run.worktree / "done.txt").read_text() == "reviewed\n"
    assert not (run.worktree / "broken.txt").exists()
    assert run.rundir.review_md.read_text() == first_review
    assert len(adapter.calls_for("review")) == 1
    merge.assert_called_once_with("concerns")
    assert outcome.verdict["findings"] == SEVERE
    assert len(outcome.verify_results) == 1 and outcome.verify_results[0]["passed"]
    assert ledger.get_run(run.run_id)["escalated"] == 1
    (abandoned,) = ledger.events(run.run_id, types=("review_round_abandoned",))
    assert abandoned["payload"]["reason"] == ("budget:cost" if cost_stop else "verify_exhausted")
    (event,) = ledger.events(run.run_id, types=("escalated",))
    assert event["payload"]["reason"] == "pool_review"


@pytest.mark.parametrize("repair", [False, True])
async def test_review_fix_scope_feedback_and_rollback(
    make_task, make_run, ledger, monkeypatch, repair
):
    class RepairAdapter(ScriptedPiAdapter):
        async def run(self, req, on_event, run_id):
            if repair and req.stage == "implement" and len(self.calls_for("implement")) == 2:
                (req.cwd / "forbidden.txt").unlink()
            return await super().run(req, on_event, run_id)

    spy = Mock(wraps=runner.run_verify)
    monkeypatch.setattr(runner, "run_verify", spy)
    task = make_task(paths=("done.txt",), max_iterations=4, fallback=False)
    adapter = RepairAdapter(
        {
            "implement": [
                PiScript(files=[("done.txt", "first")]),
                PiScript(files=[("forbidden.txt", "bad")]),
                PiScript(files=[("done.txt", "fixed")]) if repair else PiScript(),
            ],
            "review": [
                PiScript(final_text=verdict_text("concerns", SEVERE)),
                PiScript(final_text=verdict_text("pass")),
            ],
        }
    )
    run, _ = make_run(task, adapter)
    outcome = await run.run()
    assert outcome.status == "awaiting_approval"
    assert spy.call_count == (2 if repair else 1)
    assert len(adapter.calls_for("review")) == (2 if repair else 1)
    assert "forbidden.txt" in adapter.calls_for("implement")[2].prompt
    assert "done.txt" in adapter.calls_for("implement")[2].prompt
    assert (
        adapter.calls_for("implement")[1].session_id == adapter.calls_for("implement")[2].session_id
    )
    assert not (run.worktree / "forbidden.txt").exists()
    assert (run.worktree / "done.txt").read_text() == ("fixed" if repair else "first")
    events = [e for e in ledger.events(run.run_id) if e["type"] == "path_scope_failed"]
    assert len(events) == (1 if repair else 2)
    if not repair:
        abandoned = next(
            e for e in ledger.events(run.run_id) if e["type"] == "review_round_abandoned"
        )
        assert abandoned["payload"]["reason"] == "verify_exhausted"
    for text in (
        run.rundir.summary_md.read_text(),
        render_report(build_report(ledger, run.data_dir, 86400, config=run.config), "24h"),
    ):
        assert "Task path scope failures" in text and "forbidden.txt" in text


@pytest.mark.parametrize("findings", [SEVERE, MINOR], ids=["severe", "minor"])
async def test_budget_during_review_fix_is_rolled_back(
    make_task, make_run, ledger, findings, config
):
    config["run_cost_ceiling_usd"] = 0.01
    task = make_task()
    verdict = "uncertain" if findings == MINOR else "concerns"
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(files=[("done.txt", "first\n")]),
                PiScript(files=[("fixed.txt", "fixed\n")], usage=Usage(cost_usd=0.02)),
            ],
            "review": PiScript(final_text=verdict_text(verdict, findings)),
        }
    )
    run, _ = make_run(task, adapter)

    outcome = await run.run()

    assert outcome.status == "awaiting_approval" and outcome.failure_reason is None
    assert not (Path(outcome.worktree_path) / "fixed.txt").exists()
    abandoned = next(e for e in ledger.events(run.run_id) if e["type"] == "review_round_abandoned")
    assert abandoned["payload"]["reason"] == "budget:cost"


async def test_already_escalated_run_fixes_on_fallback(make_task, make_run, ledger):
    task = make_task(max_iterations=2)
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(),
                PiScript(),
                PiScript(files=[("done.txt", "fallback\n")]),
                PiScript(files=[("fixed.txt", "fixed\n")]),
            ],
            "review": [
                PiScript(final_text=verdict_text("concerns", SEVERE)),
                PiScript(final_text=verdict_text("pass")),
            ],
        }
    )
    run, _ = make_run(task, adapter)

    outcome = await run.run()

    assert outcome.escalated and outcome.review_rounds == 1
    fix = adapter.calls_for("implement")[-1]
    assert fix.model.render() == "openai-codex/gpt-6-astra:high"
    assert fix.session_id == f"{run.run_id}-implement-2"
    assert len([e for e in ledger.events(run.run_id) if e["type"] == "escalated"]) == 1


@pytest.mark.parametrize("findings", [SEVERE, MINOR], ids=["severe", "minor"])
async def test_pool_review_fix_after_verify_escalation(make_task, make_run, ledger, findings):
    task = make_task(verify=[("marker", "grep -q ready done.txt")], max_iterations=2)
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(files=[("done.txt", "first failure\n")]),
                PiScript(files=[("done.txt", "second failure\n")]),
                PiScript(files=[("done.txt", "fallback ready\n")]),
                PiScript(files=[("done.txt", "fix ready\n")]),
            ],
            "review": [
                PiScript(final_text=verdict_text("concerns", findings)),
                PiScript(final_text=verdict_text("pass")),
            ],
        }
    )
    run, _ = make_run(task, adapter, routing_decisions=_pool_decisions(task))

    outcome = await run.run()

    assert outcome.status == "awaiting_approval", outcome.failure_reason
    assert outcome.escalated and outcome.review_rounds == (1 if findings == SEVERE else 0)
    calls = adapter.calls_for("implement")
    assert len(calls) == 3 + outcome.review_rounds
    assert len(adapter.calls_for("review")) == 1 + outcome.review_rounds
    assert all(call.model == task.models["fallback"] for call in calls[2:])
    assert {call.session_id for call in calls[2:]} == {f"{run.run_id}-implement-2"}
    if findings == SEVERE:
        assert calls[-1].prompt == review_feedback_prompt(SEVERE)
    (event,) = ledger.events(run.run_id, types=("escalated",))
    assert event["payload"] == {"model": task.models["fallback"].render(), "max_iterations": 1}


@pytest.mark.parametrize(
    "verdict,findings",
    [("concerns", SEVERE), ("concerns", MINOR), ("pass", MINOR)],
    ids=["severe", "minor-concerns", "minor-pass"],
)
async def test_review_feedback_can_be_disabled(
    make_task, make_run, config, ledger, verdict, findings
):
    config["review_feedback_rounds"] = 0
    adapter = ScriptedPiAdapter(
        {
            "implement": PiScript(files=[("done.txt", "first\n")]),
            "review": PiScript(final_text=verdict_text(verdict, findings)),
        }
    )
    run, _ = make_run(make_task(), adapter)

    outcome = await run.run()

    assert outcome.review_rounds == 0 and not outcome.escalated
    assert len(adapter.calls_for("implement")) == len(adapter.calls_for("review")) == 1
    assert not [
        e for e in ledger.events(run.run_id) if e["type"] in {"review_feedback", "escalated"}
    ]


@pytest.mark.parametrize(
    "findings", [SEVERE, MINOR, SEVERE + MINOR], ids=["severe", "minor", "mixed"]
)
async def test_uncertain_verdict_with_findings_gets_a_fix_round(
    make_task, make_run, ledger, findings
):
    # "uncertain" (chosen by the reviewer, or forced when evidence fails) still carries
    # findings; they go back to the implementer as for "concerns".
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(files=[("done.txt", "first\n")]),
                PiScript(files=[("fixed.txt", "fixed\n")]),
            ],
            "review": [
                PiScript(final_text=verdict_text("uncertain", findings)),
                PiScript(final_text=verdict_text("pass")),
            ],
        }
    )
    run, _ = make_run(make_task(), adapter)

    outcome = await run.run()

    assert outcome.review_rounds == 1 and not outcome.escalated
    assert outcome.verdict["verdict"] == "pass"
    assert len(adapter.calls_for("review")) == 2
    fix = adapter.calls_for("implement")[1]
    assert all(finding["note"] in fix.prompt for finding in findings)


async def test_remaining_severe_uncertain_escalates_fallback(make_task, make_run, ledger):
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(files=[("done.txt", "first\n")]),
                PiScript(files=[("fixed.txt", "fixed\n")]),
                PiScript(files=[("fallback.txt", "fallback\n")]),
            ],
            "review": [
                PiScript(final_text=verdict_text("uncertain", SEVERE)),
                PiScript(final_text=verdict_text("uncertain", SEVERE)),
                PiScript(final_text=verdict_text("pass")),
            ],
        }
    )
    run, _ = make_run(make_task(), adapter)

    outcome = await run.run()

    assert outcome.review_rounds == 2 and outcome.escalated
    assert "race remains" in adapter.calls_for("implement")[2].prompt


async def test_unparsed_review_gets_no_round(make_task, make_run, ledger):
    adapter = ScriptedPiAdapter(
        {
            "implement": PiScript(files=[("done.txt", "first\n")]),
            "review": PiScript(final_text="Could not produce a structured review."),
        }
    )
    run, _ = make_run(make_task(), adapter)

    outcome = await run.run()

    assert not outcome.verdict["parsed"] and outcome.verdict["verdict"] == "uncertain"
    assert outcome.review_rounds == 0 and not outcome.escalated
    assert len(adapter.calls_for("implement")) == len(adapter.calls_for("review")) == 1
    assert not [
        e for e in ledger.events(run.run_id) if e["type"] in {"review_feedback", "escalated"}
    ]


async def test_abort_during_review_fix_closes_the_run_as_aborted(make_task, make_run, ledger):
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(files=[("done.txt", "first\n")]),
                PiScript(error_kind="aborted", error_message="stopped"),
            ],
            "review": PiScript(final_text=verdict_text("concerns", SEVERE)),
        }
    )
    run, _ = make_run(make_task(), adapter)

    outcome = await run.run()

    assert outcome.status == "aborted"


async def test_quota_during_review_fix_keeps_the_reviewed_version(make_task, make_run, ledger):
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(files=[("done.txt", "first\n")]),
                PiScript(error_kind="quota", error_message="429 quota exhausted"),
            ],
            "review": PiScript(final_text=verdict_text("concerns", SEVERE)),
        }
    )
    run, _ = make_run(make_task(), adapter)

    outcome = await run.run()

    assert outcome.status == "awaiting_approval" and outcome.failure_reason is None
    assert outcome.verdict["findings"] == SEVERE
    abandoned = next(e for e in ledger.events(run.run_id) if e["type"] == "review_round_abandoned")
    assert abandoned["payload"]["reason"].startswith("quota")
    assert ledger.provider_holds(0) != {}
