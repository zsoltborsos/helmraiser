"""Fresh-dispatch routing with fake subscription readings and parsed task intent."""

from __future__ import annotations

import copy
import json
import time
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from helmraiser.cli import commands, supervisor
from helmraiser.cli.app import app
from helmraiser.cli.supervisor import SupervisorResult
from helmraiser.config import DEFAULT_CONFIG, SUBSCRIPTION_TEMPLATES
from helmraiser.ledger.db import ProjectScope
from helmraiser.loop import admission
from helmraiser.loop.routing import format_dispatch_decision, route_dispatch
from helmraiser.loop.runner import GovernedRun
from helmraiser.task.loader import parse_task
from tests.mocks.scripted_pi_adapter import PiScript, ScriptedPiAdapter

WEEK = 7 * 86400
NOW = 1_800_000_000.0
GO = "opencode-go/glm-5.3-flash:high"
CODEX = "openai-codex/gpt-6.1-sol:high"
OVERFLOW = "opencode-go/deepseek-v4.1-flash:high"


def _configure_overflow(config):
    config["profiles"]["implement"] = CODEX
    config["profiles"]["fallback"] = "openai-codex/gpt-6.1-sol:xhigh"
    config["routing"]["implement"]["overflow"] = OVERFLOW


def _readings(go=0.2, codex=0.2, *, now=NOW):
    return {
        name: {"week": {"fraction": used, "resets_at": now + WEEK / 2, "source": "live"}}
        for name, used in (("opencode-go", go), ("openai-codex", codex))
        if used is not None
    }


@pytest.fixture(autouse=True)
def named_subscriptions(config):
    config["subscriptions"] = copy.deepcopy(SUBSCRIPTION_TEMPLATES)


@pytest.fixture
def dispatch_task(tmp_project, config, ledger):
    config["profiles"]["implement"] = GO
    config["profiles"]["fallback"] = CODEX

    def make(**overrides):
        header = {
            "id": "dispatch-widget",
            "title": "Dispatch widget",
            "project": str(tmp_project),
            "status": "queued",
            "policy": "review",
            "isolation": "none",
            "verify": [{"name": "marker", "run": "test -f done.txt"}],
            **overrides,
        }
        text = "---\n" + yaml.safe_dump(header) + "---\n## Goal\n\nFix the widget.\n"
        path = tmp_project.parent / "dispatch.md"
        path.write_text(text)
        task = parse_task(text, path, config)
        ledger.upsert_task(task, text)
        return task

    return make


@pytest.fixture
def parsed_tasks(monkeypatch):
    parsed = []

    def record(*args, **kwargs):
        task = parse_task(*args, **kwargs)
        parsed.append(task)
        return task

    monkeypatch.setattr(admission, "parse_task", record)
    return parsed


def test_dispatch_levers_off_by_default(dispatch_task, config):
    task = dispatch_task(size="L")
    effective, decisions = route_dispatch(task, config, _readings(), NOW)
    assert effective is task
    assert decisions == []


def test_omitted_plan_routes_without_mutating_intent(dispatch_task, config, ledger):
    config["routing"]["plan"]["enabled"] = True
    task = dispatch_task()
    source = task.source_path.read_text()
    effective, decisions = route_dispatch(task, config, _readings(), NOW)
    assert effective.plan is True and task.plan is False
    assert effective.policy == task.policy == "review"
    assert effective.plan_explicit is False
    assert effective.explicit_models == task.explicit_models == frozenset()
    assert effective.models is task.models
    assert decisions == [
        {
            "lever": "plan",
            "from": False,
            "to": True,
            "reason": "plan_headroom",
            "headroom": {
                "openai-codex": {
                    "has_headroom": True,
                    "week": {
                        "used": 0.2,
                        "elapsed": 0.5,
                        "target": 0.95,
                        "headroom": 0.275,
                    },
                }
            },
        }
    ]
    assert task.source_path.read_text() == source
    assert ledger.get_task(task.task_id)["snapshot"] == source


@pytest.mark.parametrize("plan", [False, True])
def test_explicit_plan_preserved(dispatch_task, config, plan):
    config["routing"]["plan"]["enabled"] = True
    task = dispatch_task(plan=plan)
    effective, decisions = route_dispatch(task, config, _readings(), NOW)
    assert effective is task
    assert decisions[0]["reason"] == "explicit_plan"
    assert decisions[0]["from"] is decisions[0]["to"] is plan


@pytest.mark.parametrize(
    "readings",
    [
        {},
        _readings(codex=None),
        _readings(codex=0.9),
        {"openai-codex": {"week": {"fraction": None}}},
    ],
)
def test_plan_missing_or_saturated_readings_fail_closed(dispatch_task, config, readings):
    config["routing"]["plan"]["enabled"] = True
    task = dispatch_task()
    effective, decisions = route_dispatch(task, config, readings, NOW)
    assert effective is task
    assert decisions[0]["reason"] == "no_plan_headroom"


@pytest.mark.parametrize(
    "used,expected,reason",
    [(0.3, True, "plan_under_max_used"), (0.7, False, "no_plan_headroom")],
)
def test_plan_under_max_used_ignores_pace(dispatch_task, config, used, expected, reason):
    config["routing"]["plan"] = {"enabled": True, "max_used": 0.7}
    task = dispatch_task()
    # Early in the window: 30% used at 5% elapsed is ahead of pace, but under the cap.
    readings = {"openai-codex": {"week": {"fraction": used, "resets_at": NOW + WEEK * 0.95}}}
    readings["openai-codex"]["week"]["source"] = "live"
    effective, decisions = route_dispatch(task, config, readings, NOW)
    assert decisions[0]["headroom"]["openai-codex"]["has_headroom"] is False
    assert effective.plan is expected
    assert decisions[0]["reason"] == reason


@pytest.mark.parametrize("readings", [{}, {"openai-codex": {"week": {"fraction": None}}}])
def test_plan_max_used_fails_closed_without_readings(dispatch_task, config, readings):
    config["routing"]["plan"] = {"enabled": True, "max_used": 0.7}
    effective, decisions = route_dispatch(dispatch_task(), config, readings, NOW)
    assert effective.plan is False
    assert decisions[0]["reason"] == "no_plan_headroom"


@pytest.mark.parametrize("model,expected", [(GO, True), ("unknown/model", False)])
def test_plan_uses_effective_subscription(dispatch_task, config, model, expected):
    config["routing"]["plan"]["enabled"] = True
    task = dispatch_task(models={"plan": model})
    effective, decisions = route_dispatch(task, config, _readings(codex=0.9), NOW)
    assert effective.plan is expected
    assert list(decisions[0]["headroom"]) == [model.split("/")[0]]


@pytest.mark.parametrize(
    "override,reason",
    [
        ({"policy": "approve-plan-first"}, "policy_plan"),
        ({"plan": True}, "already_planned"),
        ({"plan": "invalid"}, "no_plan_headroom"),
    ],
)
def test_plan_keeps_policy_existing_and_invalid_values(dispatch_task, config, override, reason):
    config["routing"]["plan"]["enabled"] = True
    task = replace(dispatch_task(), **override)
    effective, decisions = route_dispatch(task, config, _readings(), NOW)
    assert effective is task
    assert decisions[0]["reason"] == reason


@pytest.mark.parametrize("size", [None, "S", "M", "L"])
def test_implement_saturation_trigger_has_no_size_gate(dispatch_task, config, size):
    config["routing"]["implement"]["enabled"] = True
    task = dispatch_task(**({"size": size} if size else {}))
    effective, decisions = route_dispatch(task, config, _readings(go=0.9), NOW)
    assert effective.models["implement"].render() == CODEX
    assert decisions[0]["reason"] == "implement_no_headroom"
    assert decisions[0]["from"] == GO and decisions[0]["to"] == CODEX
    assert decisions[0]["headroom"]["opencode-go"]["has_headroom"] is False
    assert task.models["implement"].render() == GO
    assert effective.models["fallback"] == task.models["fallback"]
    assert effective.models["review"] == task.models["review"]


@pytest.mark.parametrize(
    "size,expected",
    [("M", True), ("L", True), ("S", False), (None, False), ("m", False), ("XL", False)],
)
def test_large_headroom_size_gate(dispatch_task, config, size, expected):
    config["routing"]["implement"]["enabled"] = True
    task = dispatch_task(**({"size": size} if size else {}))
    effective, decisions = route_dispatch(task, config, _readings(), NOW)
    assert effective.models["implement"].render() == (CODEX if expected else GO)
    assert decisions[0]["reason"] == ("large_task_headroom" if expected else "no_implement_trigger")


@pytest.mark.parametrize(
    "used,threshold,expected",
    [
        (0.325, 0.15, False),
        (0.326, 0.15, False),
        (0.324, 0.15, True),
        (0.2, 0.3, False),
        (0.2, 0.25, True),
    ],
)
def test_implement_strict_configurable_threshold(dispatch_task, config, used, threshold, expected):
    config["routing"]["implement"].update(enabled=True, codex_headroom=threshold)
    task = dispatch_task(size="L")
    effective, _ = route_dispatch(task, config, _readings(codex=used), NOW)
    assert effective.models["implement"].render() == (CODEX if expected else GO)


@pytest.mark.parametrize(
    "go,short_used,expected", [(0.2, 0.85, False), (0.2, 0.7, True), (0.9, 0.94, False)]
)
def test_all_fallback_windows_matter(dispatch_task, config, go, short_used, expected):
    config["routing"]["implement"]["enabled"] = True
    task = dispatch_task(size="L")
    readings = _readings(go=go)
    readings["openai-codex"]["5h"] = {
        "fraction": short_used,
        "resets_at": NOW + 3600,
        "source": "live",
    }
    effective, _ = route_dispatch(task, config, readings, NOW)
    assert effective.models["implement"].render() == (CODEX if expected else GO)


@pytest.mark.parametrize(
    "go,codex,reason",
    [
        (None, 0.2, "implement_no_headroom"),
        (0.9, None, "no_fallback_headroom"),
        (0.2, None, "no_fallback_headroom"),
        (0.9, 0.9, "no_fallback_headroom"),
    ],
)
def test_implement_missing_readings(dispatch_task, config, go, codex, reason):
    config["routing"]["implement"]["enabled"] = True
    task = dispatch_task()
    effective, decisions = route_dispatch(task, config, _readings(go=go, codex=codex), NOW)
    assert decisions[0]["reason"] == reason
    assert effective.models["implement"].render() == (CODEX if codex == 0.2 else GO)


@pytest.mark.parametrize("model", [GO, "other/custom:high"])
def test_explicit_implementer_wins(dispatch_task, config, model):
    config["routing"]["implement"]["enabled"] = True
    task = dispatch_task(size="L", models={"implement": model})
    effective, decisions = route_dispatch(task, config, _readings(go=0.9), NOW)
    assert effective is task
    assert decisions[0]["reason"] == "explicit_implement"
    assert decisions[0]["to"] == model


@pytest.mark.parametrize("thinking", ["high", "low"])
def test_effective_reviewer_identity_guard(dispatch_task, config, thinking):
    config["routing"]["implement"]["enabled"] = True
    task = dispatch_task(models={"review": "openai-codex/gpt-6.1-sol:" + thinking})
    effective, decisions = route_dispatch(task, config, _readings(go=0.9), NOW)
    assert effective is task
    assert decisions[0]["reason"] == "reviewer_equal"


def test_configured_fallback_not_task_fallback(dispatch_task, config):
    config["routing"]["implement"]["enabled"] = True
    task = dispatch_task(models={"fallback": "other/task-fallback:low"})
    effective, _ = route_dispatch(task, config, _readings(go=0.9), NOW)
    assert effective.models["implement"].render() == CODEX
    assert effective.models["fallback"] == task.models["fallback"]


def _write_project_models(tmp_project: Path, body: str) -> None:
    project_file = tmp_project / ".helmraiser" / "project.toml"
    project_file.parent.mkdir(parents=True, exist_ok=True)
    project_file.write_text(body, encoding="utf-8")


def test_project_profiles_route_implementer(dispatch_task, config, tmp_project):
    _write_project_models(tmp_project, f'[models]\nimplement = "{GO}"\nfallback = "{CODEX}"\n')
    config["profiles"]["implement"] = "other/config-implement:low"
    config["profiles"]["fallback"] = "other/config-fallback:low"
    config["routing"]["implement"]["enabled"] = True

    task = dispatch_task()
    effective, decisions = route_dispatch(task, config, _readings(go=0.9), NOW)

    assert task.explicit_models == frozenset()
    assert decisions[0]["reason"] == "implement_no_headroom"
    assert decisions[0]["from"] == GO and decisions[0]["to"] == CODEX
    assert task.models["implement"].render() == GO
    assert effective.models["implement"].render() == CODEX


def test_project_profiles_preserve_explicit_implementer(dispatch_task, config, tmp_project):
    _write_project_models(tmp_project, f'[models]\nimplement = "{GO}"\nfallback = "{CODEX}"\n')
    config["profiles"]["implement"] = "other/config-implement:low"
    config["profiles"]["fallback"] = "other/config-fallback:low"
    config["routing"]["implement"]["enabled"] = True

    task = dispatch_task(models={"implement": "other/custom:high"})
    effective, decisions = route_dispatch(task, config, _readings(go=0.9), NOW)

    assert effective is task
    assert decisions[0]["reason"] == "explicit_implement"


def test_project_reviewer_blocks_fallback(dispatch_task, config, tmp_project):
    _write_project_models(
        tmp_project,
        f'[models]\nimplement = "{GO}"\nfallback = "{CODEX}"\nreview = "{CODEX}"\n',
    )
    config["profiles"]["implement"] = "other/config-implement:low"
    config["profiles"]["fallback"] = "other/config-fallback:low"
    config["routing"]["implement"]["enabled"] = True

    task = dispatch_task()
    effective, decisions = route_dispatch(task, config, _readings(go=0.9), NOW)

    assert effective is task
    assert decisions[0]["reason"] == "reviewer_equal"


@pytest.mark.parametrize("missing", ["implement", "fallback", "provenance"])
def test_unavailable_profiles_or_provenance_keep_default(dispatch_task, config, missing):
    config["routing"]["implement"]["enabled"] = True
    task = dispatch_task()
    if missing == "provenance":
        task = replace(task, explicit_models=None)
    else:
        config["profiles"][missing] = None
    effective, decisions = route_dispatch(task, config, _readings(go=0.9), NOW)
    assert effective is task
    assert decisions[0]["reason"] == (
        "unknown_implement_provenance" if missing == "provenance" else "missing_profile"
    )


def test_both_levers_and_independent_disable(dispatch_task, config):
    config["routing"]["plan"]["enabled"] = True
    task = dispatch_task(size="M")
    effective, decisions = route_dispatch(task, config, _readings(), NOW)
    assert effective.plan is True
    assert effective.models["implement"].render() == GO
    assert [d["lever"] for d in decisions] == ["plan"]
    config["routing"]["implement"]["enabled"] = True
    effective, decisions = route_dispatch(task, config, _readings(), NOW)
    assert effective.plan is True
    assert effective.models["implement"].render() == CODEX
    assert [d["lever"] for d in decisions] == ["plan", "implement"]
    assert task.plan is False and task.models["implement"].render() == GO


def test_already_fallback_and_shared_subscription(dispatch_task, config):
    config["routing"]["implement"]["enabled"] = True
    config["profiles"]["implement"] = CODEX
    task = dispatch_task(size="L")
    effective, decisions = route_dispatch(task, config, _readings(), NOW)
    assert effective is task
    assert decisions[0]["reason"] == "already_fallback"
    assert list(decisions[0]["headroom"]) == ["openai-codex"]


def test_overflow_is_off_by_default(dispatch_task, config):
    assert "overflow" not in DEFAULT_CONFIG["routing"]["implement"]
    task = dispatch_task()
    effective, decisions = route_dispatch(task, config, _readings(codex=0.95), NOW)
    assert effective is task and decisions == []


def test_overflow_selects_when_the_implement_subscription_is_near_its_limit(dispatch_task, config):
    _configure_overflow(config)
    task = dispatch_task()
    effective, decisions = route_dispatch(task, config, _readings(codex=0.95), NOW)
    assert effective.models["implement"].render() == OVERFLOW
    assert len(decisions) == 1
    decision = decisions[0]
    assert decision["lever"] == "implement"
    assert decision["reason"] == "implement_overflow"
    assert decision["from"] == CODEX and decision["to"] == OVERFLOW
    assert decision["overflow"] == {
        "model": OVERFLOW,
        "outcome": "implement_overflow",
        "trigger": "near_limit",
    }
    assert list(decision["headroom"]) == ["openai-codex", "opencode-go"]
    for role in ("fallback", "review"):
        assert effective.models[role] == task.models[role]
    assert effective.explicit_models == task.explicit_models
    assert task.models["implement"].render() == CODEX


@pytest.mark.parametrize(
    "readings,held,reason",
    [
        (_readings(codex=0.2), {}, "overflow_not_needed"),
        (_readings(codex=0.6), {}, "overflow_not_needed"),
        (_readings(codex=None), {}, "overflow_usage_unknown"),
        ({"openai-codex": {"week": {"fraction": None}}}, {}, "overflow_usage_unknown"),
        (_readings(codex=0.95, go=0.97), {}, "overflow_no_headroom"),
        (_readings(codex=0.95, go=None), {}, "overflow_no_headroom"),
        (_readings(codex=0.95), {"opencode-go": {"detail": "quota"}}, "overflow_held"),
    ],
)
def test_overflow_keeps_the_default_for_each_outcome(dispatch_task, config, readings, held, reason):
    _configure_overflow(config)
    task = dispatch_task()
    effective, decisions = route_dispatch(task, config, readings, NOW, held_providers=held)
    assert effective is task
    assert decisions[0]["reason"] == decisions[0]["overflow"]["outcome"] == reason


@pytest.mark.parametrize(
    "threshold,used,selected",
    [
        (None, 0.9, True),
        (None, 0.89, False),
        (0.5, 0.6, True),
        (0.5, 0.4, False),
        ("x", 0.9, True),
        ("x", 0.89, False),
        (0.0, 0.0, True),
    ],
)
def test_overflow_at_threshold_is_inclusive_and_configurable(
    dispatch_task, config, threshold, used, selected
):
    _configure_overflow(config)
    if threshold is not None:
        config["routing"]["implement"]["overflow_at"] = threshold
    task = dispatch_task()
    effective, decisions = route_dispatch(task, config, _readings(codex=used), NOW)
    assert (effective.models["implement"].render() == OVERFLOW) is selected
    assert decisions[0]["reason"] == ("implement_overflow" if selected else "overflow_not_needed")


def test_overflow_any_measured_window_can_trigger(dispatch_task, config):
    _configure_overflow(config)
    readings = _readings()
    readings["openai-codex"]["5h"] = {
        "fraction": 0.93,
        "resets_at": NOW + 3600,
        "source": "live",
    }
    effective, decisions = route_dispatch(dispatch_task(), config, readings, NOW)
    assert effective.models["implement"].render() == OVERFLOW
    assert decisions[0]["overflow"]["trigger"] == "near_limit"


@pytest.mark.parametrize("go,selected", [(0.6, False), (0.5, False), (0.4, True), (0.3, True)])
def test_overflow_target_follows_the_overflow_subscription_stop_at(
    dispatch_task, config, go, selected
):
    _configure_overflow(config)
    config["subscriptions"]["opencode-go"]["stop_at"] = 0.5
    readings = _readings(go=go, codex=0.95)
    readings["opencode-go"]["week"]["resets_at"] = NOW + WEEK * 0.95
    effective, decisions = route_dispatch(dispatch_task(), config, readings, NOW)
    assert (effective.models["implement"].render() == OVERFLOW) is selected
    assert decisions[0]["headroom"]["opencode-go"]["has_headroom"] is False
    assert decisions[0]["reason"] == ("implement_overflow" if selected else "overflow_no_headroom")


@pytest.mark.parametrize(
    "setting,implement,reason",
    [
        (OVERFLOW, GO, "overflow_same_provider"),
        ("deepseek", CODEX, "invalid_overflow"),
        (7, CODEX, None),
        ("", CODEX, None),
        ("  ", CODEX, None),
    ],
)
def test_overflow_same_provider_and_invalid_setting_keep_the_task(
    dispatch_task, config, setting, implement, reason
):
    _configure_overflow(config)
    config["profiles"]["implement"] = implement
    config["routing"]["implement"]["overflow"] = setting
    task = dispatch_task()
    effective, decisions = route_dispatch(task, config, _readings(codex=0.95), NOW)
    assert effective is task
    if reason is None:
        assert decisions == []
    else:
        assert decisions[0]["reason"] == decisions[0]["overflow"]["outcome"] == reason
        assert decisions[0]["overflow"]["trigger"] is None


def test_overflow_never_overrides_an_explicit_implementer(dispatch_task, config):
    _configure_overflow(config)
    task = dispatch_task(models={"implement": GO})
    effective, decisions = route_dispatch(task, config, _readings(codex=0.95), NOW)
    assert effective is task
    assert decisions[0]["reason"] == "explicit_implement"
    assert decisions[0]["overflow"]["outcome"] == "explicit_implement"
    assert decisions[0]["overflow"]["trigger"] is None


@pytest.mark.parametrize("thinking", ["high", "low"])
@pytest.mark.parametrize("project_review", [False, True])
def test_overflow_reviewer_must_differ(
    dispatch_task, config, tmp_project, thinking, project_review
):
    _configure_overflow(config)
    reviewer = "opencode-go/deepseek-v4.1-flash:" + thinking
    if project_review:
        _write_project_models(tmp_project, f'[models]\nreview = "{reviewer}"\n')
    task = dispatch_task(**({} if project_review else {"models": {"review": reviewer}}))
    effective, decisions = route_dispatch(task, config, _readings(codex=0.95), NOW)
    assert effective is task
    assert decisions[0]["reason"] == "reviewer_equal"
    assert decisions[0]["overflow"]["trigger"] == "near_limit"


def test_overflow_provider_hold_triggers_when_the_reviewer_is_elsewhere(dispatch_task, config):
    _configure_overflow(config)
    task = dispatch_task(models={"review": "other/reviewer:high"})
    effective, decisions = route_dispatch(
        task,
        config,
        _readings(),
        NOW,
        held_providers={"openai-codex": {"detail": "quota"}},
    )
    assert effective.models["implement"].render() == OVERFLOW
    assert decisions[0]["reason"] == "implement_overflow"
    assert decisions[0]["overflow"]["trigger"] == "provider_held"


@pytest.mark.parametrize(
    "codex,held,reason,trigger",
    [
        (0.95, "openai-codex", "review_held", "provider_held"),
        (0.2, "opencode-go", "overflow_not_needed", None),
    ],
)
def test_overflow_waits_when_the_reviewer_provider_is_held(
    dispatch_task, config, codex, held, reason, trigger
):
    _configure_overflow(config)
    task = dispatch_task()
    effective, decisions = route_dispatch(
        task,
        config,
        _readings(codex=codex),
        NOW,
        held_providers={held: {"detail": "quota"}},
    )
    assert effective is task
    assert decisions[0]["reason"] == decisions[0]["overflow"]["outcome"] == reason
    assert decisions[0]["overflow"]["trigger"] == trigger


def test_overflow_takes_precedence_over_the_fallback_swap(dispatch_task, config):
    config["routing"]["implement"].update(enabled=True, overflow="other/cheap:high")
    task = dispatch_task()
    readings = _readings(go=0.95)
    readings["other"] = {"week": {"fraction": 0.1, "resets_at": NOW + WEEK / 2, "source": "live"}}
    effective, decisions = route_dispatch(task, config, readings, NOW)
    assert effective.models["implement"].render() == "other/cheap:high"
    assert decisions[0]["reason"] == "implement_overflow"
    config["routing"]["implement"]["overflow"] = OVERFLOW
    effective, decisions = route_dispatch(task, config, readings, NOW)
    assert effective.models["implement"].render() == CODEX
    assert decisions[0]["reason"] == "implement_no_headroom"
    assert decisions[0]["overflow"]["outcome"] == "overflow_same_provider"


def test_overflow_does_not_disturb_the_large_task_trigger(dispatch_task, config):
    _configure_overflow(config)
    config["routing"]["implement"]["enabled"] = True
    task = dispatch_task(size="M")
    effective, decisions = route_dispatch(task, config, _readings(), NOW)
    assert decisions[0]["reason"] == "large_task_headroom"
    assert effective.models["implement"] == task.models["fallback"]
    assert decisions[0]["overflow"]["outcome"] == "overflow_not_needed"


@pytest.mark.parametrize("missing", ["implement", "fallback", "provenance"])
def test_overflow_initial_guards_win(dispatch_task, config, missing):
    _configure_overflow(config)
    task = dispatch_task()
    if missing == "provenance":
        task = replace(task, explicit_models=None)
    else:
        config["profiles"][missing] = None
    effective, decisions = route_dispatch(task, config, _readings(codex=0.95), NOW)
    assert effective is task
    reason = "unknown_implement_provenance" if missing == "provenance" else "missing_profile"
    assert decisions[0]["reason"] == decisions[0]["overflow"]["outcome"] == reason
    assert decisions[0]["overflow"]["trigger"] is None


PLAN = "1. Create done.txt.\n2. Run verification."
REVIEW = '```json\n{"verdict": "pass", "findings": [], "evidence_checks": []}\n```'


def _adapter():
    return ScriptedPiAdapter(
        {
            "plan": PiScript(final_text=PLAN),
            "implement": PiScript(files=[("done.txt", "ok\n")]),
            "review": PiScript(final_text=REVIEW),
        }
    )


def _assert_recorded(run, ledger, decisions):
    events = [e for e in ledger.events(run.run_id) if e["type"] == "routing"]
    assert [e["payload"] for e in events] == decisions
    jsonl = [json.loads(line) for line in run.rundir.events_jsonl.read_text().splitlines()]
    assert [e["payload"] for e in jsonl if e["event_type"] == "routing"] == decisions
    summary = run.rundir.summary_md.read_text()
    assert summary.count("- routing:") == len(decisions)
    for decision in decisions:
        assert summary.count("- routing: " + format_dispatch_decision(decision)) == 1


async def test_routed_stages_events_and_original_snapshot(dispatch_task, config, make_run, ledger):
    config["routing"]["plan"]["enabled"] = True
    config["routing"]["implement"]["enabled"] = True
    original = dispatch_task(size="M")
    snapshot = original.source_path.read_text()
    task, decisions = route_dispatch(original, config, _readings(), NOW)
    adapter = _adapter()
    run, _ = make_run(task, adapter, routing_decisions=decisions)
    outcome = await run.run()

    assert outcome.status == "awaiting_approval" and outcome.pending_approval == "merge"
    assert [r.stage for r in adapter.calls] == ["plan", "implement", "review"]
    assert adapter.calls_for("plan")[0].model == original.models["plan"]
    assert adapter.calls_for("implement")[0].model.render() == CODEX
    for stage in ("implement", "review"):
        prompt = adapter.calls_for(stage)[0].prompt
        assert "## Plan" in prompt and PLAN in prompt and "## Approved plan" not in prompt
    assert ledger.pending_approval(run.run_id)["kind"] == "merge"
    assert len(ledger.approvals(run.run_id)) == 1
    assert ledger.get_run(run.run_id)["model_implement"] == CODEX
    assert ledger.iterations(run.run_id)[0]["model"] == CODEX
    _assert_recorded(run, ledger, decisions)
    assert original.source_path.read_text() == snapshot
    assert ledger.get_task(task.task_id)["snapshot"] == snapshot
    assert run.rundir.task_md.read_text() == snapshot
    # A later summary rewrite reads persisted decisions, not constructor state.
    run.routing_decisions.clear()
    run._write_summary(outcome)
    _assert_recorded(run, ledger, decisions)


@pytest.mark.parametrize("policy", ["review", "approve-plan-first"])
async def test_overflow_run_records_the_event_and_keeps_the_model_on_resume(
    dispatch_task, config, make_run, ledger, data_dir, policy
):
    _configure_overflow(config)
    original = dispatch_task(policy=policy)
    snapshot = original.source_path.read_text()
    task, decisions = route_dispatch(original, config, _readings(codex=0.95), NOW)
    adapter = _adapter()
    run, _ = make_run(task, adapter, routing_decisions=decisions)
    outcome = await run.run()
    if policy == "approve-plan-first":
        assert outcome.pending_approval == "plan"
        pending = ledger.pending_approval(run.run_id)
        ledger.decide_approval(pending["id"], "approved", "go")
        config["profiles"]["implement"] = "other/new-default:low"
        config["profiles"]["fallback"] = "other/new-fallback:low"
        run = GovernedRun.resume(
            run.run_id,
            config=config,
            ledger=ledger,
            data_dir=data_dir,
            adapter_factory=lambda state, isolation: adapter,
            pi_version="0.87.1",
            auth_check=lambda model: None,
        )
        outcome = await run.run()
        assert len(adapter.calls_for("plan")) == 1
    assert outcome.pending_approval == "merge"
    assert adapter.calls_for("implement")[0].model.render() == OVERFLOW
    assert adapter.calls_for("review")[0].model.render() == "openai-codex/gpt-6-astra:high"
    assert ledger.get_run(run.run_id)["model_implement"] == OVERFLOW
    _assert_recorded(run, ledger, decisions)
    assert ledger.get_task(task.task_id)["snapshot"] == snapshot
    assert run.rundir.task_md.read_text() == snapshot
    assert original.source_path.read_text() == snapshot


@pytest.mark.parametrize("enabled", [False, True])
async def test_keep_or_disabled_decisions_recorded(
    dispatch_task, config, make_run, ledger, enabled
):
    config["routing"]["plan"]["enabled"] = enabled
    config["routing"]["implement"]["enabled"] = enabled
    task, decisions = route_dispatch(dispatch_task(plan=False), config, {}, NOW)
    run, _ = make_run(task, _adapter(), routing_decisions=decisions)
    await run.run()
    assert all(d["from"] == d["to"] for d in decisions)
    assert len(decisions) == (2 if enabled else 0)
    _assert_recorded(run, ledger, decisions)


async def test_preflight_failure_still_has_routing_summary(dispatch_task, config, make_run, ledger):
    config["routing"]["plan"]["enabled"] = True
    task, decisions = route_dispatch(dispatch_task(), config, _readings(), NOW)
    adapter = _adapter()
    run, _ = make_run(
        task, adapter, routing_decisions=decisions, auth_check=lambda model: "no auth"
    )
    outcome = await run.run()
    assert outcome.status == "failed"
    assert adapter.calls == []
    _assert_recorded(run, ledger, decisions)


async def test_approved_plan_resume_preserves_routed_implementer(
    dispatch_task, config, make_run, ledger, data_dir
):
    config["routing"]["plan"]["enabled"] = True
    config["routing"]["implement"]["enabled"] = True
    original = dispatch_task(policy="approve-plan-first")
    snapshot = original.source_path.read_text()
    task, decisions = route_dispatch(original, config, _readings(go=0.9), NOW)
    adapter = _adapter()
    run, _ = make_run(task, adapter, routing_decisions=decisions)
    paused = await run.run()
    assert paused.pending_approval == "plan"
    pending = ledger.pending_approval(run.run_id)
    ledger.decide_approval(pending["id"], "approved", "go")
    config["profiles"]["implement"] = "other/new-default:low"
    config["profiles"]["fallback"] = "other/new-fallback:low"

    resumed = GovernedRun.resume(
        run.run_id,
        config=config,
        ledger=ledger,
        data_dir=data_dir,
        adapter_factory=lambda state, isolation: adapter,
        pi_version="0.87.1",
        auth_check=lambda model: None,
    )
    outcome = await resumed.run()
    assert outcome.pending_approval == "merge"
    assert adapter.calls_for("implement")[0].model.render() == CODEX
    assert "## Approved plan" in adapter.calls_for("implement")[0].prompt
    assert len(adapter.calls_for("plan")) == 1
    _assert_recorded(resumed, ledger, decisions)
    assert ledger.get_task(task.task_id)["snapshot"] == snapshot
    assert resumed.rundir.task_md.read_text() == snapshot


async def test_failed_routed_implementation_retry_restores_plan_and_model(
    dispatch_task, config, make_run, ledger, data_dir
):
    config["routing"]["plan"]["enabled"] = True
    config["routing"]["implement"]["enabled"] = True
    original = dispatch_task(size="M")
    task, decisions = route_dispatch(original, config, _readings(), NOW)
    adapter = ScriptedPiAdapter(
        {
            "plan": PiScript(final_text=PLAN),
            "implement": PiScript(error_kind="protocol", error_message="broken output"),
        }
    )
    run, _ = make_run(task, adapter, routing_decisions=decisions)
    failed = await run.run()
    assert failed.status == "failed" and failed.failure_reason
    ledger.update_run(run.run_id, status="starting", stage="implement")
    config["profiles"]["implement"] = "other/new-default"
    config["routing"]["plan"]["enabled"] = False
    config["routing"]["implement"]["enabled"] = False
    retry_adapter = _adapter()
    resumed = GovernedRun.resume(
        run.run_id,
        config=config,
        ledger=ledger,
        data_dir=data_dir,
        adapter_factory=lambda state, isolation: retry_adapter,
        pi_version="0.87.1",
        auth_check=lambda model: None,
    )
    assert resumed.task.plan is True
    outcome = await resumed.run()
    assert outcome.status == "awaiting_approval"
    assert retry_adapter.calls_for("implement")[0].model.render() == CODEX
    assert retry_adapter.calls_for("plan") == []
    assert "## Approved plan" not in retry_adapter.calls_for("implement")[0].prompt
    assert PLAN in retry_adapter.calls_for("review")[0].prompt
    assert "## Approved plan" not in retry_adapter.calls_for("review")[0].prompt
    _assert_recorded(resumed, ledger, decisions)
    assert resumed.rundir.task_md.read_text() == original.source_path.read_text()


@pytest.fixture
def routing_cli(config, monkeypatch, fake_pi):
    config["routing"]["plan"]["enabled"] = True
    config["routing"]["implement"]["enabled"] = True
    monkeypatch.setattr(commands, "load_config", lambda: config)
    for module in (commands, admission):
        monkeypatch.setattr(module, "live_for", lambda *args: {})
        monkeypatch.setattr(
            module, "usage", lambda ledger, config, now, **kwargs: _readings(go=0.9, now=now)
        )
    fake_pi.write_script(
        {
            "sessions": {
                "*-plan": {"text": PLAN},
                "*-implement": {"files": [["done.txt", "ok\n"]]},
                "*-review": {"text": REVIEW},
            }
        }
    )
    return CliRunner()


def test_overflow_dispatch_passes_active_holds(
    dispatch_task, config, ledger, monkeypatch, parsed_tasks
):
    _configure_overflow(config)
    task = dispatch_task(models={"review": "other/reviewer:high"})
    monkeypatch.setattr(admission, "live_for", lambda *args: {})
    monkeypatch.setattr(
        admission, "usage", lambda ledger, config, now, **kwargs: _readings(now=now)
    )
    ledger.hold_provider("openai-codex", time.time() + 3600, "quota")
    decision = admission.decide(ledger, config, ProjectScope(), no_caps=True, forks=False)
    assert decision.task.models["implement"].render() == OVERFLOW
    assert decision.routing[0]["reason"] == "implement_overflow"
    assert decision.routing[0]["overflow"]["trigger"] == "provider_held"
    ledger.clear_provider_hold("openai-codex")
    decision = admission.decide(ledger, config, ProjectScope(), no_caps=True, forks=False)
    assert decision.task is parsed_tasks[-1] and decision.task == task
    assert decision.routing[0]["reason"] == "overflow_not_needed"


def test_overflow_without_a_setting_does_not_acquire_usage(
    dispatch_task, config, ledger, monkeypatch, parsed_tasks
):
    calls = []

    def live(*args):
        calls.append("live")
        return {}

    def readings(ledger, config, now, **kwargs):
        calls.append("usage")
        return _readings(codex=0.95, now=now)

    monkeypatch.setattr(admission, "live_for", live)
    monkeypatch.setattr(admission, "usage", readings)
    task = dispatch_task()
    decision = admission.decide(ledger, config, ProjectScope(), no_caps=True, forks=False)
    assert decision.task is parsed_tasks[-1] and (decision.task, decision.routing) == (task, [])
    assert calls == []
    _configure_overflow(config)
    decision = admission.decide(ledger, config, ProjectScope(), no_caps=True, forks=False)
    assert calls == ["live", "usage"]
    assert decision.task.models["implement"].render() == OVERFLOW
    assert decision.routing[0]["reason"] == "implement_overflow"


@pytest.mark.parametrize("held", [False, True])
def test_cli_overflow_waits_when_codex_is_held(
    dispatch_task, routing_cli, config, ledger, data_dir, fake_pi, monkeypatch, held
):
    config["routing"]["plan"]["enabled"] = False
    config["routing"]["implement"]["enabled"] = False
    _configure_overflow(config)
    task = dispatch_task()
    for module in (commands, admission):
        monkeypatch.setattr(
            module, "usage", lambda ledger, config, now, **kwargs: _readings(codex=0.95, now=now)
        )
    if held:
        ledger.hold_provider("openai-codex", time.time() + 3600, "quota")
    result = routing_cli.invoke(
        app, ["work", "--once", "--json", "--no-notify", "--data-dir", str(data_dir)]
    )
    assert result.exit_code == 0, result.output
    runs = ledger.list_runs()
    if held:
        assert runs == []
        assert "quota:openai-codex" in result.output
        assert not any(c["session_id"] for c in fake_pi.calls())
        return
    assert len(runs) == 1
    assert runs[0]["model_implement"] == OVERFLOW
    assert (
        runs[0]["model_review"] == task.models["review"].render() == "openai-codex/gpt-6-astra:high"
    )
    run_id = runs[0]["run_id"]
    events = [e["payload"] for e in ledger.events(run_id) if e["type"] == "routing"]
    assert len(events) == 1
    decision = events[0]
    assert decision["reason"] == "implement_overflow"
    assert decision["overflow"] == {
        "model": OVERFLOW,
        "outcome": "implement_overflow",
        "trigger": "near_limit",
    }
    summary = (data_dir / "runs" / run_id / "summary.md").read_text()
    assert "- routing: " + format_dispatch_decision(decision) in summary
    calls = {c["session_id"].rsplit("-", 1)[-1]: c for c in fake_pi.calls() if c["session_id"]}
    for stage, model in (("implement", OVERFLOW), ("review", task.models["review"].render())):
        argv = calls[stage]["argv"]
        assert argv[argv.index("--model") + 1] == model
    human = routing_cli.invoke(app, ["log", run_id, "--data-dir", str(data_dir)])
    assert human.exit_code == 0, human.output
    assert "implement: implement_overflow" in human.output


def test_cli_overflow_is_skipped_by_the_reviewer_stop_at(
    dispatch_task, routing_cli, config, ledger, data_dir, fake_pi, monkeypatch
):
    config["routing"]["plan"]["enabled"] = False
    config["routing"]["implement"]["enabled"] = False
    _configure_overflow(config)
    config["routing"]["implement"]["overflow_at"] = 0.8
    config["subscriptions"]["openai-codex"]["stop_at"] = 0.8
    for module in (commands, admission):
        monkeypatch.setattr(
            module, "usage", lambda ledger, config, now, **kwargs: _readings(codex=0.85, now=now)
        )
    task = dispatch_task()
    decision = admission.decide(ledger, config, ProjectScope(), no_caps=True, forks=False)
    assert decision.task.models["implement"].render() == OVERFLOW
    assert decision.routing[0]["reason"] == "implement_overflow"
    blocked = admission.decide(ledger, config, ProjectScope(), no_caps=False, forks=False)
    assert blocked.next_task is None
    (skip,) = blocked.skips
    assert skip.task_id == task.task_id
    assert "openai-codex" in skip.payload["reason"]
    result = routing_cli.invoke(
        app, ["work", "--once", "--json", "--no-notify", "--data-dir", str(data_dir)]
    )
    assert result.exit_code == 0, result.output
    assert "openai-codex" in result.output
    assert ledger.list_runs() == []
    assert not any(c["session_id"] for c in fake_pi.calls())


@pytest.mark.parametrize("held", [None, "opencode-go", "openai-codex"])
def test_cli_dispatch_routes_before_provider_holds(
    dispatch_task, routing_cli, ledger, data_dir, fake_pi, held
):
    task = dispatch_task()
    snapshot = task.source_path.read_text()
    if held:
        ledger.hold_provider(held, time.time() + 3600, "quota")
    result = routing_cli.invoke(
        app, ["work", "--once", "--json", "--no-notify", "--data-dir", str(data_dir)]
    )
    assert result.exit_code == 0, result.output
    runs = ledger.list_runs()
    if held == "openai-codex":
        assert runs == []
        assert "quota:openai-codex" in result.output
        assert not any(c["session_id"] for c in fake_pi.calls())
        return
    assert len(runs) == 1 and runs[0]["model_implement"] == CODEX
    run_id = runs[0]["run_id"]
    calls = {c["session_id"].rsplit("-", 1)[-1]: c for c in fake_pi.calls() if c["session_id"]}
    plan_argv = calls["plan"]["argv"]
    implement_argv = calls["implement"]["argv"]
    assert plan_argv[plan_argv.index("--model") + 1] == task.models["plan"].render()
    assert implement_argv[implement_argv.index("--model") + 1] == CODEX
    assert PLAN in Path(implement_argv[-1].removeprefix("@")).read_text()
    events = [e["payload"] for e in ledger.events(run_id) if e["type"] == "routing"]
    assert [e["lever"] for e in events] == ["plan", "implement"]
    run_dir = data_dir / "runs" / run_id
    summary = (run_dir / "summary.md").read_text()
    for decision in events:
        assert "- routing: " + format_dispatch_decision(decision) in summary
    assert (run_dir / "task.md").read_text() == snapshot
    assert ledger.get_task(task.task_id)["snapshot"] == snapshot
    logged = routing_cli.invoke(app, ["log", run_id, "--json", "--data-dir", str(data_dir)])
    assert logged.exit_code == 0, logged.output
    assert [
        json.loads(line)["payload"]
        for line in logged.output.splitlines()
        if json.loads(line)["type"] == "routing"
    ] == events
    human = routing_cli.invoke(app, ["log", run_id, "--data-dir", str(data_dir)])
    assert human.exit_code == 0, human.output
    assert "plan: plan_headroom" in human.output
    assert "implement: implement_no_headroom" in human.output


@pytest.mark.parametrize("selected_block,no_caps", [(False, False), (True, False), (True, True)])
def test_cli_caps_inspect_effective_task(
    dispatch_task, routing_cli, config, ledger, data_dir, selected_block, no_caps
):
    dispatch_task()
    config["subscriptions"]["opencode-go"]["stop_at"] = 0.8
    if selected_block:
        config["subscriptions"]["openai-codex"].update(
            stop_at=0.8,
            monthly_limit_usd={"gpt-6-astra": 1},
            default_monthly_limit_usd=1,
        )
    args = ["work", "--once", "--json", "--no-notify", "--data-dir", str(data_dir)]
    if no_caps:
        args.append("--no-caps")
    result = routing_cli.invoke(app, args)
    assert result.exit_code == 0, result.output
    runs = ledger.list_runs()
    if selected_block and not no_caps:
        assert runs == []
        assert "never_startable:openai-codex" in result.output
    else:
        assert len(runs) == 1 and runs[0]["model_implement"] == CODEX


def test_cli_dry_run_previews_routing_without_recording(
    dispatch_task, routing_cli, ledger, data_dir, tmp_project, fake_pi
):
    task = dispatch_task()
    snapshot = task.source_path.read_text()
    result = routing_cli.invoke(app, ["work", "--dry-run", "--json", "--data-dir", str(data_dir)])
    assert result.exit_code == 0, result.output
    preview = json.loads(result.output)
    argv = preview["argv"]
    assert argv[argv.index("--model") + 1] == CODEX
    assert ledger.list_runs() == []
    assert not Path(preview["run_dir"]).exists()
    assert not (tmp_project / ".helmraiser" / "worktrees").exists()
    assert not any(c["session_id"] for c in fake_pi.calls())
    assert ledger.get_task(task.task_id)["snapshot"] == snapshot


def test_disabled_dispatch_does_not_acquire_usage(
    dispatch_task, config, ledger, monkeypatch, parsed_tasks
):
    def refuse(*args, **kwargs):
        pytest.fail("disabled dispatch must not acquire usage")

    monkeypatch.setattr(admission, "live_for", refuse)
    monkeypatch.setattr(admission, "usage", refuse)
    task = dispatch_task()
    decision = admission.decide(ledger, config, ProjectScope(), no_caps=True, forks=False)
    assert decision.task is parsed_tasks[-1] and (decision.task, decision.routing) == (task, [])


@pytest.mark.parametrize(
    "enabled,held,blocked",
    [
        (True, "opencode-go", False),
        (True, "openai-codex", True),
        (False, "opencode-go", True),
    ],
)
def test_supervisor_previews_routing_without_events(
    dispatch_task, routing_cli, config, ledger, data_dir, monkeypatch, enabled, held, blocked
):
    config["routing"]["plan"]["enabled"] = enabled
    config["routing"]["implement"]["enabled"] = enabled
    task = dispatch_task()
    snapshot = task.source_path.read_text()
    ledger.hold_provider(held, time.time() + 3600, "quota")
    previews = []

    class PreviewSupervisor:
        def __init__(self, **kwargs):
            self.decide = kwargs["decide"]

        def run(self):
            previews.append(self.decide(ProjectScope.of(), set()))
            return SupervisorResult()

    monkeypatch.setattr(supervisor, "Supervisor", PreviewSupervisor)
    result = routing_cli.invoke(
        app, ["work", "--max-parallel", "2", "--json", "--no-notify", "--data-dir", str(data_dir)]
    )
    assert result.exit_code == 0, result.output
    assert len(previews) == 1
    (preview,) = previews
    if blocked:
        assert preview.next_task is None
        (skip,) = preview.skips
        assert (skip.task_id, skip.payload["reason"]) == (task.task_id, "quota:" + held)
    else:
        assert preview.skips == [] and preview.next_task == ledger.get_task(task.task_id)
    assert ledger.list_runs() == []
    assert ledger.get_task(task.task_id)["snapshot"] == snapshot
    assert not (data_dir / "runs").exists()


POOL_ALPHA = "poolco/alpha:low"
POOL_BETA = "poolco/beta:medium"
POOL_FALLBACK = "backupco/rescue:high"
POOL_REVIEWER = "reviewco/check:high"
PROFILE = "profileco/standard:high"
PROFILE_FALLBACK = "legacyco/rescue:high"


@pytest.fixture
def implement_pool(config):
    config["profiles"].update(implement=PROFILE, fallback=PROFILE_FALLBACK, review=POOL_REVIEWER)
    block = config["routing"]["implement"]["pool"] = {
        "enabled": True,
        "entries": [{"model": POOL_ALPHA, "weight": 1}],
        "control_share": 0,
        "fallback": POOL_FALLBACK,
    }
    return block


def _pool_readings(*, month=0.2, week=None, five_hours=None):
    return {
        "poolco": {
            name: {"fraction": used, "resets_at": NOW + duration / 2, "source": "live"}
            for name, used, duration in (
                ("month", month, 30 * 86400),
                ("week", week, WEEK),
                ("5h", five_hours, 5 * 3600),
            )
            if used is not None
        }
    }


@pytest.mark.parametrize(
    ("sizes", "size", "risk", "outcome", "model"),
    [
        (None, "S", "normal", "pool_selected", POOL_ALPHA),
        (None, "M", "normal", "pool_size_excluded", PROFILE),
        (None, "L", "normal", "pool_size_excluded", PROFILE),
        (None, None, "normal", "pool_size_excluded", PROFILE),
        (["S", "M"], "M", "normal", "pool_selected", POOL_ALPHA),
        (["S", "M"], "L", "normal", "pool_size_excluded", PROFILE),
        (None, "M", "high", "pool_high_risk", PROFILE),
    ],
)
def test_implement_pool_sizes_dispatch(
    dispatch_task, config, implement_pool, sizes, size, risk, outcome, model
):
    if sizes is not None:
        implement_pool["sizes"] = sizes
    task = dispatch_task(risk=risk, **({"size": size} if size is not None else {}))
    effective, (decision,) = route_dispatch(task, config, _pool_readings(), NOW)
    pool = decision["pool"]
    assert decision["reason"] == pool["outcome"] == outcome
    assert pool["size"] == size
    assert effective.models["implement"].render() == model
    if outcome == "pool_size_excluded":
        assert effective is task
        assert pool["entry"] is None
        assert pool["windows"] == {}


def test_implement_pool_sizes_invalid_config(dispatch_task, config, implement_pool):
    implement_pool["sizes"] = []
    task = dispatch_task(risk="normal", size="S")
    effective, (decision,) = route_dispatch(task, config, _pool_readings(), NOW)
    pool = decision["pool"]
    assert effective is task
    assert decision["reason"] == pool["outcome"] == "pool_invalid_config"
    assert "pool.sizes" in pool["error"]


@pytest.mark.parametrize(
    ("used", "remaining", "trigger"),
    [(0.2, 0.5, "plan_headroom"), (0.3, 0.95, "plan_under_max_used")],
)
def test_reviewer_park_automatic_plan(
    dispatch_task, config, implement_pool, used, remaining, trigger
):
    config["routing"]["plan"] = {"enabled": True, "max_used": 0.7}
    readings = _pool_readings() | {
        "openai-codex": {
            "week": {"fraction": used, "resets_at": NOW + WEEK * remaining, "source": "live"}
        }
    }
    task = dispatch_task(risk="normal", size="S", models={"plan": CODEX})
    holds = {"openai-codex": {"until": NOW + 900}}
    for candidate, held, outcome, expected in (
        (task, holds, "pool_selected", "plan_provider_held"),
        (task, {}, "pool_selected", trigger),
        (replace(task, risk="high"), holds, "pool_high_risk", trigger),
    ):
        effective, (plan, implement) = route_dispatch(candidate, config, readings, NOW, held)
        assert (plan["lever"], implement["lever"]) == ("plan", "implement")
        assert implement["pool"]["outcome"] == outcome
        assert plan["reason"] == expected
        assert plan["from"] is candidate.plan is False
        assert plan["to"] is effective.plan is (expected == trigger)
        assert candidate.models["implement"].render() == PROFILE


@pytest.mark.parametrize(
    ("size", "effort"), [("S", "low"), ("M", "high"), ("L", "high"), (None, "high")]
)
def test_implement_pool_choice_thinking(dispatch_task, config, implement_pool, size, effort):
    implement_pool["sizes"] = ["S", "M", "L"]
    implement_pool["entries"][0]["hard_thinking"] = "high"
    task = dispatch_task(risk="normal", **({"size": size} if size else {}))
    effective, (decision,) = route_dispatch(task, config, _pool_readings(), NOW)
    pool = decision["pool"]
    if size is None:
        assert (pool["outcome"], pool["control"], pool["skipped"]) == (
            "pool_size_excluded",
            None,
            [],
        )
        assert pool["entry"] is None
        assert effective.models["implement"].render() == PROFILE
        assert effective.models["fallback"].render() == PROFILE_FALLBACK
    else:
        assert (pool["outcome"], pool["control"], pool["skipped"]) == ("pool_selected", False, [])
        assert effective.models["implement"].render() == pool["entry"] == "poolco/alpha:" + effort
        assert effective.models["fallback"].render() == POOL_FALLBACK
    assert pool["size"] == size
    assert effective.models["review"] is task.models["review"]
    assert task.models["implement"].render() == PROFILE
    assert task.models["fallback"].render() == PROFILE_FALLBACK


def test_implement_pool_choice_filters(dispatch_task, config, implement_pool):
    implement_pool["entries"] = [
        {"model": POOL_ALPHA, "weight": 10},
        {"model": "poolco/alpha:high", "weight": 20},
        {"model": POOL_BETA, "weight": 0.00001},
    ]
    task = dispatch_task(risk="normal", size="S", models={"review": "poolco/alpha:medium"})
    effective, (decision,) = route_dispatch(task, config, _pool_readings(), NOW)
    pool = decision["pool"]
    assert (pool["outcome"], pool["control"]) == ("pool_selected", False)
    assert pool["skipped"] == [
        {"model": POOL_ALPHA, "why": "reviewer_equal"},
        {"model": "poolco/alpha:high", "why": "reviewer_equal"},
    ]
    assert effective.models["implement"].render() == POOL_BETA


@pytest.mark.parametrize(
    ("monthly_limit", "fallback_limit", "survivor", "reason"),
    [
        (6, 100, False, "usage:poolco:5h"),
        (5, 100, True, "never_startable:poolco:5h"),
        (100, 5, False, "never_startable:backupco:5h"),
    ],
)
def test_implement_pool_choice_caps(
    dispatch_task, config, implement_pool, monthly_limit, fallback_limit, survivor, reason
):
    config["subscriptions"]["poolco"] = {
        "stop_at": 0.9,
        "monthly_limit_usd": {"alpha": monthly_limit, "beta": 100},
    }
    config["subscriptions"]["backupco"] = {
        "stop_at": 0.9,
        "default_monthly_limit_usd": fallback_limit,
    }
    if survivor:
        implement_pool["entries"].append({"model": POOL_BETA, "weight": 0.00001})
    # Use a fixed draw that picks alpha whenever it is usable.
    task = replace(
        dispatch_task(risk="normal", size="S"), project=Path("/pool-fixed"), id="sample-0"
    )
    readings = _pool_readings(five_hours=0.1)
    effective, (decision,) = route_dispatch(task, config, readings, NOW, caps_enforced=True)
    pool = decision["pool"]
    assert (pool["outcome"], pool["control"]) == (
        "pool_selected" if survivor else "pool_capped",
        False,
    )
    assert pool["skipped"] == [{"model": POOL_ALPHA, "why": reason}]
    assert effective.models["implement"].render() == (POOL_BETA if survivor else PROFILE)
    uncapped, (decision,) = route_dispatch(task, config, readings, NOW, caps_enforced=False)
    assert (decision["reason"], decision["pool"]["skipped"]) == ("pool_selected", [])
    assert uncapped.models["implement"].render() == POOL_ALPHA


@pytest.mark.parametrize(
    (
        "risk",
        "pool_overrides",
        "models",
        "experiment",
        "held",
        "month",
        "week",
        "five_hours",
        "outcome",
        "control",
    ),
    [
        ("high", {"entries": []}, {}, True, True, None, None, None, "invalid_config", None),
        ("high", {}, {}, True, True, None, None, None, "experiment_active", None),
        (
            "high",
            {"fallback": "reviewco/check:low"},
            {},
            False,
            True,
            None,
            None,
            None,
            "high_risk",
            None,
        ),
        (
            None,
            {"fallback": "reviewco/check:low"},
            {},
            False,
            True,
            None,
            None,
            None,
            "risk_unassessed",
            None,
        ),
        (
            "normal",
            {"fallback": "reviewco/check:low"},
            {},
            False,
            True,
            None,
            None,
            None,
            "fallback_is_reviewer",
            None,
        ),
        (
            "normal",
            {},
            {"fallback": "reviewco/check:low"},
            False,
            True,
            None,
            None,
            None,
            "fallback_is_reviewer",
            None,
        ),
        ("normal", {}, {}, False, True, None, None, None, "provider_held", None),
        ("normal", {}, {}, False, False, None, 0.8, 0.8, "no_month_reading", None),
        ("normal", {}, {}, False, False, 0.9, 0.8, 0.8, "month_ahead", None),
        ("normal", {"control_share": 0.25}, {}, False, False, 0.2, 0.8, 0.8, "week_busy", None),
        ("normal", {"control_share": 0.25}, {}, False, False, 0.2, 0.1, 0.8, "5h_busy", None),
        (
            "normal",
            {"control_share": 0.25},
            {"review": "poolco/alpha:high"},
            False,
            False,
            0.2,
            None,
            None,
            "control",
            True,
        ),
        (
            "normal",
            {},
            {"review": "poolco/alpha:high"},
            False,
            False,
            0.2,
            None,
            None,
            "reviewer_equal",
            False,
        ),
        ("normal", {}, {}, False, False, 0.2, None, 0.1, "capped", False),
        ("normal", {}, {}, False, False, 0.2, None, None, "selected", False),
        (
            "normal",
            {"fallback": "reviewco/check:low"},
            {"fallback": "ownco/own:low"},
            False,
            False,
            0.2,
            None,
            None,
            "selected",
            False,
        ),
    ],
)
def test_implement_pool_outcomes(
    dispatch_task,
    config,
    implement_pool,
    risk,
    pool_overrides,
    models,
    experiment,
    held,
    month,
    week,
    five_hours,
    outcome,
    control,
):
    implement_pool.update(pool_overrides)
    task = replace(
        dispatch_task(size="S", models=models, **({"risk": risk} if risk else {})),
        project=Path("/pool-fixed"),
        id="sample-1",
    )
    if outcome == "capped":
        config["subscriptions"]["poolco"] = {"stop_at": 0.9, "monthly_limit_usd": {"alpha": 6}}
    effective, (decision,) = route_dispatch(
        task,
        config,
        _pool_readings(month=month, week=week, five_hours=five_hours),
        NOW,
        {"poolco": {"until": NOW + 3600}} if held else None,
        experiment_active=experiment,
        caps_enforced=outcome == "capped",
    )
    pool = decision["pool"]
    assert decision["lever"] == "implement"
    assert decision["reason"] == pool["outcome"] == "pool_" + outcome
    assert (pool["control"], pool["risk"], pool["size"]) == (control, risk, "S")
    assert decision["from"] == PROFILE
    assert decision["to"] == (POOL_ALPHA if outcome == "selected" else PROFILE)
    assert pool["entry"] == (POOL_ALPHA if outcome == "selected" else None)
    if outcome == "selected":
        fallback = models.get("fallback", POOL_FALLBACK)
        assert pool["fallback"] == {
            "from": models.get("fallback", PROFILE_FALLBACK),
            "to": fallback,
        }
        assert effective.models["fallback"].render() == fallback
        assert effective.models["review"] == task.models["review"]
    else:
        assert "fallback" not in pool
        assert effective is task
    if outcome == "invalid_config":
        assert "entries" in pool["error"]
    else:
        assert "error" not in pool
        assert "poolco" in decision["headroom"]
    if outcome in {"reviewer_equal", "capped"}:
        assert pool["skipped"] == [
            {
                "model": POOL_ALPHA,
                "why": "reviewer_equal" if outcome == "reviewer_equal" else "usage:poolco:5h",
            }
        ]
    else:
        assert pool["skipped"] == []
    if outcome in {
        "invalid_config",
        "experiment_active",
        "high_risk",
        "risk_unassessed",
        "fallback_is_reviewer",
        "provider_held",
    }:
        assert pool["windows"] == {}
    else:
        assert set(pool["windows"]) == {
            name
            for name, used in (("month", month), ("week", week), ("5h", five_hours))
            if used is not None
        }


@pytest.mark.parametrize(
    ("guard", "reason"),
    [
        ("provenance", "unknown_implement_provenance"),
        ("explicit", "explicit_implement"),
        ("profile", "missing_profile"),
        ("review", "missing_profile"),
    ],
)
def test_implement_pool_precedence(dispatch_task, config, implement_pool, guard, reason):
    task = dispatch_task(
        risk="normal", **({"models": {"implement": "ownco/own:low"}} if guard == "explicit" else {})
    )
    implement_pool["entries"] = []
    if guard == "provenance":
        task = replace(task, explicit_models=None)
    elif guard == "profile":
        del config["profiles"]["implement"]
    elif guard == "review":
        task = replace(
            task, models={role: model for role, model in task.models.items() if role != "review"}
        )
    effective, (decision,) = route_dispatch(
        task, config, _pool_readings(), NOW, experiment_active=True
    )
    assert effective is task
    assert decision["reason"] == reason
    assert "pool" not in decision


def test_implement_pool_needs_no_fallback_profile(dispatch_task, config, implement_pool):
    del config["profiles"]["fallback"]
    task = dispatch_task(risk="normal", size="S")
    effective, (decision,) = route_dispatch(task, config, _pool_readings(), NOW)
    assert decision["reason"] == "pool_selected"
    assert decision["pool"]["fallback"] == {"from": None, "to": POOL_FALLBACK}
    assert effective.models["fallback"].render() == POOL_FALLBACK
    config["routing"]["implement"].update(enabled=True, overflow="overflowco/other:low")
    effective, (decision,) = route_dispatch(task, config, {}, NOW, {"profileco": {}})
    assert effective is task
    assert decision["reason"] == "pool_no_month_reading"


@pytest.mark.parametrize(
    (
        "risk",
        "month",
        "control",
        "profile_used",
        "held",
        "overflow_enabled",
        "paced",
        "pool_outcome",
        "reason",
    ),
    [
        ("normal", 0.2, 0.25, 0.95, True, True, True, "pool_control", "pool_control"),
        ("normal", 0.2, 0, 0.95, True, True, True, "pool_selected", "pool_selected"),
        ("high", 0.2, 0, 0.95, False, True, False, "pool_high_risk", "pool_high_risk"),
        (None, 0.2, 0, 0.95, False, True, False, "pool_risk_unassessed", "pool_risk_unassessed"),
        ("high", 0.2, 0, 0.95, False, True, True, "pool_high_risk", "implement_no_headroom"),
        (None, 0.2, 0, 0.2, True, True, True, "pool_risk_unassessed", "large_task_headroom"),
        ("normal", None, 0, 0.95, False, True, True, "pool_no_month_reading", "implement_overflow"),
        (
            "normal",
            None,
            0,
            0.95,
            False,
            False,
            True,
            "pool_no_month_reading",
            "implement_no_headroom",
        ),
        ("normal", None, 0, 0.2, False, True, True, "pool_no_month_reading", "large_task_headroom"),
        (
            "normal",
            None,
            0,
            0.2,
            False,
            True,
            False,
            "pool_no_month_reading",
            "pool_no_month_reading",
        ),
    ],
)
def test_implement_pool_legacy_levers(
    dispatch_task,
    config,
    implement_pool,
    risk,
    month,
    control,
    profile_used,
    held,
    overflow_enabled,
    paced,
    pool_outcome,
    reason,
):
    implement_pool["sizes"] = ["S", "M", "L"]
    implement_pool["control_share"] = control
    overflow = "overflowco/other:low"
    config["routing"]["implement"].update(
        enabled=paced, overflow=overflow if overflow_enabled else None
    )
    task = replace(
        dispatch_task(size="L", **({"risk": risk} if risk else {})),
        project=Path("/pool-fixed"),
        id="sample-1",
    )
    readings = _pool_readings(month=month)
    readings.update(
        {
            name: {"week": {"fraction": used, "resets_at": NOW + WEEK / 2, "source": "live"}}
            for name, used in (("profileco", profile_used), ("legacyco", 0.2), ("overflowco", 0.2))
        }
    )
    holds = {"profileco": {}} if held else {}
    effective, (decision,) = route_dispatch(task, config, readings, NOW, holds)
    assert decision["pool"]["outcome"] == pool_outcome
    assert decision["reason"] == reason
    assert effective.models["implement"].render() == {
        "pool_selected": POOL_ALPHA,
        "implement_overflow": overflow,
        "implement_no_headroom": PROFILE_FALLBACK,
        "large_task_headroom": PROFILE_FALLBACK,
    }.get(reason, PROFILE)
    if pool_outcome in {"pool_control", "pool_selected", "pool_high_risk", "pool_risk_unassessed"}:
        assert decision["overflow"] == {"model": overflow, "outcome": pool_outcome, "trigger": None}
    if risk != "normal":
        implement_pool["enabled"] = False
        legacy, (decision,) = route_dispatch(task, config, readings, NOW, holds)
        assert decision["reason"] == "implement_overflow"
        assert legacy.models["implement"].render() == overflow


@pytest.mark.parametrize("disabled", [False, True])
def test_implement_pool_disabled(dispatch_task, config, ledger, monkeypatch, disabled):
    implement = config["routing"]["implement"]
    _configure_overflow(config)
    task = dispatch_task(risk="normal")
    readings = _readings(codex=0.95)
    legacy = route_dispatch(task, config, readings, NOW)
    if disabled:
        implement["pool"] = {"enabled": False, "entries": None}
    assert route_dispatch(task, config, readings, NOW) == legacy
    assert "pool" not in legacy[1][0]
    implement.pop("overflow")

    def refuse(*args, **kwargs):
        pytest.fail("pool off with no other lever must not read usage")

    monkeypatch.setattr(admission, "live_for", refuse)
    monkeypatch.setattr(admission, "usage", refuse)
    decision = admission.decide(ledger, config, ProjectScope(), no_caps=True, forks=False)
    assert (decision.task, decision.routing) == (task, [])


def test_implement_pool_stable_draw(dispatch_task, config, implement_pool):
    # Include two efforts of the same model so weights apply to entries, not model IDs.
    beta = "poolco/alpha:medium"
    implement_pool.update(
        control_share=0.25,
        entries=[
            {"model": POOL_ALPHA, "weight": 1.7e308 / 3},
            {"model": beta, "weight": 1.7e308},
        ],
    )
    task = replace(dispatch_task(risk="normal", size="S"), project=Path("/pool-fixed"))
    readings = _pool_readings()

    def draw(id_):
        effective, (decision,) = route_dispatch(replace(task, id=id_), config, readings, NOW)
        return decision["reason"], effective.models["implement"].render()

    for id_, expected in [
        ("sample-1", ("pool_control", PROFILE)),
        ("sample-4", ("pool_selected", POOL_ALPHA)),
        ("sample-0", ("pool_selected", beta)),
    ]:
        assert draw(id_) == draw(id_) == expected
    choices = [draw(f"sample-{n}")[1] for n in range(600)]
    control = choices.count(PROFILE)
    assert control / len(choices) == pytest.approx(0.25, abs=0.06)
    assert choices.count(POOL_ALPHA) / (len(choices) - control) == pytest.approx(0.25, abs=0.06)


@pytest.mark.parametrize("same_implement", [False, True])
async def test_implement_pool_resume_restores_fallback(
    dispatch_task, config, implement_pool, make_run, ledger, data_dir, same_implement
):
    if same_implement:
        config["profiles"]["implement"] = POOL_ALPHA
    original = dispatch_task(risk="normal", size="S", policy="approve-plan-first")
    snapshot = original.source_path.read_text()
    task, decisions = route_dispatch(original, config, _pool_readings(), NOW)
    (decision,) = decisions
    assert decision["reason"] == "pool_selected"
    assert (decision["from"] == decision["to"]) is same_implement
    run, _ = make_run(task, _adapter(), routing_decisions=decisions)
    paused = await run.run()
    assert paused.pending_approval == "plan"
    row = ledger.get_run(run.run_id)
    assert (row["model_implement"], row["model_fallback"]) == (POOL_ALPHA, POOL_FALLBACK)
    _assert_recorded(run, ledger, decisions)
    pending = ledger.pending_approval(run.run_id)
    ledger.decide_approval(pending["id"], "approved", "go")
    config["profiles"].update(implement="newco/standard:low", fallback="newco/rescue:low")
    del config["routing"]["implement"]["pool"]
    adapter = ScriptedPiAdapter(
        {
            "implement": [
                PiScript(ok=False, error_kind="quota", error_message="429 rate limit hit"),
                PiScript(files=[("done.txt", "ok\n")]),
            ],
            "review": PiScript(final_text=REVIEW),
        }
    )
    resumed = GovernedRun.resume(
        run.run_id,
        config=config,
        ledger=ledger,
        data_dir=data_dir,
        adapter_factory=lambda state, isolation: adapter,
        pi_version="0.87.1",
        auth_check=lambda model: None,
    )
    outcome = await resumed.run()
    assert outcome.pending_approval == "merge"
    assert [call.model.render() for call in adapter.calls_for("implement")] == [
        POOL_ALPHA,
        POOL_FALLBACK,
    ]
    assert adapter.calls_for("review")[0].model.render() == POOL_REVIEWER
    _assert_recorded(resumed, ledger, decisions)
    assert original.source_path.read_text() == snapshot
    assert resumed.rundir.task_md.read_text() == snapshot
    assert ledger.get_task(task.task_id)["snapshot"] == snapshot
