"""Intake preparation, queueing and shared file-write guarantees."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from helmraiser.cli import app, commands
from helmraiser.ledger.db import Ledger, TaskActive, default_data_dir
from helmraiser.loop import intake, preflight
from helmraiser.loop.preflight import PreflightError
from helmraiser.loop.scout import report_draft
from helmraiser.task.loader import TaskLoadError, load_task, render_task
from helmraiser.task.model import TaskSpec
from tests.mocks.scripted_pi_adapter import PiScript, ScriptedPiAdapter

TEST_PATH = "tests/test_widget.py"
WORKFLOW_PATH = "workflows/ci.yaml"
PIN_PATH = "tests/test_workflow_pins.py"
CO_CHANGE_RULE = f'[[co_change]]\nwhen = "workflows/*.yaml"\nadd = ["{PIN_PATH}"]\n'
CO_CHANGE_NOTE = (
    f"co-change rule for workflows/*.yaml: also changes {PIN_PATH}"
    " — add them to paths if the change may need to update them"
)
ACCEPTANCE = "policy: review\nverify:\n- name: widget\n  run: pytest tests/test_widget.py\n"
VERIFY_NOTE = (
    f"verify runs {TEST_PATH}, which is outside paths: add it if the change needs to edit it"
)
BODY_NOTE = (
    f"body mentions files outside paths: {TEST_PATH} — add them to paths if the task edits them"
)
BUDGET_NOTE = (
    "budget.max_cost_usd is $20; tasks estimated at $20 or more often fail: "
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
    paths: tuple[str, ...] | None = ("src/widget.py",),
) -> TaskSpec:
    path = project / ".helmraiser" / "tasks" / "widget.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    declaration = f"paths: {json.dumps(paths)}\n" if paths is not None else ""
    path.write_text(
        f"---\nid: widget\ntitle: Improve the widget\nproject: {project}\n"
        f"status: {status}\n{declaration}{acceptance}---\n\n{body}\n",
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


@pytest.fixture
def co_change_project(widget_project):
    (widget_project / "workflows").mkdir()
    (widget_project / WORKFLOW_PATH).write_text("name: CI\n", encoding="utf-8")
    (widget_project / PIN_PATH).write_text(
        "def test_workflow_pin():\n    assert True\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", WORKFLOW_PATH, PIN_PATH], cwd=widget_project, check=True)
    project_toml = widget_project / ".helmraiser/project.toml"
    project_toml.parent.mkdir(exist_ok=True)
    project_toml.write_text(CO_CHANGE_RULE, encoding="utf-8")
    return widget_project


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
    assert result.notes + result.scope_notes == [
        "risk: not assessed",
        VERIFY_NOTE,
        BODY_NOTE,
        BUDGET_NOTE,
        RELATED_NOTE,
    ]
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
    assert result.notes == [
        "task already carries a valid acceptance block; intake model not asked",
        "risk: not assessed",
    ]
    assert adapter.calls == []


def test_prepare_refuses_reported_task_before_reading_or_checking(
    tmp_project, configured_config, tmp_path, monkeypatch
):
    spec = _task(tmp_project, configured_config, status="reported")
    spec.source_path.unlink()
    adapter = _adapter()
    monkeypatch.setattr(intake, "check_acceptance", lambda *a, **kw: pytest.fail("ran preflight"))
    result = intake.prepare(
        spec,
        adapter=adapter,
        model=spec.models["intake"],
        config=configured_config,
        data_dir=tmp_path / "data",
        approve=True,
        check=True,
    )
    assert isinstance(result, intake.Refused)
    assert "helmraiser drafts promote" in result.message
    assert adapter.calls == []
    assert not spec.source_path.exists()


def test_risk_flag_merges_proposal(tmp_project, configured_config, tmp_path):
    spec = _task(tmp_project, configured_config)
    adapter = _adapter(ACCEPTANCE + "risk: normal\nrisk_reason: Ordinary widget change.\n")
    result = intake.run_intake(
        spec,
        config=configured_config,
        adapter=adapter,
        model=spec.models["intake"],
        data_dir=tmp_path / "data",
        allow_auto=False,
    )

    assert result.errors == []
    assert len(adapter.calls_for("intake")) == 1
    assert (result.spec.risk, result.spec.risk_reason) == ("normal", "Ordinary widget change.")
    assert result.notes[-1] == "risk: normal (Ordinary widget change.)"


@pytest.mark.parametrize("reason", ["Changes locking.", None])
def test_risk_flag_preserves_owner(tmp_project, configured_config, tmp_path, reason):
    owner_reason = f"risk_reason: {reason}\n" if reason else ""
    spec = _task(tmp_project, configured_config, acceptance=f"risk: high\n{owner_reason}")
    result = intake.run_intake(
        spec,
        config=configured_config,
        adapter=_adapter(ACCEPTANCE + "risk: normal\nrisk_reason: Ordinary widget change.\n"),
        model=spec.models["intake"],
        data_dir=tmp_path / "data",
        allow_auto=False,
    )

    assert result.errors == []
    assert (result.spec.risk, result.spec.risk_reason) == ("high", reason)
    assert result.proposal is not None
    assert "risk" not in result.proposal and "risk_reason" not in result.proposal
    assert result.notes[-1] == (f"risk: high ({reason})" if reason else "risk: high")


@pytest.mark.parametrize("risk_line", ["risk: low\n", "risk: 1\n", "risk:\n", ""])
def test_risk_flag_invalid_proposal(tmp_project, configured_config, tmp_path, risk_line):
    spec = _task(tmp_project, configured_config)
    result = intake.run_intake(
        spec,
        config=configured_config,
        adapter=_adapter(ACCEPTANCE + risk_line + "risk_reason: Ordinary widget change.\n"),
        model=spec.models["intake"],
        data_dir=tmp_path / "data",
        allow_auto=False,
    )

    assert result.errors == []
    assert (result.spec.risk, result.spec.risk_reason) == (None, None)
    assert result.proposal is not None
    assert "risk" not in result.proposal and "risk_reason" not in result.proposal
    assert "proposal's risk was invalid; task stays not assessed" in result.notes
    assert result.notes[-1] == "risk: not assessed"


@pytest.mark.parametrize("reason", ["1", "null", '"  "'])
def test_risk_flag_invalid_proposed_reason(tmp_project, configured_config, tmp_path, reason):
    spec = _task(tmp_project, configured_config)
    result = intake.run_intake(
        spec,
        config=configured_config,
        adapter=_adapter(ACCEPTANCE + f"risk: normal\nrisk_reason: {reason}\n"),
        model=spec.models["intake"],
        data_dir=tmp_path / "data",
        allow_auto=False,
    )

    assert result.errors == []
    assert (result.spec.risk, result.spec.risk_reason) == ("normal", None)
    assert result.proposal is not None and "risk_reason" not in result.proposal
    assert "proposal's risk_reason was invalid; omitted" in result.notes
    assert result.notes[-1] == "risk: normal"


@pytest.mark.parametrize("with_adapter", [True, False])
@pytest.mark.parametrize(
    ("fields", "summary"),
    [
        ("", "risk: not assessed"),
        ("risk: high\nrisk_reason: Changes locking.\n", "risk: high (Changes locking.)"),
    ],
)
def test_risk_flag_skips_model_for_valid_acceptance(
    tmp_project, configured_config, tmp_path, with_adapter, fields, summary
):
    spec = _task(tmp_project, configured_config, acceptance=ACCEPTANCE + fields)
    adapter = _adapter() if with_adapter else None
    result = intake.run_intake(
        spec,
        config=configured_config,
        adapter=adapter,
        model=spec.models["intake"] if with_adapter else None,
        data_dir=tmp_path / "data",
        allow_auto=False,
    )

    assert result.errors == []
    assert result.proposal is None
    assert adapter is None or adapter.calls == []
    assert (result.spec.risk, result.spec.risk_reason) == (spec.risk, spec.risk_reason)
    assert result.notes[-1] == summary


def test_risk_flag_parse_refusal_keeps_original_summary(tmp_project, configured_config, tmp_path):
    spec = _task(tmp_project, configured_config)
    result = intake.run_intake(
        spec,
        config=configured_config,
        adapter=_adapter("policy: review\nverify: [1]\nrisk: normal\n"),
        model=spec.models["intake"],
        data_dir=tmp_path / "data",
        allow_auto=False,
    )

    assert result.errors == ["verify[1] must be a mapping"]
    assert result.spec is spec
    assert result.proposal is not None and result.proposal["risk"] == "normal"
    assert result.notes[-1] == "risk: not assessed"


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
        "risk: not assessed",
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
    data_dir = tmp_path / "selected-data"
    default_dir = tmp_path / "default-data"
    monkeypatch.setenv("HELMRAISER_DATA_DIR", str(default_dir))

    def run_preflight_steps(repo, steps, **kwargs):
        assert kwargs["data_dir"] == data_dir
        assert default_data_dir() == default_dir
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
        data_dir=data_dir,
        approve=False,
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
            "in the ledger; check-only does not check queue eligibility.",
        ]
    assert spec.source_path.read_bytes() == source
    assert not data_dir.exists()


@pytest.mark.parametrize("case", ["mixed", "queued", "edited", "co-change-only"])
def test_prepare_co_change_preview(co_change_project, configured_config, tmp_path, case):
    workflow_only = case == "co-change-only"
    add_rule = CO_CHANGE_RULE
    if not workflow_only:
        add_rule = add_rule.replace(f'"{PIN_PATH}"', f'"{PIN_PATH}", "{TEST_PATH}"')
    (co_change_project / ".helmraiser/project.toml").write_text(
        add_rule
        + '[[co_change]]\nwhen = "workflows/**"\nadd = ["docs/citations.md"]\nmode = "warn"\n',
        encoding="utf-8",
    )
    spec = _task(
        co_change_project,
        configured_config,
        status="queued" if case == "queued" else "draft",
        paths=(WORKFLOW_PATH,) if workflow_only else ("src/widget.py", WORKFLOW_PATH),
        acceptance=ACCEPTANCE.replace(f"pytest {TEST_PATH}", "pytest -q"),
    )
    source = spec.source_path.read_bytes()
    prepared = replace(
        _prepare_for_queue(spec, configured_config, tmp_path, approve=False),
        edited=case == "edited",
    )
    warn_note = (
        "co-change rule for workflows/**: also changes docs/citations.md"
        " — add them to paths if the change may need to update them"
    )
    companions = PIN_PATH if workflow_only else f"{PIN_PATH}, {TEST_PATH}"
    add_advisory = CO_CHANGE_NOTE.replace(PIN_PATH, companions)
    related_notes = [] if workflow_only else [RELATED_NOTE]
    assert prepared.scope_notes == [*related_notes, add_advisory, warn_note]

    preview = prepared.preview
    assert preview.count == (0 if workflow_only else 1)
    if case in ("queued", "edited"):
        assert preview.would_add == preview.co_change_would_add == []
        assert preview.notes == [*related_notes, add_advisory, warn_note]
    else:
        related_add = [] if workflow_only else [f"Would add related tests to paths: {TEST_PATH}"]
        assert preview.would_add == ([] if workflow_only else [TEST_PATH])
        assert preview.co_change_would_add == [PIN_PATH]
        assert preview.notes == [
            *related_add,
            f"Would add co-change paths to paths: {PIN_PATH}",
            "Preview only: additions require a task that is neither queued nor active "
            "in the ledger; check-only does not check queue eligibility.",
            warn_note,
        ]
    assert prepared.spec.paths == spec.paths
    assert spec.source_path.read_bytes() == source
    assert not (tmp_path / "data").exists()


def _prepare_for_queue(spec, config, tmp_path, *, approve=True, check=False) -> intake.Prepared:
    prepared = intake.prepare(
        spec,
        adapter=_adapter(),
        model=spec.models["intake"],
        config=config,
        data_dir=tmp_path / "data",
        approve=approve,
        check=check,
    )
    assert isinstance(prepared, intake.Prepared), prepared
    return prepared


@pytest.fixture
def green_check(monkeypatch):
    monkeypatch.setattr(
        intake,
        "run_preflight_steps",
        lambda repo, steps, **kw: {
            "commands": [{"name": step.name, "exit_code": 0} for step in steps]
        },
    )


@pytest.mark.parametrize("mode", ["checked", "unchecked", "draft"])
@pytest.mark.parametrize("change", ["edit", "delete"])
def test_queue_refuses_task_file_changed_during_prepare(
    co_change_project, configured_config, tmp_path, monkeypatch, mode, change
):
    spec = _task(co_change_project, configured_config, paths=("src/widget.py", WORKFLOW_PATH))
    path = spec.source_path
    source = path.read_bytes()
    edited = source.replace(b"\n", b"\r\n")
    ledger = Ledger(tmp_path / "ledger.db")
    before = None
    if mode != "unchecked":
        ledger.upsert_task(spec, source.decode("utf-8"))
        before = ledger.get_task(spec.task_id)
        assert before is not None and before["status"] == "draft"

    def change_file(_cwd):
        if change == "edit":
            path.write_bytes(edited)
        else:
            path.unlink()

    def run_preflight(repo, steps, **kwargs):
        assert mode == "checked", "unchecked intake ran preflight"
        change_file(repo)
        return {"commands": [{"name": step.name, "exit_code": 0} for step in steps]}

    monkeypatch.setattr(intake, "run_preflight_steps", run_preflight)
    adapter = ScriptedPiAdapter(
        {
            "intake": PiScript(
                final_text=f"```yaml\n{ACCEPTANCE}```",
                action=None if mode == "checked" else change_file,
            )
        }
    )
    prepared = intake.prepare(
        spec,
        adapter=adapter,
        model=spec.models["intake"],
        config=configured_config,
        data_dir=tmp_path / "data",
        approve=mode != "draft",
        check=mode == "checked",
    )
    assert isinstance(prepared, intake.Prepared), prepared
    assert len(adapter.calls_for("intake")) == 1
    if mode == "checked":
        assert prepared.check is not None and prepared.check["summary"] == "green"
    else:
        assert prepared.check is None

    result = intake.queue(prepared, ledger, config=configured_config)

    if change == "edit":
        assert path.read_bytes() == edited
    else:
        assert not path.exists()
    assert isinstance(result, intake.Refused), result
    assert "rerun intake" in result.message
    assert result.check == prepared.check
    assert result.notes == [CO_CHANGE_NOTE]
    assert ledger.get_task(spec.task_id) == before


@pytest.mark.parametrize("command", ["add", "intake"])
def test_cli_renders_shared_task_loader_refusals(
    tmp_project, configured_config, tmp_path, monkeypatch, command
):
    spec = _task(tmp_project, configured_config, acceptance=ACCEPTANCE)

    def refuse_load(path, config):
        assert path == spec.source_path
        raise TaskLoadError("refused by task loader")

    monkeypatch.setattr(commands, "load_task", refuse_load, raising=False)
    monkeypatch.setattr(commands, "load_config", lambda: configured_config)
    monkeypatch.setattr(commands, "get_intake_adapter", lambda _config: _adapter())
    result = CliRunner().invoke(
        app, [command, str(spec.source_path), "--data-dir", str(tmp_path / "data"), "--json"]
    )

    assert result.exit_code == 2, result.output
    assert json.loads(result.output) == {"error": "refused by task loader"}


@pytest.mark.parametrize("args", [[], ["--yes"], ["--check"], ["--propose"]])
@pytest.mark.parametrize("edit_to_draft", [False, True])
def test_cli_refuses_reported_task_before_model_setup(
    tmp_project, configured_config, tmp_path, monkeypatch, args, edit_to_draft
):
    spec = _task(tmp_project, configured_config, status="reported")
    path = spec.source_path
    data_dir = tmp_path / "data"
    ledger = Ledger(data_dir / "helmraiser.db")
    ledger.upsert_task(spec, path.read_text())
    row = ledger.get_task(spec.task_id)
    if edit_to_draft:
        path.write_text(path.read_text().replace("status: reported", "status: draft"))
    before = path.read_bytes()
    monkeypatch.setattr(commands, "load_config", lambda: configured_config)
    monkeypatch.setattr(commands, "require_models", lambda *a, **kw: pytest.fail("required models"))
    monkeypatch.setattr(commands, "get_intake_adapter", lambda *a: pytest.fail("created adapter"))
    result = CliRunner().invoke(
        app, ["intake", str(path), *args, "--data-dir", str(data_dir), "--json"]
    )
    assert result.exit_code == 2, (result.output, result.exception)
    assert "helmraiser drafts promote" in json.loads(result.output)["error"]
    assert path.read_bytes() == before
    assert ledger.get_task(spec.task_id) == row
    assert not (data_dir / "status.json").exists()


def test_cli_refuses_reported_file_without_creating_a_ledger(
    tmp_project, configured_config, tmp_path, monkeypatch
):
    spec = _task(tmp_project, configured_config, status="reported")
    data_dir = tmp_path / "no-ledger"
    monkeypatch.setattr(commands, "load_config", lambda: configured_config)
    result = CliRunner().invoke(app, ["intake", str(spec.source_path), "--data-dir", str(data_dir)])
    assert result.exit_code == 2 and "helmraiser drafts promote" in result.output
    assert not data_dir.exists()


def test_cli_queues_promoted_draft_without_a_model_call(
    tmp_project, configured_config, tmp_path, monkeypatch
):
    spec = _task(tmp_project, configured_config, acceptance=ACCEPTANCE)
    data_dir = tmp_path / "data"
    ledger = Ledger(data_dir / "helmraiser.db")
    ledger.upsert_task(spec, spec.source_path.read_text())
    adapter = _adapter()
    monkeypatch.setattr(commands, "load_config", lambda: configured_config)
    monkeypatch.setattr(commands, "get_intake_adapter", lambda _config: adapter)

    for args in (
        ["drafts", "report", spec.task_id, "--reason", "Wait for a decision"],
        ["drafts", "promote", spec.task_id],
        ["intake", str(spec.source_path), "--yes"],
    ):
        result = CliRunner().invoke(app, [*args, "--data-dir", str(data_dir), "--json"])
        assert result.exit_code == 0, (result.output, result.exception)
    assert json.loads(result.output)["status"] == "queued"
    row = ledger.get_task(spec.task_id)
    assert row["status"] == "queued" and row["snapshot"] == spec.source_path.read_text()
    assert load_task(spec.source_path, configured_config).verify == spec.verify
    assert adapter.calls == []


@pytest.mark.parametrize("no_wait", [False, True], ids=["wait", "no-wait"])
def test_queue_cannot_be_overwritten_by_a_checked_proposal(
    tmp_project, configured_config, tmp_path, monkeypatch, no_wait
):
    spec = _task(tmp_project, configured_config)
    path = spec.source_path
    ledger = Ledger(tmp_path / "ledger.db")
    approved = _prepare_for_queue(spec, configured_config, tmp_path)

    def run_in_slot(repo, steps, **kwargs):
        saved = load_task(path, configured_config)
        assert saved.status == "draft" and saved.verify == approved.spec.verify
        fresh = _prepare_for_queue(saved, configured_config, tmp_path)
        assert isinstance(intake.queue(fresh, ledger, config=configured_config), intake.Queued)
        return {"commands": [{"name": step.name, "exit_code": 0} for step in steps]}

    monkeypatch.setattr(preflight.ProcessIsolation, "check_available", lambda _isolation: None)
    monkeypatch.setattr(preflight, "_run_preflight_in_slot", run_in_slot)
    monkeypatch.setattr(commands, "load_config", lambda: configured_config)
    monkeypatch.setattr(commands, "get_intake_adapter", lambda _config: _adapter())
    monkeypatch.setattr(commands, "_ledger", lambda *a: pytest.fail("check opened ledger"))
    result = CliRunner().invoke(
        app,
        [
            "intake",
            str(path),
            "--check",
            *(["--no-wait"] if no_wait else []),
            "--data-dir",
            str(tmp_path / "data"),
            "--json",
        ],
    )
    assert result.exit_code == 0, (result.output, result.exception)
    assert json.loads(result.output)["check"]["summary"] == "green"
    row = ledger.get_task(spec.task_id)
    assert row["status"] == "queued"
    assert path.read_bytes() == row["snapshot"].encode("utf-8")


@pytest.mark.parametrize("no_wait", [False, True], ids=["wait", "no-wait"])
def test_report_cannot_be_overwritten_by_a_check_only_proposal(
    tmp_project, configured_config, tmp_path, monkeypatch, no_wait
):
    spec = _task(tmp_project, configured_config)
    path = spec.source_path
    data_dir = tmp_path / "data"
    ledger = Ledger(data_dir / "helmraiser.db")
    ledger.upsert_task(spec, path.read_text())

    def report(_cwd):
        report_draft(ledger, spec.task_id, "Keep for later")

    adapter = ScriptedPiAdapter(
        {"intake": PiScript(final_text=f"```yaml\n{ACCEPTANCE}```", action=report)}
    )
    monkeypatch.setattr(commands, "load_config", lambda: configured_config)
    monkeypatch.setattr(commands, "get_intake_adapter", lambda _config: adapter)
    monkeypatch.setattr(preflight.ProcessIsolation, "check_available", lambda _isolation: None)
    monkeypatch.setattr(
        preflight,
        "_run_preflight_in_slot",
        lambda repo, steps, **kwargs: {
            "commands": [{"name": step.name, "exit_code": 0} for step in steps]
        },
    )

    result = CliRunner().invoke(
        app,
        [
            "intake",
            str(path),
            "--check",
            *(["--no-wait"] if no_wait else []),
            "--data-dir",
            str(data_dir),
            "--json",
        ],
    )
    assert result.exit_code == 0, (result.output, result.exception)
    assert json.loads(result.output)["check"]["summary"] == "green"
    assert len(adapter.calls_for("intake")) == 1
    row = ledger.get_task(spec.task_id)
    assert row["status"] == "reported"
    assert path.read_text() == row["snapshot"]
    saved = load_task(path, configured_config)
    assert saved.status == "reported" and saved.extra["report_reason"] == "Keep for later"
    assert not saved.verify


def test_queue_writes_matching_file_and_row_and_adds_related_tests_once(
    widget_project, configured_config, tmp_path
):
    spec = _task(widget_project, configured_config, body=f"Update `{TEST_PATH}` too.")
    prepared = _prepare_for_queue(spec, configured_config, tmp_path)
    ledger = Ledger(tmp_path / "ledger.db")
    merged = render_task(prepared.spec)
    prepared_notes = list(prepared.notes)

    result = intake.queue(prepared, ledger, config=configured_config)

    assert isinstance(result, intake.Queued)
    assert result.task_id == spec.task_id
    assert result.spec.paths == ("src/widget.py", TEST_PATH)
    assert result.related_tests_count == 1
    assert result.related_tests_added == [TEST_PATH]
    assert result.notes == [f"Added related tests to paths: {TEST_PATH}"]
    row = ledger.get_task(result.task_id)
    assert row is not None and row["status"] == "queued"
    assert row["snapshot"].encode("utf-8") == spec.source_path.read_bytes()
    saved = load_task(spec.source_path, configured_config)
    assert saved.paths == result.spec.paths
    stamp = saved.extra["intake"]
    assert stamp["approved_at"] == prepared.spec.extra["intake"]["approved_at"]
    assert stamp["model"] == spec.models["intake"].render()
    assert stamp["related_tests_added"] == [TEST_PATH]
    assert render_task(prepared.spec) == merged
    assert prepared.notes == prepared_notes

    prepared_again = _prepare_for_queue(saved, configured_config, tmp_path)
    again = intake.queue(prepared_again, ledger, config=configured_config)
    assert isinstance(again, intake.Queued)
    assert again.related_tests_count == 0
    assert again.related_tests_added == []
    assert again.spec.paths == saved.paths
    assert again.spec.extra["intake"]["related_tests_added"] == [TEST_PATH]


def test_queue_co_change_adds_after_related_tests_and_keeps_stamp(
    co_change_project, configured_config, tmp_path
):
    (co_change_project / ".helmraiser/project.toml").write_text(
        CO_CHANGE_RULE.replace(f'"{PIN_PATH}"', f'"{PIN_PATH}", "{TEST_PATH}"')
        + CO_CHANGE_RULE
        + f'[[co_change]]\nwhen = "{TEST_PATH}"\nadd = ["no-chain-related.md"]\n'
        + f'[[co_change]]\nwhen = "{PIN_PATH}"\nadd = ["no-chain-pin.md"]\n',
        encoding="utf-8",
    )
    spec = _task(
        co_change_project,
        configured_config,
        paths=("src/widget.py", WORKFLOW_PATH),
        acceptance=(
            ACCEPTANCE + "intake: {related_tests_added: [tests/prior.py], "
            f'co_change_added: [docs/prior.md, 7, "{PIN_PATH}"]}}\n'
        ),
    )
    ledger = Ledger(tmp_path / "ledger.db")
    prepared = _prepare_for_queue(spec, configured_config, tmp_path)
    result = intake.queue(prepared, ledger, config=configured_config)

    assert isinstance(result, intake.Queued)
    assert result.spec.paths == ("src/widget.py", WORKFLOW_PATH, TEST_PATH, PIN_PATH)
    assert result.related_tests_count == 1
    assert result.related_tests_added == [TEST_PATH]
    assert result.co_change_added == [PIN_PATH]
    assert result.notes == [
        f"Added related tests to paths: {TEST_PATH}",
        f"Added co-change paths to paths: {PIN_PATH}",
    ]
    assert prepared.spec.paths == spec.paths
    saved = load_task(spec.source_path, configured_config)
    assert saved.paths == result.spec.paths
    stamp = saved.extra["intake"]
    assert stamp["related_tests_added"] == ["tests/prior.py", TEST_PATH]
    assert stamp["co_change_added"] == ["docs/prior.md", PIN_PATH]
    row = ledger.get_task(spec.task_id)
    assert row["snapshot"].encode("utf-8") == spec.source_path.read_bytes()

    expected_notes = [CO_CHANGE_NOTE.replace(PIN_PATH, f"{PIN_PATH}, {TEST_PATH}"), CO_CHANGE_NOTE]
    checked = _prepare_for_queue(saved, configured_config, tmp_path, approve=False)
    assert "intake" not in checked.spec.extra
    assert checked.preview.co_change_would_add == []
    assert checked.preview.notes == expected_notes
    assert spec.source_path.read_bytes() == row["snapshot"].encode("utf-8")
    assert ledger.get_task(spec.task_id) == row

    again = intake.queue(
        _prepare_for_queue(saved, configured_config, tmp_path), ledger, config=configured_config
    )
    assert isinstance(again, intake.Queued)
    assert again.related_tests_added == again.co_change_added == []
    assert again.spec.paths == saved.paths
    assert again.spec.extra["intake"]["co_change_added"] == stamp["co_change_added"]
    assert again.spec.extra["intake"]["related_tests_added"] == stamp["related_tests_added"]
    assert again.notes == expected_notes


@pytest.mark.parametrize("case", ["warn", "queued-in-file", "queued-in-ledger", "edited", "draft"])
def test_queue_co_change_advisory_without_additions(
    co_change_project, configured_config, tmp_path, case
):
    if case == "warn":
        (co_change_project / ".helmraiser/project.toml").write_text(
            CO_CHANGE_RULE + 'mode = "warn"\n', encoding="utf-8"
        )
    spec = _task(
        co_change_project,
        configured_config,
        status="queued" if case == "queued-in-file" else "draft",
        paths=(WORKFLOW_PATH,),
        acceptance=ACCEPTANCE.replace(f"pytest {TEST_PATH}", "pytest -q"),
    )
    ledger = Ledger(tmp_path / "ledger.db")
    if case == "queued-in-ledger":
        ledger.upsert_task(replace(spec, status="queued"), render_task(spec))
    prepared = _prepare_for_queue(spec, configured_config, tmp_path, approve=case != "draft")
    result = intake.queue(
        replace(prepared, edited=case == "edited"), ledger, config=configured_config
    )

    assert isinstance(result, intake.Queued)
    assert result.notes == [CO_CHANGE_NOTE]
    assert result.co_change_added == result.related_tests_added == []
    assert result.spec.paths == spec.paths
    assert "co_change_added" not in result.spec.extra.get("intake", {})


@pytest.mark.parametrize("case", ["no-trigger", "no-paths", "no-rules"])
def test_queue_co_change_no_applicable_rule(co_change_project, configured_config, tmp_path, case):
    if case == "no-rules":
        (co_change_project / ".helmraiser/project.toml").unlink()
    spec = _task(
        co_change_project,
        configured_config,
        paths={
            "no-trigger": ("src/widget.py",),
            "no-paths": None,
            "no-rules": ("src/widget.py", WORKFLOW_PATH),
        }[case],
        acceptance=ACCEPTANCE,
    )
    ledger = Ledger(tmp_path / "ledger.db")
    prepared = _prepare_for_queue(spec, configured_config, tmp_path)
    result = intake.queue(prepared, ledger, config=configured_config)

    assert isinstance(result, intake.Queued)
    assert result.co_change_added == []
    assert "co_change_added" not in result.spec.extra["intake"]
    if case == "no-paths":
        assert result.spec.paths is None
        assert result.related_tests_added == []
        assert result.notes == []
    else:
        assert result.spec.paths == (*(spec.paths or ()), TEST_PATH)
        assert result.related_tests_added == [TEST_PATH]
        assert result.notes == [f"Added related tests to paths: {TEST_PATH}"]


@pytest.mark.parametrize("queued_in", ["file", "ledger"])
def test_queue_does_not_add_tests_to_already_queued_task(
    widget_project, configured_config, tmp_path, queued_in
):
    status = "queued" if queued_in == "file" else "draft"
    spec = _task(widget_project, configured_config, status=status, acceptance=ACCEPTANCE)
    ledger = Ledger(tmp_path / "ledger.db")
    if queued_in == "ledger":
        ledger.upsert_task(
            replace(spec, status="queued"), spec.source_path.read_text(encoding="utf-8")
        )
    prepared = _prepare_for_queue(spec, configured_config, tmp_path)

    result = intake.queue(prepared, ledger, config=configured_config)

    assert isinstance(result, intake.Queued)
    assert result.related_tests_count == 1
    assert result.related_tests_added == []
    assert result.spec.paths == spec.paths
    assert result.notes == [RELATED_NOTE, VERIFY_NOTE]
    assert "related_tests_added" not in result.spec.extra["intake"]


@pytest.mark.parametrize("queued_in", ["file", "ledger"])
def test_queue_related_cap_already_queued(widget_project, configured_config, tmp_path, queued_in):
    extras = [f"tests/test_extra{n:02}.py" for n in range(20)]
    for path in extras:
        (widget_project / path).write_text("from src.widget import widget\n", encoding="utf-8")
    subprocess.run(["git", "add", *extras], cwd=widget_project, check=True)
    status = "queued" if queued_in == "file" else "draft"
    spec = _task(
        widget_project,
        configured_config,
        status=status,
        acceptance=ACCEPTANCE.replace(f"pytest {TEST_PATH}", "pytest -q"),
    )
    ledger = Ledger(tmp_path / "ledger.db")
    if queued_in == "ledger":
        ledger.upsert_task(
            replace(spec, status="queued"), spec.source_path.read_text(encoding="utf-8")
        )
    prepared = _prepare_for_queue(spec, configured_config, tmp_path)

    result = intake.queue(prepared, ledger, config=configured_config)

    assert isinstance(result, intake.Queued)
    assert result.related_tests_count == 21
    assert result.related_tests_added == []
    assert result.spec.paths == spec.paths
    assert "related_tests_added" not in result.spec.extra["intake"]
    assert result.notes == [
        f"tests outside paths exercise in-scope files: {', '.join(extras[:10])} and 11 more"
        " (intake adds only the 20 most relevant when it first queues the task)"
        " — add them to paths if the change may need to update them"
    ]


def test_queue_skips_related_tests_when_edited(widget_project, configured_config, tmp_path):
    spec = _task(widget_project, configured_config, acceptance=ACCEPTANCE)
    prepared = _prepare_for_queue(spec, configured_config, tmp_path)
    ledger = Ledger(tmp_path / "ledger.db")
    assert prepared.preview.would_add == [TEST_PATH]

    result = intake.queue(replace(prepared, edited=True), ledger, config=configured_config)

    assert isinstance(result, intake.Queued)
    assert result.related_tests_count == 0
    assert result.related_tests_added == []
    assert result.spec.paths == spec.paths
    assert result.notes == []


@pytest.mark.parametrize(("approve", "enforced"), [(True, True), (True, False), (False, True)])
def test_queue_never_startable(
    tmp_project, configured_config, tmp_path, monkeypatch, green_check, approve, enforced
):
    spec = _task(tmp_project, configured_config, acceptance=ACCEPTANCE)
    prepared = _prepare_for_queue(spec, configured_config, tmp_path, approve=approve, check=True)
    ledger = Ledger(tmp_path / "ledger.db")
    monkeypatch.setattr(intake, "never_startable", lambda *a: {"reason": "over cap"})
    monkeypatch.setattr(intake, "never_startable_text", lambda *a: "will never start")
    monkeypatch.setattr(intake, "caps_enforcement", lambda *a: (enforced, "test"))

    result = intake.queue(prepared, ledger, config=configured_config)

    if approve and enforced:
        assert prepared.check is not None
        assert result == intake.Refused(
            "refusing to queue widget: over cap: will never start", check=prepared.check
        )
        assert spec.source_path.read_bytes() == prepared.source_text.encode("utf-8")
        assert ledger.get_task(spec.task_id) is None
    else:
        assert isinstance(result, intake.Queued)
        assert result.notes == [
            (
                "over cap: will never start; intake --yes will refuse it"
                if enforced
                else "over cap (caps are not enforced, so it may run now): will never start"
            )
        ]
        row = ledger.get_task(spec.task_id)
        assert row is not None and row["status"] == prepared.spec.status


def test_queue_refuses_invalid_augmented_paths(
    tmp_project, configured_config, tmp_path, monkeypatch, green_check
):
    spec = _task(tmp_project, configured_config, acceptance=ACCEPTANCE)
    prepared = _prepare_for_queue(spec, configured_config, tmp_path, check=True)
    ledger = Ledger(tmp_path / "ledger.db")
    monkeypatch.setattr(intake, "related_tests_outside_scope", lambda *a: ["../test_widget.py"])

    result = intake.queue(prepared, ledger, config=configured_config)

    assert isinstance(result, intake.Refused)
    assert result.message == "augmented task is not valid"
    assert result.errors and "../test_widget.py" in result.errors[0]
    assert prepared.check is not None and result.check is None
    assert spec.source_path.read_bytes() == prepared.source_text.encode("utf-8")
    assert ledger.get_task(spec.task_id) is None


def test_queue_co_change_invalid_augmentation_refuses_before_writing(
    co_change_project, configured_config, tmp_path, monkeypatch
):
    spec = _task(
        co_change_project,
        configured_config,
        paths=("src/widget.py", WORKFLOW_PATH),
        acceptance=ACCEPTANCE,
    )
    prepared = _prepare_for_queue(spec, configured_config, tmp_path)
    ledger = Ledger(tmp_path / "ledger.db")
    source = spec.source_path.read_bytes()

    def refuse(augmented):
        assert augmented.paths == ("src/widget.py", WORKFLOW_PATH, TEST_PATH, PIN_PATH)
        return ["invalid augmented scope"]

    monkeypatch.setattr(intake, "validate_task", refuse)
    result = intake.queue(prepared, ledger, config=configured_config)

    assert result == intake.Refused("augmented task is not valid", ["invalid augmented scope"])
    assert spec.source_path.read_bytes() == source
    assert ledger.get_task(spec.task_id) is None


def test_queue_co_change_active_race_restores_file_and_reports_advisory(
    co_change_project, configured_config, tmp_path, monkeypatch, green_check
):
    spec = _task(
        co_change_project, configured_config, paths=(WORKFLOW_PATH,), acceptance=ACCEPTANCE
    )
    prepared = _prepare_for_queue(spec, configured_config, tmp_path, check=True)
    ledger = Ledger(tmp_path / "ledger.db")
    source = spec.source_path.read_bytes()

    def refuse(augmented, _snapshot):
        assert augmented.paths == (WORKFLOW_PATH, PIN_PATH)
        raise TaskActive("task already active")

    monkeypatch.setattr(ledger, "upsert_task", refuse)
    result = intake.queue(prepared, ledger, config=configured_config)

    assert result == intake.Refused(
        "task already active", check=prepared.check, notes=[CO_CHANGE_NOTE]
    )
    assert spec.source_path.read_bytes() == source
    assert ledger.get_task(spec.task_id) is None


@pytest.mark.parametrize("approve", [True, False])
def test_queue_task_active_restores_only_queued_writes(
    widget_project, configured_config, tmp_path, monkeypatch, green_check, approve
):
    spec = _task(widget_project, configured_config, body="Improve the widget’s behaviour.")
    source = spec.source_path.read_bytes().replace(b"\n", b"\r\n")
    spec.source_path.write_bytes(source)
    prepared = _prepare_for_queue(spec, configured_config, tmp_path, approve=approve, check=True)
    ledger = Ledger(tmp_path / "ledger.db")
    ledger.upsert_task(spec, prepared.source_text)
    before = ledger.get_task(spec.task_id)

    def refuse(self, spec, snapshot):
        assert spec.source_path.read_bytes() == snapshot.encode("utf-8") != source
        raise TaskActive("task already active")

    monkeypatch.setattr(Ledger, "upsert_task", refuse)
    result = intake.queue(prepared, ledger, config=configured_config)

    assert prepared.check is not None
    assert result == intake.Refused(
        "task already active", check=prepared.check if approve else None
    )
    expected = source if approve else render_task(prepared.spec).encode("utf-8")
    assert spec.source_path.read_bytes() == expected
    assert ledger.get_task(spec.task_id) == before


@pytest.mark.parametrize("change", ["edit", "delete"])
def test_queue_task_active_preserves_concurrent_file_change(
    widget_project, configured_config, tmp_path, monkeypatch, green_check, change
):
    spec = _task(widget_project, configured_config)
    path = spec.source_path
    source = path.read_bytes()
    edited = source + b"\nOwner edited the task file during queueing.\n"
    prepared = _prepare_for_queue(spec, configured_config, tmp_path, check=True)
    assert prepared.check is not None and prepared.check["summary"] == "green"
    ledger = Ledger(tmp_path / "ledger.db")
    ledger.upsert_task(spec, source.decode("utf-8"))
    before = ledger.get_task(spec.task_id)
    assert before is not None and before["status"] == "draft"

    def refuse(queued, snapshot):
        assert queued.status == "queued"
        assert path.read_bytes() == snapshot.encode("utf-8") != source
        if change == "edit":
            path.write_bytes(edited)
        else:
            path.unlink()
        raise TaskActive("task already active")

    monkeypatch.setattr(ledger, "upsert_task", refuse)
    result = intake.queue(prepared, ledger, config=configured_config)

    if change == "edit":
        assert path.read_bytes() == edited
    else:
        assert not path.exists()
    assert result == intake.Refused("task already active", check=prepared.check)
    assert ledger.get_task(spec.task_id) == before


def test_queue_saves_draft_without_an_intake_stamp(widget_project, configured_config, tmp_path):
    spec = _task(widget_project, configured_config)
    prepared = _prepare_for_queue(spec, configured_config, tmp_path, approve=False)
    ledger = Ledger(tmp_path / "ledger.db")

    result = intake.queue(prepared, ledger, config=configured_config)

    assert isinstance(result, intake.Queued)
    assert result.spec == prepared.spec
    assert result.related_tests_count == 0
    assert result.related_tests_added == []
    row = ledger.get_task(result.task_id)
    assert row is not None and row["status"] == "draft"
    assert row["queued_at"] is None
    assert row["snapshot"] == spec.source_path.read_text(encoding="utf-8")
    assert "intake" not in load_task(spec.source_path, configured_config).extra
