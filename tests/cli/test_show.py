"""``helmraiser show``: one run's state and limits, read from the ledger and the run's task
snapshot. Over a seeded ledger: no pi, no network. The runner-driven shapes (a rework
allowance that stops a run below ``max_iterations``) are in tests/loop/test_retry_budget.py."""

from __future__ import annotations

import copy
import json
import re
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from helmraiser.cli import app, monitor
from helmraiser.config import DEFAULT_CONFIG
from helmraiser.ledger.db import Ledger
from helmraiser.ledger.rundir import RunDir
from helmraiser.loop.blinding import Blind, hidden_setup
from helmraiser.loop.prompts import REBASE_NOTE
from helmraiser.loop.stats import build_stats
from helmraiser.loop.verify import VerifyResult
from helmraiser.task.loader import parse_task

runner = CliRunner()

TASK = """---
id: {id}
title: Fix it
project: {project}
status: queued
policy: review
isolation: none
budget:
  max_cost_usd: {cost}
  max_minutes: {minutes}
  max_iterations: {iterations}
verify:
  - name: marker
    run: test -f done.txt
---
## Goal

Make the widget work.
"""

RUN_ID = "0123abcd-0000-4000-8000-000000000001"
NOW = 1_800_000_000.0
SHOW_KEYS = {
    "last_land",
    "discarded_fixes",
    "run_id",
    "task_id",
    "project",
    "status",
    "stage",
    "failure_reason",
    "verdict",
    "models",
    "arm",
    "policy",
    "delivery",
    "base_branch",
    "base_commit",
    "head_commit",
    "branch_name",
    "pr_url",
    "worktree_path",
    "worktree_exists",
    "hosts",
    "verify_steps",
    "started_at",
    "ended_at",
    "pending_approval",
    "approved_over_severe",
    "rework_rounds",
    "reworks",
    "coordinator_reworks",
    "rethink_task",
    "landed_outside",
    "review",
    "warnings",
    "limits",
}


@pytest.fixture(autouse=True)
def cli_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(monitor, "load_config", lambda: copy.deepcopy(DEFAULT_CONFIG))


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "data"


@pytest.fixture
def ledger(data_dir: Path) -> Ledger:
    return Ledger(data_dir / "helmraiser.db")


def seed(
    ledger: Ledger,
    data_dir: Path,
    project: Path,
    *,
    run_id: str = RUN_ID,
    status: str = "failed",
    cost: float = 5.0,
    minutes: int = 90,
    iterations: int = 4,
    snapshot_file: bool = True,
    **row: Any,
) -> str:
    text = TASK.format(
        id="fix-widget", project=project, cost=cost, minutes=minutes, iterations=iterations
    )
    spec = parse_task(text, project / "topics" / "fix-widget.md", copy.deepcopy(DEFAULT_CONFIG))
    task_id = ledger.upsert_task(spec, text)
    ledger.create_run(
        {
            "run_id": run_id,
            "task_id": task_id,
            "project": str(project),
            "status": status,
            "policy": "review",
            "isolation": "none",
            "model_implement": "prov/impl",
            "model_review": "prov/rev",
            "pi_version": "0.87.1",
            "started_at": NOW - 7200,
            "ended_at": NOW - 3600 if status in ("failed", "landed") else None,
            **row,
        }
    )
    if snapshot_file:
        rundir = RunDir(run_id, data_dir)
        rundir.create()
        rundir.task_md.write_text(text, encoding="utf-8")
    return task_id


def event(ledger: Ledger, run_id: str, ts: float, type_: str, payload: dict[str, Any]) -> None:
    """``append_event`` stamps the current time; the minutes need chosen ones."""
    with ledger._write() as conn:
        conn.execute(
            "INSERT INTO run_events (run_id, ts, source, stage, type, payload) "
            "VALUES (?, ?, 'helmraiser', NULL, ?, ?)",
            (run_id, ts, type_, json.dumps(payload)),
        )


def show(*args: str, data_dir: Path):
    return runner.invoke(app, ["show", *args, "--data-dir", str(data_dir)])


def test_a_fresh_failed_run_reports_its_state_and_limits(
    ledger: Ledger, data_dir: Path, tmp_path: Path
):
    project = tmp_path / "project"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    task_id = seed(
        ledger,
        data_dir,
        project,
        stage="verify",
        failure_reason="verify_failed: marker",
        verdict="pass",
        delivery="pr",
        base_branch="main",
        base_commit="a" * 40,
        head_commit="b" * 40,
        branch_name="helmraiser/fix-widget",
        pr_url="https://example.test/pr/1",
        worktree_path=str(worktree),
        cost_usd=1.25,
    )
    for n in (1, 2, 3):
        ledger.start_iteration(RUN_ID, n, f"s{n}", "prov/impl")
    event(ledger, RUN_ID, NOW - 7200, "run_start", {})
    event(ledger, RUN_ID, NOW - 3600, "run_end", {"status": "failed", "active_minutes": 12.5})

    result = show(RUN_ID, "--json", data_dir=data_dir)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert set(payload) == SHOW_KEYS
    assert payload == {
        "run_id": RUN_ID,
        "task_id": task_id,
        "project": str(project),
        "status": "failed",
        "stage": "verify",
        "failure_reason": "verify_failed: marker",
        "verdict": "pass",
        "models": {
            "plan": None,
            "implement": "prov/impl",
            "fallback": None,
            "review": "prov/rev",
        },
        "arm": None,
        "policy": "review",
        "delivery": "pr",
        "base_branch": "main",
        "base_commit": "a" * 40,
        "head_commit": "b" * 40,
        "branch_name": "helmraiser/fix-widget",
        "pr_url": "https://example.test/pr/1",
        "worktree_path": str(worktree),
        "worktree_exists": True,
        "hosts": [],
        "verify_steps": None,
        "started_at": "2027-01-15T06:00:00+00:00",
        "ended_at": "2027-01-15T07:00:00+00:00",
        "pending_approval": None,
        "approved_over_severe": None,
        "rework_rounds": 0,
        "reworks": [],
        "coordinator_reworks": 0,
        "rethink_task": False,
        "landed_outside": None,
        "last_land": None,
        "review": None,
        "discarded_fixes": [],
        "warnings": [],
        "limits": {
            "iterations": {"used": 3, "limit": 4, "limit_source": "max_iterations"},
            "cost_usd": {"used": 1.25, "estimate": 5.0, "limit": 50.0},
            "minutes": {"used": 12.5, "limit": 90.0},
        },
    }


def test_show_reads_legacy_discarded_fixes_in_ledger_order(ledger, data_dir, tmp_path):
    seed(ledger, data_dir, tmp_path / "project")
    event(ledger, RUN_ID, NOW, "review_round_abandoned", {"round": 1, "reason": "old"})
    event(
        ledger,
        RUN_ID,
        NOW,
        "rework_requested",
        {
            **REBASE_ONLY,
            "round": 1,
            "extra_minutes": 10.0,
            "iterations_before": 1,
            "iteration_allowance": 2,
        },
    )
    event(ledger, RUN_ID, NOW, "review_round_abandoned", {"round": 1, "reason": "verify_exhausted"})
    ledger.append_event(RUN_ID, "pi", "review_round_abandoned", {"reason": "not a ledger decision"})
    event(
        ledger, RUN_ID, NOW - 3600, "review_round_abandoned", {"round": 2, "reason": "budget:cost"}
    )

    result = show(RUN_ID, "--json", data_dir=data_dir)

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["discarded_fixes"] == [
        {
            "round": 1,
            "reason": "verify_exhausted",
            "failed_steps": [],
            "ref": None,
            "commit": None,
            "save_error": None,
            "at": "2027-01-15T08:00:00+00:00",
        },
        {
            "round": 2,
            "reason": "budget:cost",
            "failed_steps": [],
            "ref": None,
            "commit": None,
            "save_error": None,
            "at": "2027-01-15T07:00:00+00:00",
        },
    ]


def test_text_output_is_short_labelled_lines(ledger: Ledger, data_dir: Path, tmp_path: Path):
    seed(
        ledger,
        data_dir,
        tmp_path / "project",
        failure_reason="budget:iterations",
        branch_name="helmraiser/fix-widget",
        worktree_path=str(tmp_path / "gone"),
        cost_usd=1.5,
    )
    for n in (1, 2, 3, 4):
        ledger.start_iteration(RUN_ID, n, f"s{n}", "prov/impl")
    event(ledger, RUN_ID, NOW - 7200, "run_start", {})
    event(ledger, RUN_ID, NOW - 3600, "run_end", {"status": "failed", "active_minutes": 12.0})

    result = show(RUN_ID[:8], data_dir=data_dir)

    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert f"run_id: {RUN_ID}" in lines
    assert "status: failed" in lines
    assert "failure_reason: budget:iterations" in lines
    assert f"worktree_path: {tmp_path / 'gone'} (missing)" in lines
    assert "iterations: 4 of 4 (max_iterations)" in lines
    assert "cost_usd: 1.5000 (estimate 5.0000, stops at 50.0000)" in lines
    assert "minutes: 12.0 of 90.0" in lines
    assert not any(
        line.startswith(("pr:", "pr_url", "stage", "pending_approval")) for line in lines
    )
    assert not any(line.startswith("hosts:") for line in lines)
    assert not any(
        line.startswith(("rework_rounds:", "coordinator_reworks:", "  round ")) for line in lines
    )
    assert all(len(line) < 200 for line in lines)


def test_project_verify_show(ledger: Ledger, data_dir: Path, tmp_path: Path):
    seed(ledger, data_dir, tmp_path / "project")

    def displayed() -> tuple[Any, list[str]]:
        json_result = show(RUN_ID, "--json", data_dir=data_dir)
        text_result = show(RUN_ID, data_dir=data_dir)
        assert json_result.exit_code == 0, json_result.output
        assert text_result.exit_code == 0, text_result.output
        return json.loads(json_result.output)["verify_steps"], [
            line for line in text_result.output.splitlines() if line.startswith("verify_steps:")
        ]

    assert displayed() == (None, [])

    steps = [
        {"name": "lint", "source": "task"},
        {"name": "types", "source": "task"},
        {"name": "import\nweight", "source": "project"},
    ]
    event(
        ledger,
        RUN_ID,
        NOW - 7200,
        "run_start",
        {"verify_steps": [{"name": "older", "source": "task"}]},
    )
    event(ledger, RUN_ID, NOW - 7000, "run_start", {"verify_steps": steps})
    event(ledger, RUN_ID, NOW - 6900, "run_resume", {"from": "plan"})
    assert displayed() == (steps, ["verify_steps: lint, types, import weight (project)"])

    row = ledger.get_run(RUN_ID)
    assert row is not None
    blind = Blind(ledger, {"run_x": RUN_ID, "run_y": None, "experiment_id": 1})
    blinded = monitor.build_show(ledger, row, data_dir, NOW, blind=blind)
    assert blinded["verify_steps"] == steps
    assert {key: blinded[key] for key in ("models", "arm")} == hidden_setup()

    event(ledger, RUN_ID, NOW - 4000, "run_start", {})
    assert displayed() == (None, [])


def test_pair_show_reports_restored_verify_and_keeps_ordinary_failures(
    ledger: Ledger, data_dir: Path, tmp_path: Path
):
    project = tmp_path / "project"
    x, y = RUN_ID, "0123abcd-0000-4000-8000-000000000002"
    task_id = seed(ledger, data_dir, project, run_id=x, status="awaiting_approval")
    seed(ledger, data_dir, project, run_id=y, failure_reason="verify_failed: marker")
    experiment = ledger.start_experiment(
        "e", {"A": {}, "B": {"models": {"implement": {"model": "prov/other"}}}}, quota_brake=0.85
    )
    pair_id = ledger.create_pair(experiment, task_id, "B", "A")
    with ledger._write() as conn:
        conn.execute("UPDATE pairs SET run_x = ?, run_y = ? WHERE id = ?", (x, y, pair_id))
    ledger.record_approval(x, "merge", "pending")

    def record_verify(run_id: str, n: int, ts: float, passed: bool) -> None:
        results = [VerifyResult("marker", passed, 0 if passed else 1, 0.1, "").as_dict()]
        ledger.start_iteration(run_id, n, "s", "prov/impl")
        ledger.finish_iteration(
            run_id,
            n,
            agent_ok=True,
            commit_sha=f"commit-{n}",
            verify_passed=passed,
            verify_results=results,
        )
        event(ledger, run_id, ts, "verify_result", {"n": n, "passed": passed, "results": results})

    record_verify(x, 1, NOW - 7000, passed=True)
    event(ledger, x, NOW - 6900, "review_feedback", {"round": 1})
    record_verify(x, 2, NOW - 6800, passed=False)
    event(
        ledger, x, NOW - 6700, "review_round_abandoned", {"round": 1, "reason": "verify_exhausted"}
    )
    record_verify(y, 1, NOW - 4000, passed=False)

    result = show(task_id, "--json", data_dir=data_dir)

    assert result.exit_code == 0, result.output
    pair = json.loads(result.output)["pair"]
    assert (pair["x"]["verify"], pair["y"]["verify"]) == ("pass", "fail")
    assert pair["x"]["iterations"] == 2
    assert pair["pick"] is None and not pair["unblinded"]
    assert pair["reveal"] == {label: {"arm": "hidden", "overrides": "hidden"} for label in "XY"}

    packet = runner.invoke(app, ["pick-packet", task_id, "--data-dir", str(data_dir)])

    assert packet.exit_code == 0, packet.output
    assert "### Verify (Y)\n\n- marker: fail" in Path(packet.stdout.strip()).read_text()

    record_verify(x, 3, NOW - 6600, passed=False)
    result = show(task_id, "--json", data_dir=data_dir)

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["pair"]["x"]["verify"] == "fail"


def test_show_keeps_rework_notes_out_of_pair_view(ledger: Ledger, data_dir: Path, tmp_path: Path):
    project = tmp_path / "project"
    x, y = RUN_ID, "0123abcd-0000-4000-8000-000000000002"
    task_id = seed(ledger, data_dir, project, run_id=x, status="awaiting_approval")
    seed(ledger, data_dir, project, run_id=y)
    experiment = ledger.start_experiment(
        "e", {"A": {}, "B": {"models": {"implement": {"model": "prov/other"}}}}, quota_brake=0.85
    )
    pair_id = ledger.create_pair(experiment, task_id, "B", "A")
    with ledger._write() as conn:
        conn.execute("UPDATE pairs SET run_x = ?, run_y = ? WHERE id = ?", (x, y, pair_id))
    ledger.set_pair_pick(pair_id, "X", decided_by="failure")
    request = {
        "round": 1,
        "note": "Revisit the edge case from the first review.",
        "findings": [],
        "iterations_before": 1,
        "iteration_allowance": 2,
        "extra_minutes": 20.0,
    }
    ledger.append_event(x, "helmraiser", "rework_requested", request)

    result = show(task_id, "--json", data_dir=data_dir)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    pair = payload["pair"]
    assert all("reworks" not in row for row in (payload, pair, pair["x"], pair["y"]))

    result = show(task_id, data_dir=data_dir)
    assert result.exit_code == 0, result.output
    assert "round 1 note:" not in result.output
    assert request["note"] not in result.output

    result = show(x, "--json", data_dir=data_dir)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["reworks"] == [request]


def test_show_reports_host_events_in_order(ledger: Ledger, data_dir: Path, tmp_path: Path):
    seed(ledger, data_dir, tmp_path / "project")
    timings = {"steps": 32.45, "services": 0, "setup": 20.78, "sync": 0.29}
    event(
        ledger,
        RUN_ID,
        NOW - 3700,
        "host_batch",
        {
            "host": "builder",
            "kind": "verify",
            "log_prefix": "verify-3",
            "seconds": 54.18,
            "timings": timings,
            "code_commit": "a" * 40,
        },
    )
    event(
        ledger, RUN_ID, NOW - 3680, "host_fallback", {"kind": "evidence", "reason": "no free slot"}
    )
    event(
        ledger,
        RUN_ID,
        NOW - 3640,
        "host_setup_failed",
        {"host": "builder", "setup": {"tail": "setup exit 1"}},
    )
    event(
        ledger,
        RUN_ID,
        NOW - 3600,
        "host_drop_failed",
        {"host": "builder", "reason": "Connection refused"},
    )

    result = show(RUN_ID, data_dir=data_dir)
    assert result.exit_code == 0, result.output
    assert [line for line in result.output.splitlines() if line.startswith("hosts:")] == [
        "hosts: verify-3 on builder 54.2s (sync 0.3s, setup 20.8s, services 0.0s, steps 32.5s)",
        "hosts: evidence ran locally: no free slot",
        "hosts: setup failed on builder, ran locally",
    ]

    result = show(RUN_ID, "--json", data_dir=data_dir)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["hosts"] == [
        {
            "type": "host_batch",
            "host": "builder",
            "kind": "verify",
            "log_prefix": "verify-3",
            "seconds": 54.18,
            "timings": timings,
            "reason": None,
        },
        {
            "type": "host_fallback",
            "host": None,
            "kind": "evidence",
            "log_prefix": None,
            "seconds": None,
            "timings": None,
            "reason": "no free slot",
        },
        {
            "type": "host_setup_failed",
            "host": "builder",
            "kind": None,
            "log_prefix": None,
            "seconds": None,
            "timings": None,
            "reason": None,
        },
    ]


def test_show_uses_kind_for_older_host_batches(ledger: Ledger, data_dir: Path, tmp_path: Path):
    seed(ledger, data_dir, tmp_path / "project")
    event(
        ledger,
        RUN_ID,
        NOW - 3700,
        "host_batch",
        {"host": "builder", "kind": "verify", "timings": {"steps": 4}},
    )

    result = show(RUN_ID, data_dir=data_dir)
    assert result.exit_code == 0, result.output
    assert "hosts: verify on builder (steps 4.0s)" in result.output.splitlines()


def test_pr_link_is_first_in_human_output(ledger: Ledger, data_dir: Path, tmp_path: Path):
    seed(ledger, data_dir, tmp_path / "project", pr_url="https://example.test/pr/1")

    result = show(RUN_ID, data_dir=data_dir)

    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == "pr: https://example.test/pr/1"
    assert lines.count("pr: https://example.test/pr/1") == 1
    assert not any(line.startswith("pr_url:") for line in lines)
    assert "status: failed" in lines
    assert "iterations: 0 of 4 (max_iterations)" in lines
    assert "cost_usd: 0.0000 (estimate 5.0000, stops at 50.0000)" in lines
    assert "minutes: 60.0 of 90.0" in lines


def test_a_unique_prefix_finds_the_run_and_an_ambiguous_one_is_refused(
    ledger: Ledger, data_dir: Path, tmp_path: Path
):
    seed(ledger, data_dir, tmp_path / "project", run_id="abc111", status="landed")
    other = tmp_path / "other"
    seed(ledger, data_dir, other, run_id="abc222", status="landed")

    found = show("abc1", "--json", data_dir=data_dir)
    ambiguous = show("abc", "--json", data_dir=data_dir)

    assert found.exit_code == 0 and json.loads(found.output)["run_id"] == "abc111"
    assert ambiguous.exit_code == 1
    error = json.loads(ambiguous.output)["error"]
    assert "ambiguous run prefix: abc; matches: abc111, abc222" in error
    assert (
        "expected run id, task id (short id or <project-key>:<id>), or unique run prefix" in error
    )


@pytest.mark.parametrize("as_json", [False, True])
def test_an_unknown_reference_is_refused(ledger: Ledger, data_dir: Path, as_json: bool):
    flags = ["--json"] if as_json else []

    shown = show("nope", *flags, data_dir=data_dir)

    assert shown.exit_code == 1
    error = json.loads(shown.output)["error"] if as_json else " ".join(shown.output.split())
    assert "unknown ref: nope" in error
    assert (
        "expected run id, task id (short id or <project-key>:<id>), or unique run prefix" in error
    )


@pytest.mark.parametrize("full_key", [False, True])
@pytest.mark.parametrize("queued", [False, True])
def test_task_reference_selects_latest_run(
    ledger: Ledger, data_dir: Path, tmp_path: Path, full_key: bool, queued: bool
):
    project = tmp_path / "project"
    task_id = seed(ledger, data_dir, project, run_id="newest", started_at=NOW - 100)
    seed(ledger, data_dir, project, run_id="older", started_at=NOW - 200)
    ledger.set_task_status(task_id, "queued" if queued else "failed")

    result = show(task_id if full_key else "fix-widget", "--json", data_dir=data_dir)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["run_id"] == "newest"
    assert payload["task_id"] == task_id


def test_task_reference_breaks_timestamp_ties_by_run_id(
    ledger: Ledger, data_dir: Path, tmp_path: Path
):
    project = tmp_path / "project"
    task_id = seed(ledger, data_dir, project, run_id="zzz", started_at=NOW - 100)
    seed(ledger, data_dir, project, run_id="aaa", started_at=NOW - 100)

    result = show("fix-widget", "--json", data_dir=data_dir)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["run_id"] == "zzz"
    assert payload["task_id"] == task_id


def test_ambiguous_short_task_id_lists_full_keys(ledger: Ledger, data_dir: Path, tmp_path: Path):
    first = seed(ledger, data_dir, tmp_path / "first", run_id="first-run")
    second = seed(ledger, data_dir, tmp_path / "second", run_id="second-run")

    result = show("fix-widget", "--json", data_dir=data_dir)

    assert result.exit_code == 1
    error = json.loads(result.output)["error"]
    assert "ambiguous task id: fix-widget" in error
    assert first in error and second in error
    assert (
        "expected run id, task id (short id or <project-key>:<id>), or unique run prefix" in error
    )


def test_task_without_runs_is_refused(ledger: Ledger, data_dir: Path, tmp_path: Path):
    project = tmp_path / "project"
    text = TASK.format(id="fix-widget", project=project, cost=5, minutes=90, iterations=4)
    spec = parse_task(text, project / "fix-widget.md", copy.deepcopy(DEFAULT_CONFIG))
    ledger.upsert_task(spec, text)

    result = show("fix-widget", "--json", data_dir=data_dir)

    assert result.exit_code == 1
    assert json.loads(result.output)["error"] == "task fix-widget has no runs"


def test_show_help_names_accepted_references(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("COLUMNS", "120")
    result = runner.invoke(app, ["show", "--help"])

    assert result.exit_code == 0
    text = " ".join(re.sub(r"\x1b\[[0-9;]*m", "", result.output).split())
    assert "Run id, task id (short id or <project-key>:<id>), or unique run prefix" in text
    assert "most recent run" in text
    assert "the task's cost estimate" in text
    assert "global safety allowance that starts fresh at each retry or rework" in text
    assert "Reads the ledger, run snapshot and global config" in text


def test_show_writes_nothing(tmp_path: Path):
    missing = tmp_path / "never-created"

    result = show("anything", "--json", data_dir=missing)

    assert result.exit_code == 1
    assert "cannot read ledger" in json.loads(result.output)["error"]
    assert not missing.exists()


def test_the_limits_come_from_the_run_snapshot_not_the_task_file(
    ledger: Ledger, data_dir: Path, tmp_path: Path
):
    project = tmp_path / "project"
    seed(ledger, data_dir, project, iterations=4, cost=5.0)
    ledger.append_event(RUN_ID, "helmraiser", "run_start", {"verify_steps": []})
    source = project / "topics" / "fix-widget.md"
    source.parent.mkdir(parents=True)
    source.write_text(
        TASK.format(id="fix-widget", project=project, cost=50.0, minutes=900, iterations=40)
    )

    limits = json.loads(show(RUN_ID, "--json", data_dir=data_dir).output)["limits"]

    assert limits["iterations"]["limit"] == 4
    assert limits["cost_usd"] == {"used": 0.0, "estimate": 5.0, "limit": 50.0}


def test_without_a_run_directory_the_ledger_snapshot_is_used(
    ledger: Ledger, data_dir: Path, tmp_path: Path
):
    seed(ledger, data_dir, tmp_path / "project", iterations=7, snapshot_file=False)

    payload = json.loads(show(RUN_ID, "--json", data_dir=data_dir).output)

    assert payload["limits"]["iterations"]["limit"] == 7
    assert payload["limits"]["cost_usd"] == {"used": 0.0, "estimate": 5.0, "limit": 50.0}
    assert payload["warnings"] == []


def test_an_unreadable_snapshot_does_not_hide_the_safety_limit(
    ledger: Ledger, data_dir: Path, tmp_path: Path
):
    seed(ledger, data_dir, tmp_path / "project")
    RunDir(RUN_ID, data_dir).task_md.write_text("no front matter here")
    ledger.start_iteration(RUN_ID, 1, "s1", "prov/impl")

    result = show(RUN_ID, "--json", data_dir=data_dir)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["limits"] == {
        "iterations": {"used": 1, "limit": None, "limit_source": None},
        "cost_usd": {"used": 0.0, "estimate": None, "limit": 50.0},
        "minutes": {"used": 60.0, "limit": None},  # no run events: from started_at to ended_at
    }
    assert len(payload["warnings"]) == 1 and "no frontmatter" in payload["warnings"][0]
    text = show(RUN_ID, data_dir=data_dir).output
    assert "iterations: 1 of unknown" in text and "warning: " in text
    assert "cost_usd: 0.0000 (estimate unknown, stops at 50.0000)" in text


def test_show_uses_first_start_estimate_with_unreadable_snapshot(
    ledger: Ledger, data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    seed(ledger, data_dir, tmp_path / "project")
    RunDir(RUN_ID, data_dir).task_md.write_text("no front matter here")
    with monkeypatch.context() as patch:
        for ts, estimate in ((NOW, 0.0), (NOW - 10, 8.0)):
            patch.setattr(time, "time", lambda ts=ts: ts)
            ledger.append_event(
                RUN_ID,
                "helmraiser",
                "run_start",
                {"estimate": {"cost_usd": estimate, "size": None, "source": "manual"}},
            )

    result = show(RUN_ID, "--json", data_dir=data_dir)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["limits"]["cost_usd"] == {"used": 0.0, "estimate": 0.0, "limit": 50.0}
    assert len(payload["warnings"]) == 1 and "no frontmatter" in payload["warnings"][0]


def test_invalid_global_config_leaves_the_limits_unknown_and_says_why(
    ledger: Ledger, data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    seed(ledger, data_dir, tmp_path / "project")
    ledger.update_run(RUN_ID, cost_usd=1.5)

    def invalid_config():
        raise ValueError("run_cost_ceiling_usd must be a finite positive number")

    monkeypatch.setattr(monitor, "load_config", invalid_config)
    result = show(RUN_ID, "--json", data_dir=data_dir)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["limits"] == {
        "iterations": {"used": 0, "limit": None, "limit_source": None},
        "cost_usd": {"used": 1.5, "estimate": None, "limit": None},
        "minutes": {"used": 60.0, "limit": None},
    }
    assert payload["warnings"] == [
        "global config unreadable: run_cost_ceiling_usd must be a finite positive number"
    ]


@pytest.mark.parametrize(("ceiling", "threshold"), [(None, 51.5), (10.25, 11.75)])
def test_a_rework_shifts_the_safety_limit_and_adds_minutes(
    ledger: Ledger,
    data_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ceiling,
    threshold,
):
    if ceiling is not None:
        monkeypatch.setattr(
            monitor, "load_config", lambda: {**DEFAULT_CONFIG, "run_cost_ceiling_usd": ceiling}
        )
    seed(ledger, data_dir, tmp_path / "project", status="awaiting_approval", cost=4.0, minutes=40)
    ledger.update_run(RUN_ID, cost_usd=1.5)
    ledger.record_approval(RUN_ID, "merge", "pending")
    for n in range(1, 5):
        ledger.start_iteration(RUN_ID, n, f"s{n}", "prov/impl")
    ledger.hand_back(
        RUN_ID,
        "implement",
        rework={
            "approval_id": ledger.pending_approval(RUN_ID)["id"],
            "note": "again",
            "findings": [],
            "iteration_allowance": 2,
            "extra_minutes": 20.0,
        },
    )

    payload = json.loads(show(RUN_ID, "--json", data_dir=data_dir).output)

    assert payload["rework_rounds"] == 1 and payload["status"] == "resuming"
    assert payload["limits"] == {
        "iterations": {"used": 4, "limit": 6, "limit_source": "rework_allowance"},
        "cost_usd": {"used": 1.5, "estimate": 4.0, "limit": threshold},
        "minutes": {"used": 0.0, "limit": 60.0},
    }


FEEDBACK = {"note": "Fix the widget"}
REBASE_ONLY = {"note": REBASE_NOTE, "rebase": True, "mechanical": True}
REBASE_WITH_FEEDBACK = {"note": "Fix the widget after rebasing", "rebase": True}


@pytest.mark.parametrize(
    "requests,pending,count,rethink",
    [
        ([], "merge", 0, False),
        ([FEEDBACK], "merge", 1, False),
        ([FEEDBACK, FEEDBACK], "merge", 2, True),
        ([REBASE_ONLY, REBASE_ONLY, FEEDBACK], "merge", 1, False),
        ([REBASE_ONLY], "merge", 0, False),
        ([REBASE_WITH_FEEDBACK, FEEDBACK], "merge", 2, True),
        ([FEEDBACK, FEEDBACK], "plan", 2, True),
        ([FEEDBACK, FEEDBACK], None, 2, True),
    ],
)
def test_rework_tripwire_show(ledger, data_dir, tmp_path, requests, pending, count, rethink):
    seed(
        ledger, data_dir, tmp_path / "project", status="awaiting_approval" if pending else "failed"
    )
    if pending:
        ledger.record_approval(RUN_ID, pending, "pending")
    for round_n, request in enumerate(requests, 1):
        ledger.append_event(
            RUN_ID,
            "helmraiser",
            "rework_requested",
            {
                "round": round_n,
                "findings": [],
                "iterations_before": round_n,
                "iteration_allowance": 2,
                "extra_cost_usd": 2.0,
                "extra_minutes": 20.0,
                **request,
            },
        )

    result = show(RUN_ID, "--json", data_dir=data_dir)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["rework_rounds"] == len(requests)
    assert payload["coordinator_reworks"] == count
    assert payload["rethink_task"] is rethink
    if requests == [FEEDBACK, FEEDBACK] and pending == "merge":
        stats = build_stats(ledger, "all", config=copy.deepcopy(DEFAULT_CONFIG), now=NOW)
        assert stats["reworks"]["tripwire"]["runs"] == 1

    result = show(RUN_ID, data_dir=data_dir)
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert (f"coordinator_reworks: {count}" in lines) == bool(requests)
    assert any(line.startswith("next: reworked 2 times with feedback:") for line in lines) == (
        rethink and pending == "merge"
    )


@pytest.mark.parametrize("status", ["awaiting_approval", "failed"])
def test_show_rework_notes_in_ledger_order(ledger, data_dir, tmp_path, status):
    seed(ledger, data_dir, tmp_path / "project", status=status)
    requests = [
        {
            "round": n,
            "note": f"café {n}\n\n  [bold]literal[/bold] 終わり {n}",
            "findings": [],
            "iterations_before": n,
            "iteration_allowance": 2,
            "extra_minutes": 20.0,
        }
        for n in (1, 2)
    ]
    for request in requests:
        ledger.append_event(RUN_ID, "helmraiser", "rework_requested", request)

    result = show(RUN_ID, "--json", data_dir=data_dir)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["reworks"] == requests

    result = show(RUN_ID, data_dir=data_dir)
    assert result.exit_code == 0, result.output
    expected = (
        "rework_rounds: 2\n"
        "coordinator_reworks: 2\n"
        "  round 1 note:\n"
        "café 1\n\n  [bold]literal[/bold] 終わり 1\n"
        "  round 2 note:\n"
        "café 2\n\n  [bold]literal[/bold] 終わり 2\n"
    )
    assert expected in result.output


def test_a_running_run_counts_its_current_segment_of_minutes(
    monkeypatch: pytest.MonkeyPatch, ledger: Ledger, data_dir: Path, tmp_path: Path
):
    monkeypatch.setattr(monitor.time, "time", lambda: NOW)
    seed(ledger, data_dir, tmp_path / "project", status="running", stage="implement")
    event(ledger, RUN_ID, NOW - 3000, "run_start", {})
    event(
        ledger, RUN_ID, NOW - 2400, "run_end", {"status": "awaiting_approval", "active_minutes": 10}
    )
    event(ledger, RUN_ID, NOW - 1200, "run_resume", {"from": "plan"})

    minutes = json.loads(show(RUN_ID, "--json", data_dir=data_dir).output)["limits"]["minutes"]

    assert minutes == {"used": 30.0, "limit": 90.0}  # 10 completed + 20 since the resume


def test_a_parked_or_ended_run_does_not_count_time_since_its_last_event(
    monkeypatch: pytest.MonkeyPatch, ledger: Ledger, data_dir: Path, tmp_path: Path
):
    monkeypatch.setattr(monitor.time, "time", lambda: NOW)
    seed(ledger, data_dir, tmp_path / "project", status="awaiting_approval")
    event(ledger, RUN_ID, NOW - 3000, "run_start", {})
    event(
        ledger, RUN_ID, NOW - 2400, "run_end", {"status": "awaiting_approval", "active_minutes": 10}
    )

    minutes = json.loads(show(RUN_ID, "--json", data_dir=data_dir).output)["limits"]["minutes"]

    assert minutes["used"] == 10.0


def test_pending_approval_and_landed_outside_are_reported(
    ledger: Ledger, data_dir: Path, tmp_path: Path
):
    seed(ledger, data_dir, tmp_path / "project", status="awaiting_approval")
    ledger.record_approval(RUN_ID, "plan", "pending")
    sha = "c" * 40
    ledger.append_event(RUN_ID, "helmraiser", "landed_outside", {"commit": sha, "note": "by hand"})

    payload = json.loads(show(RUN_ID, "--json", data_dir=data_dir).output)

    assert payload["pending_approval"] == "plan"
    assert payload["landed_outside"] == {"commit": sha, "note": "by hand"}
    text = show(RUN_ID, data_dir=data_dir).output.splitlines()
    assert "pending_approval: plan" in text
    assert f"landed_outside: {sha} by hand" in text


def test_a_run_without_a_pending_approval_reports_none_not_merge(
    ledger: Ledger, data_dir: Path, tmp_path: Path
):
    seed(ledger, data_dir, tmp_path / "project", status="landed")

    assert json.loads(show(RUN_ID, "--json", data_dir=data_dir).output)["pending_approval"] is None


def test_the_latest_review_verdict_and_findings_are_reported(
    ledger: Ledger, data_dir: Path, tmp_path: Path
):
    seed(ledger, data_dir, tmp_path / "project", status="awaiting_approval")
    finding = {"severity": "minor", "note": "help line misaligned"}
    ledger.append_event(RUN_ID, "helmraiser", "review_verdict", {"verdict": "fail", "findings": []})
    ledger.append_event(
        RUN_ID,
        "helmraiser",
        "review_verdict",
        {"verdict": "concerns", "findings": [finding], "evidence_checks": []},
    )

    review = json.loads(show(RUN_ID, "--json", data_dir=data_dir).output)["review"]

    assert review == {"verdict": "concerns", "findings": [finding]}


@pytest.mark.parametrize("case", ["noted", "historical", "never"])
def test_show_severe_note_reports_latest_qualifying_approval(ledger, data_dir, tmp_path, case):
    seed(
        ledger,
        data_dir,
        tmp_path / "project",
        status="awaiting_approval" if case == "noted" else "landed",
    )

    def approved_at(ts, note=None):
        approval_id = ledger.record_approval(RUN_ID, "merge", "approved", note)
        with ledger._write() as conn:
            conn.execute("UPDATE approvals SET decided_at=? WHERE id=?", (ts, approval_id))

    approved_at(NOW - 4000)  # The later severe review cannot affect this decision.
    finding = {"severity": "severe", "note": "double charge"}
    event(
        ledger, RUN_ID, NOW - 3800, "review_verdict", {"verdict": "concerns", "findings": [finding]}
    )
    if case != "never":
        approved_at(NOW - 3700)
    if case == "noted":
        note = "  The charge is idempotent.\n\tReplay is covered.  "
        event(
            ledger,
            RUN_ID,
            NOW - 3650,
            "review_verdict",
            {"verdict": "uncertain", "findings": [finding, finding]},
        )
        approved_at(NOW - 3600, note)
        event(ledger, RUN_ID, NOW - 3500, "review_verdict", {"verdict": "pass", "findings": []})
        approved_at(NOW - 3400, "after a clean review")
        ledger.record_approval(RUN_ID, "merge", "pending")

    result = show(RUN_ID, "--json", data_dir=data_dir)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    human = show(RUN_ID, data_dir=data_dir)
    assert human.exit_code == 0, human.output
    lines = human.output.splitlines()
    if case == "noted":
        assert payload["review"] == {"verdict": "pass", "findings": []}
        assert payload["approved_over_severe"] == {
            "severe": 2,
            "note": note,
            "at": "2027-01-15T07:00:00+00:00",
        }
        assert lines[lines.index("pending_approval: merge") + 1] == (
            "approved_over_severe: 2 severe finding(s), note: The charge is idempotent. Replay is covered."
        )
    elif case == "historical":
        assert payload["approved_over_severe"] == {
            "severe": 1,
            "note": None,
            "at": "2027-01-15T06:58:20+00:00",
        }
        assert "approved_over_severe: 1 severe finding(s), no note" in lines
    else:
        assert payload["approved_over_severe"] is None
        assert not any(line.startswith("approved_over_severe:") for line in lines)
