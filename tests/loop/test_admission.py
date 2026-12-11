"""Queued-task admission against a real queue and controlled external inputs."""

from datetime import datetime
from unittest.mock import Mock

import pytest

from helmraiser.config import models_not_configured_message
from helmraiser.ledger.db import ProjectScope
from helmraiser.loop import admission
from helmraiser.task.loader import TaskLoadError, render_task
from helmraiser.task.model import ModelSpec
from tests.ledger.test_db import make_spec


def queue_spec(ledger, project, name, **overrides):
    task = make_spec(project, name, **overrides)
    ledger.upsert_task(task, render_task(task))
    return task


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
