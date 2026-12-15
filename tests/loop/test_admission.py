"""Queued-task admission against a real queue and controlled external inputs."""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from itertools import count
from types import MappingProxyType
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from helmraiser.cli import app, commands
from helmraiser.cli.commands import _held_rows, _held_text
from helmraiser.config import SUBSCRIPTION_TEMPLATES, models_not_configured_message
from helmraiser.ledger.db import Ledger, ProjectScope
from helmraiser.leeboard import HoldGate
from helmraiser.loop import admission, experiments, spend
from helmraiser.loop.batch import snapshot_items
from helmraiser.loop.experiments import Fork, RunArm
from helmraiser.task.loader import TaskLoadError, render_task
from helmraiser.task.model import PRIORITY_RANK, Budget, ModelSpec, VerifyStep
from tests.ledger.test_db import make_spec, make_v12_ledger, run_row

NOW = 1_790_000_000.0
HOLDS = [{"id": "hold-one", "title": "Wait", "release": "review the queue"}]


def queue_spec(ledger, project, name, **overrides):
    task = make_spec(project, name, **overrides)
    ledger.upsert_task(task, render_task(task))
    return task


def queue_batch(ledger, number=1, *, priority="normal", queued_at=NOW, provider="a", snapshot=True):
    job_id = f"batch-{number:08x}"
    ledger.create_batch_job(
        {
            "job_id": job_id,
            "priority": PRIORITY_RANK[priority],
            "model": f"{provider}/model",
            "provider": provider,
            "items_total": 1,
            "concurrency": 1,
            "estimate": {},
            "options": {},
        }
    )
    with closing(sqlite3.connect(ledger.db_path)) as conn, conn:
        conn.execute("UPDATE batch_jobs SET queued_at = ? WHERE job_id = ?", (queued_at, job_id))
    if snapshot:
        snapshot_items(ledger.db_path.parent, job_id, [{"id": "one", "prompt": "Judge this"}], None)
    return job_id


@pytest.mark.parametrize(
    "queue, kwargs, next_name, expected_skips",
    [
        pytest.param((), {}, None, [], id="empty"),
        pytest.param(("clean", "invalid"), {}, "clean", [], id="clean"),
        pytest.param(("invalid", "clean"), {}, "clean", [("invalid", "invalid")], id="invalid"),
        pytest.param(("models",), {}, None, [("models", "models")], id="models"),
        pytest.param(("held", "other"), {}, "other", [("provider", "held")], id="provider"),
        pytest.param(("invalid", "clean"), {"exclude": ("invalid",)}, "clean", [], id="exclude"),
        pytest.param(("paused",), {}, None, [], id="paused"),
        pytest.param(
            ("invalid", "clean"), {"max_skips": 1}, None, [("invalid", "invalid")], id="limit"
        ),
        pytest.param(
            ("invalid", "models"),
            {"max_skips": 1, "require_base_models": True},
            None,
            [("invalid", "invalid")],
            id="invalid-before-base-models",
        ),
        pytest.param(("invalid", "clean"), {"max_skips": 0}, None, [], id="zero-limit"),
    ],
)
def test_decide_queue(ledger, tmp_project, config, queue, kwargs, next_name, expected_skips):
    overrides = {
        "invalid": {"verify": ()},
        "other": {"models": {"implement": ModelSpec("b/impl"), "review": ModelSpec("b/review")}},
    }
    tasks = {
        name: queue_spec(ledger, tmp_project, name, **overrides.get(name, {})) for name in queue
    }
    if "models" in queue:
        del config["profiles"]["plan"]
    until = 4_000_000_000.0
    if "held" in queue:
        ledger.hold_provider("a", until, "quota")
    paused = None
    if "paused" in queue:
        ledger.pause_queue("maintenance")
        paused = {"reason": "maintenance", "until": None}
    kwargs = dict(kwargs)
    if "exclude" in kwargs:
        kwargs["exclude"] = tuple(tasks[name].task_id for name in kwargs["exclude"])

    result = admission.decide(ledger, config, ProjectScope(), **kwargs)

    assert result.paused == paused
    assert result.errors == []
    assert result.routing == [] and result.fork is None
    if next_name is None:
        assert result.next_task is None and result.task is None
    else:
        task_id = tasks[next_name].task_id
        assert result.next_task == ledger.get_task(task_id)
        assert result.task.task_id == task_id
    assert [(s.kind, s.task_id) for s in result.skips] == [
        (kind, tasks[name].task_id) for kind, name in expected_skips
    ]
    assert result.checked_projects == ({str(tmp_project)} if next_name or expected_skips else set())
    invalid = "at least one verify step is required for a queued task"
    payloads = {
        "invalid": {"errors": [invalid]},
        "models": {"reason": "models_not_configured", "missing": ["plan"]},
        "provider": {"reason": "quota:a", "until": until},
    }
    texts = {
        "invalid": f"invalid: {invalid}",
        "models": models_not_configured_message(["plan"]),
        "provider": f"a out of quota until {datetime.fromtimestamp(until):%H:%M}",
    }
    for skip in result.skips:
        assert not skip.is_hold
        assert skip.to_json() == {"skipped": skip.task_id, **payloads[skip.kind]}
        assert skip.text == texts[skip.kind]


def test_work_dry_run_agrees_with_limited_decide(
    ledger, tmp_project, config, data_dir, fake_pi, monkeypatch
):
    first = queue_spec(ledger, tmp_project, "first", priority="critical", verify=())
    second = queue_spec(ledger, tmp_project, "second", priority="normal")
    queue_spec(ledger, tmp_project, "third", priority="low")
    scope = ProjectScope()

    skipped = admission.decide(
        ledger, config, scope, forks=False, max_skips=1, require_base_models=True
    )
    assert skipped.next_task is None and skipped.errors == []
    (skip,) = skipped.skips
    assert (skip.kind, skip.task_id) == ("invalid", first.task_id)
    selected = admission.decide(
        ledger,
        config,
        scope,
        forks=False,
        max_skips=1,
        require_base_models=True,
        exclude={first.task_id},
    )
    assert selected.skips == [] and selected.errors == []
    assert selected.next_task == ledger.get_task(second.task_id)

    monkeypatch.setattr(commands, "load_config", lambda: config)
    result = CliRunner().invoke(
        app, ["work", "--once", "--dry-run", "--json", "--data-dir", str(data_dir)]
    )

    assert result.exit_code == 0, result.output
    skip_line, preview, *_ = map(json.loads, result.output.splitlines())
    assert skip_line == skip.to_json()
    assert preview["dry_run"] is True and preview["task_id"] == selected.next_task["task_id"]
    assert ledger.list_runs() == []
    assert fake_pi.calls() == []


@pytest.mark.parametrize("as_json", [False, True])
def test_work_reports_missing_task_override_despite_configured_profile(
    ledger, tmp_project, config, data_dir, fake_pi, monkeypatch, as_json
):
    task = queue_spec(ledger, tmp_project, "empty-plan", models={"plan": ModelSpec("", "high")})
    monkeypatch.setattr(commands, "load_config", lambda: config)
    args = ["work", "--once", "--dry-run", "--data-dir", str(data_dir)]
    if as_json:
        args.append("--json")

    result = CliRunner().invoke(app, args)

    assert result.exit_code == 2, result.output
    if as_json:
        assert json.loads(result.output) == {"error": "models_not_configured", "missing": ["plan"]}
    else:
        assert result.output.strip() == models_not_configured_message(["plan"])
    assert ledger.get_task(task.task_id)["status"] == "queued"
    assert ledger.list_runs() == []
    assert fake_pi.calls() == []


def test_work_requires_base_models_before_forking(
    ledger, tmp_project, config, data_dir, fake_pi, monkeypatch
):
    del config["profiles"]["plan"]
    first = queue_spec(
        ledger,
        tmp_project,
        "held",
        priority="critical",
        models={"plan": ModelSpec("a/plan"), "implement": ModelSpec("held/impl")},
        experiment=False,
    )
    second = queue_spec(
        ledger, tmp_project, "would-fork", verify=(VerifyStep("marker", "test -f done.txt"),)
    )
    until = 4_000_000_000.0
    ledger.hold_provider("held", until, "quota")
    experiment_id = ledger.start_experiment(
        "e",
        {name: {"models": {"plan": {"model": f"a/plan-{name}"}}} for name in ("A", "B")},
        quota_brake=0.85,
    )
    monkeypatch.setattr(admission, "live_for", lambda *args: {})
    monkeypatch.setattr(
        admission, "usage", lambda *args, **kwargs: {"openai-codex": {"week": {"fraction": 0.2}}}
    )
    monkeypatch.setattr(commands, "load_config", lambda: config)
    fake_pi.write_script(
        {
            "sessions": {
                "*-implement": {"files": [["done.txt", "ok\n"]]},
                "*-review": {"text": '```json\n{"verdict":"pass","findings":[]}\n```'},
            }
        }
    )

    result = CliRunner().invoke(app, ["work", "--once", "--json", "--data-dir", str(data_dir)])

    assert result.exit_code == 2, result.output
    hold, error = map(json.loads, result.output.splitlines())
    assert hold == {"skipped": first.task_id, "reason": "quota:held", "until": until}
    assert error == {"error": "models_not_configured", "missing": ["plan"]}
    assert ledger.get_task(second.task_id)["status"] == "queued"
    assert ledger.list_runs() == []
    assert ledger.get_pair(experiment_id, second.task_id) is None
    assert fake_pi.calls() == []


@pytest.fixture
def second_project(tmp_path, git_init):
    project = tmp_path / "second"
    project.mkdir()
    git_init(project)
    return project


@pytest.mark.parametrize("max_skips", [None, 1])
def test_decide_task_error(ledger, tmp_project, second_project, config, max_skips, monkeypatch):
    bad = queue_spec(ledger, tmp_project, "bad", extra={"env": "not-a-mapping"})
    queue_spec(ledger, tmp_project, "sibling")
    other = queue_spec(ledger, second_project, "other")
    parse = Mock(wraps=admission.parse_task)
    monkeypatch.setattr(admission, "parse_task", parse)

    result = admission.decide(ledger, config, ProjectScope(), max_skips=max_skips)

    assert result.skips == []
    (error,) = result.errors
    assert (error.task_id, error.project) == (bad.task_id, str(tmp_project))
    assert isinstance(error.error, TaskLoadError)
    assert str(error.error) == "env must be a mapping of KEY: VALUE"
    paths = [call.args[1] for call in parse.call_args_list]
    if max_skips is None:
        assert paths == [bad.source_path, other.source_path]
        assert result.next_task == ledger.get_task(other.task_id)
        assert result.task.task_id == other.task_id
        assert result.checked_projects == frozenset({str(second_project)})
    else:
        assert paths == [bad.source_path]
        assert result.next_task is None and result.task is None
        assert result.checked_projects == frozenset()


@pytest.fixture
def fixed_clock(monkeypatch):
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime.fromtimestamp(NOW)
    monkeypatch.setattr(admission, "datetime", clock)


@pytest.mark.parametrize("kind,budget", [("caps", 0.3), ("never_startable", 5.0)])
@pytest.mark.parametrize("no_caps", [False, True])
def test_decide_caps(ledger, tmp_project, config, fixed_clock, kind, budget, no_caps):
    model = "opencode-go/mystery"
    config["subscriptions"]["opencode-go"] = {
        **SUBSCRIPTION_TEMPLATES["opencode-go"],
        "live": None,
        "stop_at": 0.9,
        "projection_usd": budget,
    }
    if kind == "caps":
        spent = queue_spec(ledger, tmp_project, "spent", status="landed")
        ledger.create_run(
            {
                **run_row("spent", spent.task_id, str(tmp_project), "landed"),
                "model_review": model,  # Without an iteration, spend is attributed to review.
                "cost_usd": 2.85,
                "started_at": NOW - 60,
                "ended_at": NOW - 60,
            }
        )
    task = queue_spec(
        ledger,
        tmp_project,
        "first",
        models={"implement": ModelSpec(model, "high")},
        budget=Budget(budget, 90, 4),
    )

    result = admission.decide(ledger, config, ProjectScope(), no_caps=no_caps)

    assert not result.errors
    if no_caps:
        assert result.next_task == ledger.get_task(task.task_id)
        assert result.skips == []
        return
    assert result.next_task is None
    (skip,) = result.skips
    assert (skip.kind, skip.task_id, skip.is_hold) == (kind, task.task_id, False)
    reason = f"{'usage' if kind == 'caps' else kind}:opencode-go:5h"
    if kind == "caps":
        until = NOW - 60 + 5 * 3600
        assert skip.to_json() == {
            "skipped": task.task_id,
            "reason": reason,
            "fraction": 0.95,
            "projection_usd": 0.3,
            "until": until,
        }
        assert skip.text == (
            f"{reason} (95% used + $0.3 projected; fits again {datetime.fromtimestamp(until):%H:%M})"
        )
    else:
        assert skip.to_json() == {
            "skipped": task.task_id,
            "reason": reason,
            "model": model,
            "projected": 1.6667,
            "stop_at": 0.9,
            "projection_usd": 5.0,
        }
        assert skip.text == (
            f"{reason}: will never start: projected $5 on {model} is 167% of the opencode-go "
            "5h window, at or over stop_at 90%; lower budget.max_cost_usd or opencode-go "
            "projection_usd, raise stop_at, or pick a model with a larger monthly limit"
        )


@pytest.mark.parametrize("mode", ["blocked", "no-gate", "invalid-first"])
def test_decide_leeboard(ledger, tmp_project, second_project, config, fake_lb, mode):
    fake_lb.write_script({"check": {"exit": 3, "stdout": json.dumps(HOLDS)}})
    invalid = {"verify": ()} if mode == "invalid-first" else {}
    first = queue_spec(ledger, tmp_project, "first", **invalid)
    second = queue_spec(ledger, second_project, "second")
    sibling = queue_spec(ledger, tmp_project, "sibling")
    gate = None if mode == "no-gate" else HoldGate(pytest.fail)
    max_skips = 1 if mode == "invalid-first" else None

    result = admission.decide(ledger, config, ProjectScope(), gate=gate, max_skips=max_skips)

    assert not result.errors
    if mode == "no-gate":
        assert result.next_task == ledger.get_task(first.task_id)
        assert result.skips == []
        assert fake_lb.calls() == []
    elif mode == "invalid-first":
        assert result.next_task is None
        assert [(s.kind, s.task_id) for s in result.skips] == [("invalid", first.task_id)]
        assert fake_lb.calls() == []
    else:
        assert result.next_task is None
        assert [(s.kind, s.task_id) for s in result.skips] == [
            ("leeboard", task.task_id) for task in (first, second, sibling)
        ]
        for skip in result.skips:
            assert not skip.is_hold
            assert skip.to_json() == {"skipped": skip.task_id, "leeboard_hold": HOLDS}
            assert skip.text == "leeboard hold: [hold-one] Wait (release: review the queue)"
        assert [call["argv"] for call in fake_lb.calls()] == [
            ["check", "--blocks", "helmraiser-run", "--cwd", str(project), "--json"]
            for project in (tmp_project, second_project)
        ]


@pytest.mark.parametrize("routing_enabled", [True, False])
def test_decide_shares_readings(
    ledger, tmp_project, second_project, config, fake_lb, monkeypatch, fixed_clock, routing_enabled
):
    config["routing"]["plan"]["enabled"] = routing_enabled
    fake_lb.write_script({f"check@{tmp_project}": {"exit": 3, "stdout": json.dumps(HOLDS)}})
    first = queue_spec(ledger, tmp_project, "first")
    second = queue_spec(ledger, tmp_project, "second")
    other = queue_spec(ledger, second_project, "other")
    readings = {}
    holds = Mock(wraps=ledger.provider_holds)
    live = Mock(return_value={})
    usage = Mock(return_value=readings)
    dispatch = Mock(wraps=admission.route_dispatch)
    stop = Mock(wraps=admission.stop_block)
    monkeypatch.setattr(ledger, "provider_holds", holds)
    monkeypatch.setattr(admission, "live_for", live)
    monkeypatch.setattr(admission, "usage", usage)
    monkeypatch.setattr(admission, "route_dispatch", dispatch)
    monkeypatch.setattr(admission, "stop_block", stop)

    result = admission.decide(
        ledger, config, ProjectScope(), gate=HoldGate(pytest.fail), no_caps=not routing_enabled
    )

    assert not result.errors
    assert [(s.kind, s.task_id) for s in result.skips] == [
        ("leeboard", first.task_id),
        ("leeboard", second.task_id),
    ]
    assert result.next_task == ledger.get_task(other.task_id)
    holds.assert_called_once_with(NOW)
    if routing_enabled:
        live.assert_called_once_with(ledger, config, NOW)
        usage.assert_called_once_with(ledger, config, NOW, live=live.return_value)
        assert [call.args[3] for call in dispatch.call_args_list] == [NOW] * 3
        assert [call.args[3] for call in stop.call_args_list] == [NOW] * 3
        assert all(call.args[2] is readings for call in dispatch.call_args_list)
        assert all(call.args[0] is readings for call in stop.call_args_list)
        assert result.routing == [
            {
                "lever": "plan",
                "from": False,
                "to": False,
                "reason": "no_plan_headroom",
                "headroom": {"openai-codex": {"has_headroom": False}},
            }
        ]
    else:
        live.assert_not_called()
        usage.assert_not_called()
        dispatch.assert_not_called()
        stop.assert_not_called()
        assert result.routing == []


def test_decide_readings_given_does_not_fetch_usage(ledger, tmp_project, config, monkeypatch):
    task = queue_spec(ledger, tmp_project, "first")
    config["routing"]["plan"]["enabled"] = True
    readings = MappingProxyType({})
    live = Mock(return_value={})
    usage = Mock(return_value={})
    dispatch = Mock(wraps=admission.route_dispatch)
    stop = Mock(wraps=admission.stop_block)
    monkeypatch.setattr(admission, "live_for", live)
    monkeypatch.setattr(admission, "usage", usage)
    monkeypatch.setattr(admission, "route_dispatch", dispatch)
    monkeypatch.setattr(admission, "stop_block", stop)

    result = admission.decide(ledger, config, ProjectScope(), forks=False, readings=readings)

    assert result.next_task == ledger.get_task(task.task_id)
    assert not result.errors and not result.skips
    live.assert_not_called()
    usage.assert_not_called()
    dispatch.assert_called_once()
    stop.assert_called_once()
    assert dispatch.call_args.args[2] == readings
    assert stop.call_args.args[0] == readings


def test_decide_shares_readings_with_experiment_brake(
    ledger, tmp_project, config, monkeypatch, fixed_clock
):
    experiment_id = ledger.start_experiment(
        "admission", {"A": {}, "B": {"models": {"implement": "other/m:high"}}}, quota_brake=0.85
    )
    config["routing"]["plan"]["enabled"] = True
    config["subscriptions"]["openai-codex"] = {"stop_at": 0.9}
    tasks = [queue_spec(ledger, tmp_project, f"task-{i}", models={}) for i in range(3)]
    live = Mock(return_value={"openai-codex": {"week": {"fraction": 0.4, "resets_at": NOW + 3600}}})
    usage = Mock(wraps=admission.usage)
    for module in (admission, experiments):
        monkeypatch.setattr(module, "live_for", live)
        monkeypatch.setattr(module, "usage", usage)
    stop = Mock(wraps=admission.stop_block)
    monkeypatch.setattr(admission, "stop_block", stop)

    result = admission.decide(ledger, config, ProjectScope(), survey=True)

    assert not result.errors and not result.skips
    assert result.fork is not None and result.fork.paired
    assert result.fork.experiment_id == experiment_id
    assert result.next_task == ledger.get_task(tasks[0].task_id)
    assert [call.args[2].task_id for call in stop.call_args_list] == [t.task_id for t in tasks]
    assert (live.call_count, usage.call_count) == (1, 1)


def test_decide_does_not_retry_a_failed_usage_read(
    ledger, tmp_project, second_project, config, monkeypatch
):
    first = queue_spec(ledger, tmp_project, "first")
    second = queue_spec(ledger, second_project, "second")
    failure = RuntimeError("cannot read usage")
    read = Mock(side_effect=failure)
    monkeypatch.setattr(admission, "usage", read)

    result = admission.decide(ledger, config, ProjectScope())

    assert result.next_task is None
    assert result.errors == [
        admission.TaskError(first.task_id, str(tmp_project), failure),
        admission.TaskError(second.task_id, str(second_project), failure),
    ]
    read.assert_called_once()


@pytest.mark.parametrize("paired,forks", [(True, True), (False, True), (True, False)])
def test_decide_experiment(ledger, tmp_project, config, monkeypatch, fixed_clock, paired, forks):
    task = queue_spec(ledger, tmp_project, "first")
    ledger.hold_provider("held", NOW + 3600, "quota")
    fork = Fork(
        1,
        {"A": RunArm("A"), "B": RunArm("B", models={"implement": ModelSpec("held/m", "high")})},
        paired=paired,
    )
    choose = Mock(return_value=fork)
    monkeypatch.setattr(experiments, "fork_decision", choose)

    result = admission.decide(ledger, config, ProjectScope(), forks=forks)

    assert not result.errors
    if forks:
        choose.assert_called_once()
        chosen_task, chosen_ledger, chosen_config, now = choose.call_args.args
        assert (chosen_task.task_id, chosen_ledger, chosen_config, now) == (
            task.task_id,
            ledger,
            config,
            NOW,
        )
    else:
        choose.assert_not_called()
    if paired and forks:
        assert result.next_task is None and result.fork is None
        assert [(s.kind, s.task_id) for s in result.skips] == [("provider", task.task_id)]
        assert result.skips[0].to_json() == {
            "skipped": task.task_id,
            "reason": "quota:held",
            "until": NOW + 3600,
        }
    else:
        assert result.next_task == ledger.get_task(task.task_id)
        assert result.skips == []
        assert result.fork is (fork if forks else None)


POOL_MODEL = "poolco/alpha:low"
POOL_FALLBACK = "backupco/rescue:high"
PROFILE_MODEL = "profileco/standard:high"
PROFILE_FALLBACK = "legacyco/rescue:high"


@pytest.fixture
def admission_pool(config):
    config["profiles"].update(
        implement=PROFILE_MODEL, fallback=PROFILE_FALLBACK, review="reviewco/check:high"
    )
    block = config["routing"]["implement"]["pool"] = {
        "enabled": True,
        "entries": [{"model": POOL_MODEL, "weight": 1}],
        "control_share": 0,
        "fallback": POOL_FALLBACK,
    }
    return block


def _implement_pool_queue(ledger, project, name="first", **overrides):
    return queue_spec(
        ledger,
        project,
        name,
        models={},
        explicit_models=frozenset(),
        risk="normal",
        extra={"size": "S"},
        **overrides,
    )


def _implement_pool_usage():
    return {
        "poolco": {
            "month": {"fraction": 0.2, "resets_at": NOW + 15 * 86400, "source": "live"},
            "5h": {"fraction": 0.1, "resets_at": NOW + 3600, "source": "live"},
        }
    }


@pytest.mark.parametrize(
    ("case", "blocked_by"),
    [
        ("selected", None),
        ("control", "reviewco"),
        ("high-risk", "reviewco"),
        ("unassessed", "reviewco"),
        ("pool-off", "reviewco"),
        ("required-plan", "planco"),
        ("explicit-plan", "planco"),
        ("held-implement", "profileco"),
    ],
)
def test_reviewer_park_admission(ledger, tmp_project, config, admission_pool, case, blocked_by):
    name = "first"
    options = {
        "risk": "normal",
        "models": {},
        "explicit_models": frozenset(),
        "extra": {"size": "S"},
    }
    if case == "control":
        admission_pool["control_share"] = 0.5
        name = next(
            slug
            for slug in (f"control-{n}" for n in count())
            if hashlib.sha256(make_spec(tmp_project, slug).task_id.encode()).digest()[0] < 128
        )
    elif case == "high-risk":
        options["risk"] = "high"
    elif case == "unassessed":
        options["risk"] = None
    elif case == "pool-off":
        admission_pool["enabled"] = False
    elif case == "required-plan":
        options.update(policy="approve-plan-first", plan=False, plan_explicit=True)
    elif case == "explicit-plan":
        options.update(plan=True, plan_explicit=True)
    config["profiles"]["plan"] = "planco/plan:high"
    task = queue_spec(ledger, tmp_project, name, **options)
    ledger.hold_provider("reviewco", NOW + 1800, "review quota")
    if blocked_by in ("planco", "profileco"):
        ledger.hold_provider(blocked_by, NOW + 900, "quota")
    if case == "held-implement":
        ledger.hold_provider("poolco", NOW + 900, "pool quota")
    result = admission.decide(
        ledger, config, ProjectScope(), readings=_implement_pool_usage(), now=NOW
    )
    assert not result.errors
    if blocked_by is None:
        assert result.next_task == ledger.get_task(task.task_id)
        assert result.routing[0]["pool"]["outcome"] == "pool_selected"
        assert not result.skips
    else:
        assert result.next_task is None
        (skip,) = result.skips
        assert skip.to_json() == {
            "skipped": task.task_id,
            "reason": f"quota:{blocked_by}",
            "until": NOW + (1800 if blocked_by == "reviewco" else 900),
        }


def test_decide_implement_pool_selection(ledger, tmp_project, config, admission_pool, monkeypatch):
    task = _implement_pool_queue(ledger, tmp_project)
    _implement_pool_queue(ledger, tmp_project, "second")
    readings = _implement_pool_usage()
    usage = Mock(return_value=readings)
    live = Mock(return_value={})
    monkeypatch.setattr(admission, "usage", usage)
    monkeypatch.setattr(admission, "live_for", live)
    args = ledger, config, ProjectScope()

    selected = admission.decide(*args, readings=readings, now=NOW)
    supplied = admission.decide(*args, readings=readings, now=NOW, forks=False, survey=True)
    assert selected == supplied
    usage.assert_not_called()
    live.assert_not_called()
    fetched = admission.decide(*args, now=NOW, forks=False, survey=True)
    assert fetched == selected
    live.assert_called_once_with(ledger, config, NOW)
    usage.assert_called_once_with(ledger, config, NOW, live=live.return_value)
    assert selected.next_task == ledger.get_task(task.task_id)
    assert not selected.errors and not selected.skips
    assert selected.task.models["implement"].render() == POOL_MODEL
    assert selected.task.models["fallback"].render() == POOL_FALLBACK
    assert selected.routing[0]["reason"] == "pool_selected"


@pytest.mark.parametrize(("limit", "block_reason"), [(6, "usage"), (5, "never_startable")])
def test_decide_implement_pool_caps(
    ledger, tmp_project, config, admission_pool, monkeypatch, limit, block_reason
):
    task = _implement_pool_queue(ledger, tmp_project)
    config["subscriptions"]["poolco"] = {
        "stop_at": 0.9,
        "monthly_limit_usd": {"alpha": limit, "beta": 100},
    }
    alternative = "poolco/beta:low"
    admission_pool["entries"].append({"model": alternative, "weight": 0.00001})
    readings = _implement_pool_usage()
    probe = Mock(wraps=spend.stop_block)
    monkeypatch.setattr(spend, "stop_block", probe)
    monkeypatch.setattr(admission, "stop_block", probe)
    args = ledger, config, ProjectScope()
    opts = {"now": NOW, "readings": readings, "forks": False}

    selected = admission.decide(*args, **opts)
    assert selected.next_task == ledger.get_task(task.task_id)
    assert not selected.errors and not selected.skips
    assert selected.task.models["implement"].render() == alternative
    assert selected.routing[0]["reason"] == "pool_selected"
    assert selected.routing[0]["pool"]["skipped"] == [
        {"model": POOL_MODEL, "why": f"{block_reason}:poolco:5h"}
    ]
    first, second, final = [call.args for call in probe.call_args_list]
    assert first[0] is second[0] is final[0] and final[0] == readings
    assert first[3] == second[3] == final[3] == NOW
    assert second[2] is final[2] is selected.task

    admission_pool["entries"].pop()
    capped = admission.decide(*args, **opts)
    assert capped.next_task == selected.next_task
    assert not capped.skips and not capped.errors
    assert capped.task.models["implement"].render() == PROFILE_MODEL
    assert capped.routing[0]["reason"] == "pool_capped"

    probe.reset_mock()
    bypassed = admission.decide(*args, **opts, no_caps=True)
    ledger.set_caps_switch("off")
    uncapped = admission.decide(*args, **opts)
    assert uncapped == bypassed
    assert uncapped.routing[0]["reason"] == "pool_selected"
    assert uncapped.task.models["implement"].render() == POOL_MODEL
    probe.assert_not_called()

    # Toggling caps after routing reads the switch must not make _check reject the selection.
    def toggle_switch():
        ledger.set_caps_switch("on")
        return "off"

    switch = Mock(side_effect=toggle_switch)
    monkeypatch.setattr(ledger, "caps_switch", switch)
    assert admission.decide(*args, **opts) == uncapped
    switch.assert_called_once()
    probe.assert_not_called()


@pytest.mark.parametrize("end_at", [None, NOW + 1])
def test_decide_implement_pool_experiment(
    ledger, tmp_project, config, admission_pool, monkeypatch, end_at
):
    arms = {"A": {}, "B": {"models": {"implement": "armco/variant:high"}}}
    experiment_id = ledger.start_experiment("admission-pool", arms, quota_brake=0.85, end_at=end_at)
    first = _implement_pool_queue(ledger, tmp_project)
    opted_out = _implement_pool_queue(ledger, tmp_project, "opted-out", experiment=False)
    readings = {
        **_implement_pool_usage(),
        "openai-codex": {
            "week": {"fraction": 0.1, "resets_at": NOW + 3600, "source": "live"},
        },
    }
    lookup = Mock(wraps=ledger.active_experiment)
    monkeypatch.setattr(ledger, "active_experiment", lookup)
    args = ledger, config, ProjectScope()
    opts = {"now": NOW, "readings": readings}

    surveyed = admission.decide(*args, **opts, forks=False, survey=True)
    lookup.assert_called_once()
    selected = admission.decide(*args, **opts)
    assert selected.fork is not None and selected.fork.paired and surveyed.fork is None
    assert selected.next_task == surveyed.next_task == ledger.get_task(first.task_id)
    assert selected.task.models == surveyed.task.models
    assert selected.task.models["fallback"].render() == PROFILE_FALLBACK
    assert selected.routing == surveyed.routing
    assert selected.routing[0]["reason"] == "pool_experiment_active"
    opted = admission.decide(*args, **opts, exclude={first.task_id})
    assert opted.next_task == ledger.get_task(opted_out.task_id) and opted.fork is None
    assert opted.routing[0]["reason"] == "pool_experiment_active"
    assert all(not d.errors and not d.skips for d in (surveyed, selected, opted))

    if end_at is not None:
        expired_opts = {"now": end_at, "readings": readings}
        preview = admission.decide(*args, **expired_opts, forks=False, survey=True)
        assert preview.routing[0]["reason"] == "pool_selected"
        assert ledger.experiment_by_id(experiment_id)["status"] == "active"
        assert admission.decide(*args, **expired_opts) == preview
        assert ledger.experiment_by_id(experiment_id)["end_reason"] == "end_at"

    for value in ({"enabled": False}, None):
        if value is None:
            config["routing"]["implement"].pop("pool")
        else:
            config["routing"]["implement"]["pool"] = value
        lookup.reset_mock()
        preview = admission.decide(*args, **opts, forks=False, survey=True)
        assert preview.routing == []
        lookup.assert_not_called()


@pytest.mark.parametrize("paired", [True, False])
def test_decide_implement_pool_experiment_starts_mid_pass(
    ledger, tmp_project, config, admission_pool, monkeypatch, paired
):
    task = _implement_pool_queue(ledger, tmp_project)
    readings = _implement_pool_usage()
    if paired:
        readings["openai-codex"] = {"week": {"fraction": 0.1, "resets_at": NOW + 3600}}
    args = ledger, config, ProjectScope()
    opts = {"now": NOW, "readings": readings}
    before = admission.decide(*args, **opts, forks=False)
    assert before.routing[0]["reason"] == "pool_selected"
    assert before.task.models["fallback"].render() == POOL_FALLBACK

    arms = {"A": {}, "B": {"models": {"implement": "armco/variant:high"}}}
    active_experiment = ledger.active_experiment

    def start_after_first_read():
        row = active_experiment()
        if row is None:
            ledger.start_experiment("mid-pass", arms, quota_brake=0.85)
        return row

    monkeypatch.setattr(ledger, "active_experiment", start_after_first_read)
    selected = admission.decide(*args, **opts)
    preview = admission.decide(*args, **opts, forks=False)

    assert selected.next_task == preview.next_task == ledger.get_task(task.task_id)
    assert not selected.errors and not selected.skips
    assert selected.fork is not None and selected.fork.paired is paired
    assert selected.fork.experiment_id == active_experiment()["id"]
    assert selected.routing == preview.routing
    (decision,) = selected.routing
    assert decision["reason"] == decision["pool"]["outcome"] == "pool_experiment_active"
    assert "fallback" not in decision["pool"]
    assert decision["from"] == decision["to"] == PROFILE_MODEL
    assert selected.task.models == preview.task.models
    assert {
        armed.models["fallback"].render() for armed in selected.fork.tasks(selected.task, config)
    } == {PROFILE_FALLBACK}


def test_decide_implement_pool_does_not_replace_base_model_readiness(
    ledger, tmp_project, config, admission_pool
):
    task = _implement_pool_queue(ledger, tmp_project)
    del config["profiles"]["fallback"]
    args = ledger, config, ProjectScope()
    opts = {"now": NOW, "readings": _implement_pool_usage(), "forks": False}
    preview = admission.decide(*args, **opts)
    assert preview.routing[0]["reason"] == "pool_selected"
    assert preview.task.models["fallback"].render() == POOL_FALLBACK

    work = admission.decide(*args, **opts, require_base_models=True)
    assert work.task is None and work.routing == [] and work.errors == []
    (skip,) = work.skips
    assert (skip.kind, skip.task_id, skip.payload["missing"]) == (
        "models",
        task.task_id,
        ["fallback"],
    )


@pytest.fixture
def project_holder(ledger, second_project):
    holder = queue_spec(ledger, second_project, "holder", status="running")
    ledger.create_run(run_row("running-holder", holder.task_id, str(second_project)))


@pytest.mark.parametrize("max_skips", [None, 2])
def test_decide_survey(
    ledger, tmp_path, tmp_project, second_project, project_holder, config, monkeypatch, max_skips
):
    invalid = queue_spec(ledger, tmp_project, "invalid", verify=())
    project_held = queue_spec(ledger, second_project, "project-held", depends_on=("missing",))
    selected = queue_spec(ledger, tmp_project, "selected")
    bad = queue_spec(ledger, tmp_project, "bad", extra={"env": "not-a-mapping"})
    dependency_held = queue_spec(ledger, tmp_project, "dependency-held", depends_on=("missing",))
    excluded = queue_spec(ledger, tmp_project, "excluded", depends_on=("missing",))
    queue_spec(ledger, tmp_path / "out-of-scope", "out-of-scope", depends_on=("missing",))
    later = queue_spec(ledger, tmp_project, "later")
    later_invalid = queue_spec(ledger, tmp_project, "later-invalid", verify=())
    trailing = queue_spec(ledger, second_project, "trailing")
    scope = ProjectScope.of([tmp_project, second_project])
    exclude = [excluded.task_id]
    ledger.pause_queue("maintenance")
    parse = Mock(wraps=admission.parse_task)
    monkeypatch.setattr(admission, "parse_task", parse)

    result = admission.decide(
        ledger, config, scope, survey=True, exclude=exclude, max_skips=max_skips
    )

    assert exclude == [excluded.task_id]
    assert result.paused == {"reason": "maintenance", "until": None}
    assert result.errors == []
    assert result.checked_projects == frozenset({str(tmp_project)})
    expected = [("invalid", invalid.task_id), ("project", project_held.task_id)]
    paths = [call.args[1] for call in parse.call_args_list]
    held_rows = _held_rows(ledger, scope, exclude, config=config)
    if max_skips is None:
        expected += [
            ("invalid", bad.task_id),
            ("dependency", dependency_held.task_id),
            ("invalid", later_invalid.task_id),
            ("project", trailing.task_id),
        ]
        assert result.next_task == ledger.get_task(selected.task_id)
        assert result.task.task_id == selected.task_id
        assert paths == [s.source_path for s in (invalid, selected, bad, later, later_invalid)]
        message = "task could not be loaded: env must be a mapping of KEY: VALUE"
        bad_skip = next(s for s in result.skips if s.task_id == bad.task_id)
        assert bad_skip.to_json() == {"skipped": bad.task_id, "errors": [message]}
        assert bad_skip.text == f"invalid: {message}"
    else:
        assert result.next_task is None and result.task is None
        assert paths == [invalid.source_path]
        held_rows = held_rows[:1]
    assert [(s.kind, s.task_id) for s in result.skips] == expected
    holds = [s for s in result.skips if s.is_hold]
    assert [s.to_json() for s in holds] == held_rows
    assert [s.text for s in holds] == [_held_text(row) for row in held_rows]


def test_decide_survey_calculates_ledger_holds_once(ledger, tmp_project, config, monkeypatch):
    held = queue_spec(ledger, tmp_project, "held", depends_on=("missing",), priority="high")
    ready = queue_spec(ledger, tmp_project, "ready")
    invalid = queue_spec(ledger, tmp_project, "invalid", verify=(), priority="low")
    holds = Mock(wraps=ledger.held_tasks)
    monkeypatch.setattr(ledger, "held_tasks", holds)

    result = admission.decide(ledger, config, ProjectScope(), survey=True, forks=False)

    assert result.next_task == ledger.get_task(ready.task_id)
    assert [(skip.kind, skip.task_id) for skip in result.skips] == [
        ("dependency", held.task_id),
        ("invalid", invalid.task_id),
    ]
    holds.assert_called_once()


@pytest.mark.parametrize("survey", [False, True])
def test_decide_does_not_evaluate_held_tasks(
    ledger, tmp_project, second_project, project_holder, config, monkeypatch, survey
):
    bad = {"extra": {"env": "not-a-mapping"}}
    project = queue_spec(ledger, second_project, "held", **bad)
    dependency = queue_spec(ledger, tmp_project, "dependency", depends_on=("missing",), **bad)
    ready = queue_spec(ledger, tmp_project, "ready")
    parse = Mock(wraps=admission.parse_task)
    monkeypatch.setattr(admission, "parse_task", parse)

    result = admission.decide(ledger, config, ProjectScope(), survey=survey)

    parse.assert_called_once_with(render_task(ready), ready.source_path, config)
    assert result.next_task == ledger.get_task(ready.task_id)
    assert result.errors == []
    assert [(s.kind, s.task_id) for s in result.skips] == (
        [("project", project.task_id), ("dependency", dependency.task_id)] if survey else []
    )


def test_batch_job_opt_in_and_exclusions(ledger, config, tmp_project):
    job = queue_batch(ledger)
    scope = ProjectScope()
    assert admission.decide(ledger, config, scope).next_batch is None
    selected = admission.decide(ledger, config, scope, batches=True)
    assert selected.next_batch == ledger.get_batch_job(job)
    assert selected.next_task is None and selected.batch_skips == []
    excluded = admission.decide(ledger, config, scope, batches=True, exclude={job})
    assert excluded.next_batch is None and excluded.batch_skips == []
    filtered = admission.decide(ledger, config, ProjectScope.of([tmp_project]), batches=True)
    assert filtered.next_batch is None and filtered.batch_skips == []


def test_batch_job_queue_pause(ledger, config, tmp_project):
    queue_batch(ledger, priority="critical")
    missing = queue_batch(ledger, 2, snapshot=False)
    task = queue_spec(ledger, tmp_project, "preview")
    ledger.pause_queue("maintenance")

    stopped = admission.decide(ledger, config, ProjectScope(), batches=True)
    assert stopped.paused == {"reason": "maintenance", "until": None}
    assert stopped.next_batch is None and stopped.next_task is None and stopped.batch_skips == []
    preview = admission.decide(ledger, config, ProjectScope(), batches=True, survey=True)
    assert preview.paused == stopped.paused
    assert preview.next_batch is None and preview.next_task == ledger.get_task(task.task_id)
    assert [skip.task_id for skip in preview.batch_skips] == [missing]


def test_batch_job_missing_snapshot(ledger, config):
    missing = queue_batch(ledger, snapshot=False)
    ready = queue_batch(ledger, 2)
    result = admission.decide(ledger, config, ProjectScope(), batches=True)
    assert result.next_batch == ledger.get_batch_job(ready)
    assert result.skips == []
    assert result.batch_skips == [
        admission.Skip(
            "invalid", missing, "invalid: items file missing", {"errors": ["items file missing"]}
        )
    ]


def test_batch_job_v12_ledger(tmp_path, config):
    path = tmp_path / "old.db"
    make_v12_ledger(path, run_status="running")
    with Ledger(path) as old:
        result = admission.decide(old, config, ProjectScope(), batches=True)
        assert result.next_batch is None and result.batch_skips == []
        assert not old.batches_available
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 12


@pytest.mark.parametrize(
    "priority,batch_age,batch_first",
    [
        ("high", 1, True),
        ("low", -1, False),
        ("normal", -1, True),
        ("normal", 1, False),
        ("normal", 0, False),
    ],
)
def test_batch_job_queue_order(
    ledger, config, tmp_project, monkeypatch, priority, batch_age, batch_first
):
    task = queue_spec(ledger, tmp_project, "ranked")
    with closing(sqlite3.connect(ledger.db_path)) as conn, conn:
        conn.execute("UPDATE tasks SET queued_at = ? WHERE task_id = ?", (NOW, task.task_id))
    job = queue_batch(ledger, priority=priority, queued_at=NOW + batch_age)
    records = [{"lever": "test"}]
    fork = Fork(1, {"A": RunArm("A"), "B": RunArm("B")}, paired=False)
    monkeypatch.setattr(
        admission, "_dispatch_task", lambda parsed, inputs, *, no_caps: (parsed, records)
    )
    monkeypatch.setattr(experiments, "fork_decision", lambda *args, readings: fork)

    result = admission.decide(ledger, config, ProjectScope(), batches=True)

    assert result.checked_projects == {str(tmp_project)}
    if batch_first:
        assert result.next_batch == ledger.get_batch_job(job)
        assert result.next_task is None and result.task is None
        assert result.routing == [] and result.fork is None
    else:
        assert result.next_batch is None
        assert result.next_task == ledger.get_task(task.task_id)
        assert result.task.task_id == task.task_id
        assert result.routing == records and result.fork is fork


@pytest.mark.parametrize("reset", [None, NOW + 3600])
def test_batch_job_checks_provider_and_caps(ledger, config, fake_lb, reset):
    until = NOW + 1800
    held = queue_batch(ledger, provider="held", snapshot=False)
    capped = queue_batch(ledger, 2, provider="capped", snapshot=False)
    ready = queue_batch(ledger, 3)
    later = queue_batch(ledger, 4, snapshot=False)
    ledger.hold_provider("held", until, "quota")
    config["subscriptions"]["capped"] = {"stop_at": 0.9}
    readings = {"capped": {"5h": {"fraction": 0.9, "resets_at": reset}}}
    fake_lb.write_script({"check": {"exit": 3, "stdout": json.dumps(HOLDS)}})
    opts = {"batches": True, "gate": HoldGate(pytest.fail), "now": NOW, "readings": readings}
    scope = ProjectScope()

    selected = admission.decide(ledger, config, scope, **opts)
    survey = admission.decide(ledger, config, scope, survey=True, **opts)

    cap_text = "usage:capped:5h"
    if reset is not None:
        cap_text += f" (90% used; fits again at {datetime.fromtimestamp(reset):%H:%M})"
    assert selected.batch_skips == [
        admission.Skip(
            "provider",
            held,
            f"held out of quota until {datetime.fromtimestamp(until):%H:%M}",
            {"reason": "quota:held", "until": until},
        ),
        admission.Skip(
            "caps", capped, cap_text, {"reason": "usage:capped:5h", "until": reset, "fraction": 0.9}
        ),
    ]
    assert survey.batch_skips[:2] == selected.batch_skips
    assert [(skip.kind, skip.task_id) for skip in survey.batch_skips[2:]] == [("invalid", later)]
    assert selected.next_batch == survey.next_batch == ledger.get_batch_job(ready)
    assert selected.skips == survey.skips == []
    assert fake_lb.calls() == []

    bypassed = admission.decide(ledger, config, scope, no_caps=True, **opts)
    assert [(skip.kind, skip.task_id) for skip in bypassed.batch_skips] == [
        ("provider", held),
        ("invalid", capped),
    ]


def test_batch_job_shares_task_admission_inputs(ledger, config, tmp_project, monkeypatch):
    task = queue_spec(ledger, tmp_project, "task", priority="critical")
    queue_batch(ledger)
    holds = Mock(wraps=ledger.provider_holds)
    live = Mock(return_value={})
    usage = Mock(return_value={})
    monkeypatch.setattr(ledger, "provider_holds", holds)
    monkeypatch.setattr(admission, "live_for", live)
    monkeypatch.setattr(admission, "usage", usage)

    result = admission.decide(ledger, config, ProjectScope(), batches=True, now=NOW, forks=False)

    assert result.next_task == ledger.get_task(task.task_id)
    assert result.next_batch is None and result.batch_skips == []
    holds.assert_called_once_with(NOW)
    live.assert_called_once_with(ledger, config, NOW)
    usage.assert_called_once_with(ledger, config, NOW, live=live.return_value)


def test_batch_job_invalid_cap_does_not_hide_task_or_later_batch(ledger, tmp_project, config):
    task = queue_spec(ledger, tmp_project, "ready", priority="high")
    broken = queue_batch(ledger, priority="critical", provider="broken")
    ready = queue_batch(ledger, 2)
    config["subscriptions"]["broken"] = {"stop_at": "bogus"}
    scope = ProjectScope()
    opts = {"batches": True, "readings": {}}

    task_first = admission.decide(ledger, config, scope, **opts)
    batch_next = admission.decide(ledger, config, scope, exclude={task.task_id}, **opts)

    assert task_first.next_task == ledger.get_task(task.task_id)
    assert task_first.next_batch is None
    assert batch_next.next_batch == ledger.get_batch_job(ready)
    assert task_first.errors == task_first.skips == batch_next.errors == batch_next.skips == []
    assert task_first.batch_skips == batch_next.batch_skips
    (skip,) = batch_next.batch_skips
    assert (skip.kind, skip.task_id) == ("batch_error", broken)
    assert "bogus" in skip.payload["error"]
    assert ledger.get_batch_job(broken)["status"] == "queued"


def test_batch_job_resumable_quota(ledger, config):
    job = queue_batch(ledger, provider="held", snapshot=False)
    until = NOW + 1800
    ledger.hold_provider("held", until, "quota")
    assert ledger.move_batch_job(job, "paused", pause_kind="quota")

    assert admission.resumable_batches(ledger, config, until - 1, no_caps=False) == []
    paused = ledger.get_batch_job(job)
    assert admission.resumable_batches(ledger, config, until, no_caps=False) == [paused]
    assert paused["status"] == "paused"
    assert ledger.get_batch_job(job) == paused


@pytest.mark.parametrize(
    "fraction,caps_off,no_caps,eligible",
    [
        (0.89, False, False, True),
        (0.9, False, False, False),
        (0.91, False, False, False),
        (0.91, True, False, True),
        (0.91, False, True, True),
    ],
)
def test_batch_job_resumable_usage(
    ledger, config, monkeypatch, fraction, caps_off, no_caps, eligible
):
    config["subscriptions"]["a"] = {"stop_at": 0.9}
    usage = Mock(return_value={"a": {"5h": {"fraction": fraction}}})
    live = Mock(return_value={})
    monkeypatch.setattr(admission, "live_for", live)
    monkeypatch.setattr(admission, "usage", usage)
    for index, kind in enumerate(("usage", "usage", "owner", "limit", "system"), start=1):
        assert ledger.move_batch_job(queue_batch(ledger, index), "paused", pause_kind=kind)
    if caps_off:
        ledger.set_caps_switch("off")
    paused = ledger.list_batch_jobs("paused")

    result = admission.resumable_batches(ledger, config, NOW, no_caps=no_caps)

    assert result == (paused[:2] if eligible else [])
    assert ledger.list_batch_jobs("paused") == paused
    if caps_off or no_caps:
        live.assert_not_called()
        usage.assert_not_called()
    else:
        live.assert_called_once_with(ledger, config, NOW)
        usage.assert_called_once_with(ledger, config, NOW, live=live.return_value)
