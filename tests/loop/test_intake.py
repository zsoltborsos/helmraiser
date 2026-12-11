"""Intake preparation and queueing without a command or a real model."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from helmraiser.loop import intake
from helmraiser.loop.preflight import PreflightError
from helmraiser.task.loader import load_task
from helmraiser.task.model import TaskSpec
from tests.mocks.scripted_pi_adapter import PiScript, ScriptedPiAdapter

TEST_PATH = "tests/test_widget.py"
ACCEPTANCE = "policy: review\nverify:\n- name: widget\n  run: pytest tests/test_widget.py\n"
VERIFY_NOTE = (
    f"verify runs {TEST_PATH}, which is outside paths: add it if the change needs to edit it"
)
BODY_NOTE = (
    f"body mentions files outside paths: {TEST_PATH} — add them to paths if the task edits them"
)
BUDGET_NOTE = (
    "budget.max_cost_usd is $20; tasks budgeted at $20 or more often fail: "
    "consider splitting this task into smaller tasks linked with depends_on"
)
RELATED_NOTE = (
    f"tests outside paths exercise in-scope files: {TEST_PATH}"
    " — add them to paths if the change may need to update them"
)


def _task(
    project: Path,
    config: dict[str, Any],
    *,
    status: str = "draft",
    acceptance: str = "",
    body: str = "Improve the widget.",
) -> TaskSpec:
    path = project / ".helmraiser" / "tasks" / "widget.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nid: widget\ntitle: Improve the widget\nproject: {project}\n"
        f"status: {status}\npaths: [src/widget.py]\n{acceptance}---\n\n{body}\n",
        encoding="utf-8",
    )
    return load_task(path, config)


def _adapter(proposal: str = ACCEPTANCE) -> ScriptedPiAdapter:
    return ScriptedPiAdapter({"intake": PiScript(final_text=f"```yaml\n{proposal}```")})


@pytest.fixture
def widget_project(tmp_project):
    (tmp_project / "src").mkdir()
    (tmp_project / "tests").mkdir()
    (tmp_project / "src/widget.py").write_text("def widget():\n    return 1\n", encoding="utf-8")
    (tmp_project / TEST_PATH).write_text(
        "from src.widget import widget\n\ndef test_widget():\n    assert widget() == 1\n",
        encoding="utf-8",
    )
    for args in (["add", "src", "tests"], ["commit", "-m", "Add widget and its test"]):
        subprocess.run(["git", *args], cwd=tmp_project, check=True, capture_output=True)
    return tmp_project


def test_prepare_merges_proposal_and_reports_scope_notes_once(
    widget_project, configured_config, tmp_path
):
    spec = _task(widget_project, configured_config, body=f"Update `{TEST_PATH}` too.")
    source = spec.source_path.read_bytes()
    adapter = _adapter(ACCEPTANCE + "budget: {max_cost_usd: 20}\n")

    result = intake.prepare(
        spec,
        adapter=adapter,
        model=spec.models["intake"],
        config=configured_config,
        data_dir=tmp_path / "data",
        approve=False,
    )

    assert isinstance(result, intake.Prepared)
    assert len(adapter.calls_for("intake")) == 1
    assert result.proposal is not None
    assert result.proposal["verify"] == [{"name": "widget", "run": f"pytest {TEST_PATH}"}]
    assert result.spec.verify[0].run == f"pytest {TEST_PATH}"
    assert result.spec.status == "draft"
    assert result.spec.paths == ("src/widget.py",)
    assert result.check is None and result.passed
    assert result.notes + result.scope_notes == [VERIFY_NOTE, BODY_NOTE, BUDGET_NOTE, RELATED_NOTE]
    assert result.source_text.encode("utf-8") == spec.source_path.read_bytes() == source


def test_prepare_keeps_valid_acceptance_without_calling_adapter(
    tmp_project, configured_config, tmp_path
):
    spec = _task(tmp_project, configured_config, acceptance=ACCEPTANCE)
    adapter = _adapter()

    result = intake.prepare(
        spec,
        adapter=adapter,
        model=spec.models["intake"],
        config=configured_config,
        data_dir=tmp_path / "data",
        approve=True,
    )

    assert isinstance(result, intake.Prepared)
    assert result.proposal is None
    assert result.spec.verify == spec.verify
    assert result.spec.status == "queued"
    assert result.notes == ["task already carries a valid acceptance block; intake model not asked"]
    assert adapter.calls == []


def test_prepare_refuses_invalid_acceptance_before_check(
    tmp_project, configured_config, tmp_path, monkeypatch
):
    spec = _task(tmp_project, configured_config)
    monkeypatch.setattr(
        intake, "run_preflight_steps", lambda *a, **kw: pytest.fail("checked an invalid block")
    )

    result = intake.prepare(
        spec,
        adapter=_adapter("policy: review\n"),
        model=spec.models["intake"],
        config=configured_config,
        data_dir=tmp_path / "data",
        approve=True,
        check=True,
    )

    assert result == intake.Refused(
        "acceptance block is not valid for queueing",
        ["at least one verify step is required for a queued task"],
    )


def test_prepare_ignores_allow_auto_when_project_requires_approval(
    widget_project, configured_config, tmp_path
):
    spec = _task(widget_project, configured_config)
    (widget_project / ".helmraiser/project.toml").write_text(
        "[defaults]\nrequire_approval = true\n", encoding="utf-8"
    )
    adapter = _adapter(ACCEPTANCE.replace("policy: review", "policy: auto"))

    result = intake.prepare(
        spec,
        adapter=adapter,
        model=spec.models["intake"],
        config=configured_config,
        data_dir=tmp_path / "data",
        approve=False,
        allow_auto=True,
    )

    assert isinstance(result, intake.Prepared)
    assert result.spec.policy == "review"
    assert result.notes + result.scope_notes == [
        "proposal asked for policy auto; set to review (pass --allow-auto)",
        "project requires approval; --allow-auto ignored",
        VERIFY_NOTE,
        RELATED_NOTE,
    ]


@pytest.mark.parametrize(
    ("classification", "exit_code", "passed"),
    [("green", 0, True), ("expected red", 1, True), ("fail", 1, False), (None, None, False)],
)
def test_prepare_passed(
    tmp_project, configured_config, tmp_path, monkeypatch, classification, exit_code, passed
):
    acceptance = ACCEPTANCE
    if classification == "expected red":
        acceptance += "  red_on_base: true\n  red_output: widget not ready\n"
    spec = _task(tmp_project, configured_config, acceptance=acceptance)

    def run_preflight_steps(repo, steps, **kwargs):
        if exit_code is None:
            raise PreflightError("preflight unavailable")
        (step,) = steps
        return {
            "commands": [
                {
                    "name": step.name,
                    "exit_code": exit_code,
                    "output": "widget not ready" if step.red_on_base else "unrelated diagnostic",
                    "red_on_base": step.red_on_base,
                    "red_output": step.red_output,
                }
            ]
        }

    monkeypatch.setattr(intake, "run_preflight_steps", run_preflight_steps)
    result = intake.prepare(
        spec,
        adapter=_adapter(),
        model=spec.models["intake"],
        config=configured_config,
        data_dir=tmp_path / "data",
        approve=True,
        check=True,
    )

    assert isinstance(result, intake.Prepared)
    assert result.passed is passed
    assert result.check is not None
    if classification is None:
        assert result.check["error"] == "preflight unavailable"
        assert result.check["steps"] == []
    else:
        assert result.check["error"] is None
        assert [step["class"] for step in result.check["steps"]] == [classification]


@pytest.mark.parametrize("status", ["draft", "queued"])
def test_prepare_preview(widget_project, configured_config, tmp_path, status):
    spec = _task(widget_project, configured_config, status=status, acceptance=ACCEPTANCE)
    source = spec.source_path.read_bytes()
    data_dir = tmp_path / "data"
    result = intake.prepare(
        spec,
        adapter=_adapter(),
        model=spec.models["intake"],
        config=configured_config,
        data_dir=data_dir,
        approve=False,
    )

    assert isinstance(result, intake.Prepared)
    assert result.was_queued is (status == "queued")
    assert result.spec.status == "draft"
    assert result.scope_notes == [VERIFY_NOTE, RELATED_NOTE]
    preview = result.preview
    assert preview.count == 1
    if status == "queued":
        assert preview.would_add == []
        assert preview.notes == [VERIFY_NOTE, RELATED_NOTE]
    else:
        assert preview.would_add == [TEST_PATH]
        assert preview.notes == [
            VERIFY_NOTE,
            f"Would add related tests to paths: {TEST_PATH}",
            "Preview only: additions require a task that is neither queued nor active "
            "in the ledger; check-only does not inspect ledger state.",
        ]
    assert spec.source_path.read_bytes() == source
    assert not data_dir.exists()
