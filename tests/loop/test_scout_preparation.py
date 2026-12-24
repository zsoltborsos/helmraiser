"""Scout draft preparation: a draft the owner changed is no longer Helmraiser's to rewrite."""

from __future__ import annotations

import fcntl
import json
import stat
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from helmraiser.ledger.db import Ledger
from helmraiser.loop import intake as intake_logic
from helmraiser.loop.intake import IntakeOutcome, run_acceptance_check
from helmraiser.loop.scout import ScoutOutcome, drop_draft, execute_scout
from helmraiser.task.loader import load_task
from helmraiser.task.model import TaskSpec, VerifyStep
from helmraiser.utils.markdown import parse_frontmatter
from tests.cli.test_scout_drafts import candidate
from tests.cli.test_scout_requests import (
    available_headroom,  # noqa: F401
    config_for,
)
from tests.mocks.scripted_pi_adapter import PiScript, ScriptedPiAdapter

pytestmark = pytest.mark.usefixtures("available_headroom")

STOPPED = "preparation stopped: the draft changed after Helmraiser last wrote it"
DROP_REASON = "not wanted"

Owner = Callable[[Ledger, str], None]


def drop(ledger: Ledger, task_id: str) -> None:
    drop_draft(ledger, ledger.get_task(task_id) or {}, DROP_REASON)


def queue(ledger: Ledger, task_id: str) -> None:
    config = config_for()
    path = Path((ledger.get_task(task_id) or {})["source_path"])
    spec = load_task(path, config)
    adapter = ScriptedPiAdapter(
        {"intake": PiScript(final_text='```yaml\nverify: [{name: owner-check, run: "true"}]\n```')}
    )
    prepared = intake_logic.prepare(
        spec,
        adapter=adapter,
        model=spec.models["intake"],
        config=config,
        data_dir=ledger.db_path.parent / "data",
        approve=True,
    )
    assert isinstance(prepared, intake_logic.Prepared), prepared
    queued = intake_logic.queue(prepared, ledger, config=config)
    assert isinstance(queued, intake_logic.Queued), queued
    assert queued.task_id == task_id


@dataclass
class Prepared:
    ledger: Ledger
    outcome: ScoutOutcome
    intakes: int
    preflights: int
    preflight_kwargs: list[dict[str, object]]

    @property
    def task_id(self) -> str:
        return self.outcome.written_task_ids[0]

    @property
    def path(self) -> Path:
        return Path(self.outcome.written_paths[0])

    @property
    def frontmatter(self) -> dict:
        return parse_frontmatter(self.path.read_text(encoding="utf-8"))["frontmatter"]

    @property
    def verify_names(self) -> list[str]:
        return [step["name"] for step in self.frontmatter.get("verify") or []]

    @property
    def notes(self) -> list[str]:
        return self.ledger.get_scout_draft(self.task_id)["intake_notes"]


def prepare(
    tmp_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    owner: Owner | None = None,
    when: tuple[str, int] = ("never", 0),
    base: str | None = None,
) -> Prepared:
    """Scout one candidate whose acceptance check fails on the first attempt.

    ``owner`` acts on the draft during the ``when`` step ("intake" or "preflight", call number).
    Each intake proposes a verify step named ``check-<call number>``.
    """
    ledger = Ledger(tmp_path / "ledger.db")
    adapter = ScriptedPiAdapter({"scout": PiScript(final_text=json.dumps([candidate()]))})
    monkeypatch.setattr("helmraiser.loop.scout._leeboard_brief", lambda repo: None)
    counts = {"intake": 0, "preflight": 0}
    preflight_kwargs: list[dict[str, object]] = []

    def owner_acts(step: str) -> None:
        counts[step] += 1
        if owner is not None and when == (step, counts[step]):
            owner(ledger, ledger.list_tasks()[0]["task_id"])

    def intake(spec: TaskSpec, *, feedback: str | None = None) -> IntakeOutcome:
        owner_acts("intake")
        name = f"check-{counts['intake']}"
        step = VerifyStep(name, "true")
        return IntakeOutcome(replace(spec, verify=(step,), base=base), {"verify": [name]}, [], [])

    def preflight(repo: Path, steps: list[VerifyStep], **kwargs: object) -> dict:
        owner_acts("preflight")
        preflight_kwargs.append(kwargs)
        command = {
            "name": steps[0].name,
            "command": steps[0].run,
            "exit_code": 1,
            "passed": False,
            "seconds": 0.1,
            "output": "boom",
            "tail": "boom",
            "hints": [],
        }
        return {"commands": [command], "error": None}

    monkeypatch.setattr("helmraiser.loop.intake.run_preflight_steps", preflight)
    config = config_for(tmp_project)
    data_dir = tmp_path / "data"
    outcome = execute_scout(
        tmp_project,
        ledger,
        config,
        data_dir,
        adapter,
        intake,
        lambda spec: run_acceptance_check(spec, config=config, data_dir=data_dir),
        force=True,
    )
    assert outcome.outcome == "succeeded", outcome.error
    return Prepared(ledger, outcome, counts["intake"], counts["preflight"], preflight_kwargs)


def test_scout_holds_lock_from_admission_through_finish(tmp_project, tmp_path, monkeypatch):
    create_scout = Ledger.create_scout
    finish_scout = Ledger.finish_scout
    checked = []

    def check_lock(scout_id):
        path = tmp_path / "data" / "runs" / scout_id / "scout.lock"
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        with path.open("r+b") as handle:
            with pytest.raises(BlockingIOError):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        checked.append(path)

    def create(self, record, **kwargs):
        check_lock(record["id"])
        assert self.get_scout(record["id"]) is None
        return create_scout(self, record, **kwargs)

    def finish(self, scout_id, **kwargs):
        check_lock(scout_id)
        return finish_scout(self, scout_id, **kwargs)

    monkeypatch.setattr(Ledger, "create_scout", create)
    monkeypatch.setattr(Ledger, "finish_scout", finish)
    result = prepare(tmp_project, tmp_path, monkeypatch)

    assert result.ledger.get_scout(result.outcome.scout_id)["outcome"] == "succeeded"
    path = Path(result.outcome.report_path).with_name("scout.lock")
    assert checked == [path, path]
    with path.open("r+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize(
    ("base", "expected_ref"), [("feature/x", "refs/heads/feature/x"), (None, "HEAD")]
)
def test_preflight_runs_on_the_draft_base_branch(
    tmp_project, tmp_path, monkeypatch, base, expected_ref
):
    result = prepare(tmp_project, tmp_path, monkeypatch, base=base)

    assert [kwargs.get("ref") for kwargs in result.preflight_kwargs] == [expected_ref, expected_ref]


def test_an_unchanged_draft_gets_both_attempts(tmp_project, tmp_path, monkeypatch):
    result = prepare(tmp_project, tmp_path, monkeypatch)

    assert (result.intakes, result.preflights) == (2, 2)
    assert result.verify_names == ["check-2"]
    assert result.frontmatter["status"] == "draft"
    assert result.ledger.get_task(result.task_id)["status"] == "draft"
    assert result.ledger.get_task(result.task_id)["snapshot"] == result.path.read_text()
    assert STOPPED not in result.notes


# (step the owner acts during, call number) -> (intake calls, preflight calls, verify names kept)
MOMENTS = {
    "during the first intake": (("intake", 1), (1, 0), []),
    "between the attempts": (("preflight", 1), (1, 1), ["check-1"]),
    "during the retry intake": (("intake", 2), (2, 1), ["check-1"]),
}


@pytest.mark.parametrize("moment", MOMENTS)
def test_a_dropped_draft_stays_dropped(tmp_project, tmp_path, monkeypatch, moment):
    when, (intakes, preflights), verify_names = MOMENTS[moment]

    result = prepare(tmp_project, tmp_path, monkeypatch, owner=drop, when=when)

    assert result.frontmatter["status"] == "dropped"
    assert result.frontmatter["drop_reason"] == DROP_REASON
    assert result.verify_names == verify_names
    task = result.ledger.get_task(result.task_id)
    assert task["status"] == "dropped"
    assert task["snapshot"] == result.path.read_text()
    assert STOPPED in result.notes
    assert STOPPED in Path(result.outcome.report_path).read_text()
    assert (result.intakes, result.preflights) == (intakes, preflights)


@pytest.mark.parametrize("moment", MOMENTS)
def test_a_queued_draft_stays_queued(tmp_project, tmp_path, monkeypatch, moment):
    when, (intakes, preflights), verify_names = MOMENTS[moment]

    result = prepare(tmp_project, tmp_path, monkeypatch, owner=queue, when=when)

    assert result.frontmatter["status"] == "queued"
    assert result.verify_names == (verify_names or ["owner-check"])
    task = result.ledger.get_task(result.task_id)
    assert task["status"] == "queued"
    assert task["snapshot"] == result.path.read_text()
    assert STOPPED in result.notes
    assert (result.intakes, result.preflights) == (intakes, preflights)


def test_a_draft_edited_by_hand_is_not_overwritten(tmp_project, tmp_path, monkeypatch):
    def edit(ledger: Ledger, task_id: str) -> None:
        path = Path(ledger.get_task(task_id)["source_path"])
        path.write_text(path.read_text() + "\nOwner's own words.\n", encoding="utf-8")

    result = prepare(tmp_project, tmp_path, monkeypatch, owner=edit, when=("intake", 2))

    assert "Owner's own words." in result.path.read_text()
    assert result.verify_names == ["check-1"]
    assert result.frontmatter["status"] == "draft"
    assert STOPPED in result.notes


def test_a_task_queued_in_the_ledger_alone_is_not_overwritten(tmp_project, tmp_path, monkeypatch):
    def queue_in_ledger(ledger: Ledger, task_id: str) -> None:
        assert ledger.set_task_status(task_id, "queued")

    result = prepare(tmp_project, tmp_path, monkeypatch, owner=queue_in_ledger, when=("intake", 2))

    assert result.ledger.get_task(result.task_id)["status"] == "queued"
    assert result.verify_names == ["check-1"]
    assert STOPPED in result.notes
