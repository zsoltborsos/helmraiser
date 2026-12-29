"""Discarded review work is inspectable without becoming the governed result."""

import json
from datetime import UTC, datetime

import pytest
from typer.testing import CliRunner

from helmraiser.cli import app
from helmraiser.task.project import worktree_manager
from tests.loop.test_cost_ceiling import paid
from tests.loop.test_evidence_review_merge import _git, verdict_text
from tests.loop.test_review_feedback import SEVERE
from tests.loop.test_rework import hand_back_rework, resume_rework
from tests.mocks.scripted_pi_adapter import PiScript, ScriptedPiAdapter

FIXES = "refs/helmraiser/fixes"
REVIEW = verdict_text("concerns", SEVERE)
VERIFY = [("full-suite", "test ! -f broken.txt")]


def adapter_for(*fixes, review_action=None):
    return ScriptedPiAdapter(
        {
            "implement": [PiScript(files=[("done.txt", "reviewed\n")]), *fixes],
            "review": PiScript(final_text=REVIEW, action=review_action),
        }
    )


def abandoned_events(ledger, run_id):
    return ledger.events(run_id, types=("review_round_abandoned",))


def show(run, *args):
    result = CliRunner().invoke(app, ["show", run.run_id, "--data-dir", str(run.data_dir), *args])
    assert result.exit_code == 0, result.output
    return result.output


def fix_entry(event, **fields):
    return {
        "round": None,
        "reason": event["payload"]["reason"],
        "failed_steps": [],
        "ref": None,
        "commit": None,
        "save_error": None,
        "at": datetime.fromtimestamp(event["ts"], UTC).isoformat(),
        **fields,
    }


def assert_restored(run, outcome, ledger, reviewed):
    row = ledger.get_run(run.run_id)
    assert (outcome.status, outcome.pending_approval) == ("awaiting_approval", "merge")
    assert outcome.head_commit == row["head_commit"] == reviewed
    assert _git(run.worktree, "rev-parse", "HEAD") == reviewed
    assert _git(run.task.project, "rev-parse", f"refs/heads/{outcome.branch_name}") == reviewed
    assert _git(run.worktree, "status", "--porcelain") == ""
    assert (run.worktree / "done.txt").read_text() == "reviewed\n"
    assert outcome.verdict["verdict"] == row["verdict"] == "concerns"
    assert outcome.verdict["findings"] == SEVERE and run.rundir.review_md.read_text() == REVIEW
    assert [(r["name"], r["passed"]) for r in outcome.verify_results] == [("full-suite", True)]


async def test_failed_committed_fix_survives_rollback_and_worktree_removal(
    make_task, make_run, ledger
):
    task = make_task(VERIFY, max_iterations=2)
    run, _ = make_run(task, adapter_for(PiScript(files=[("broken.txt", "attempt")], commit=True)))

    outcome = await run.run()

    initial, fix = ledger.iterations(run.run_id)
    assert_restored(run, outcome, ledger, initial["commit_sha"])
    assert not fix["verify_passed"] and fix["commit_sha"] != initial["commit_sha"]
    (event,) = abandoned_events(ledger, run.run_id)
    saved = event["payload"]
    assert saved["round"] == 1 and saved["reason"] == "verify_exhausted"
    assert saved["failed_steps"] == ["full-suite"]
    assert "save_error" not in saved
    ref = saved["ref"]
    assert ref.startswith(f"{FIXES}/{run.run_id}/round-1-")
    assert _git(task.project, "rev-parse", ref) == saved["commit"]
    assert _git(task.project, "rev-parse", f"{ref}^") == fix["commit_sha"]
    assert f"Reviewed-commit: {initial['commit_sha']}" in _git(
        task.project, "log", "-1", "--format=%B", ref
    )
    assert _git(task.project, "show", f"{ref}:broken.txt") == "attempt"
    worktree_manager(task.project).remove(task.id, run.run_id)
    assert not run.worktree.exists()
    assert _git(task.project, "show", f"{ref}:broken.txt") == "attempt"


@pytest.mark.parametrize("failing_hook", [False, True])
async def test_cost_stop_keeps_pending_work_without_hooks_or_placeholders(
    make_task, make_run, ledger, config, tmp_path, failing_hook
):
    config["run_cost_ceiling_usd"] = 1.0
    task = make_task(VERIFY)
    hooks = tmp_path / "hooks"
    sentinel = tmp_path / "hook-ran"

    def set_up_review(cwd):
        exclude = _git(cwd, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude")
        with open(exclude, "a", encoding="utf-8") as f:
            f.write("\nignored.txt\n")
        if failing_hook:
            hooks.mkdir()
            for name in ("pre-commit", "reference-transaction"):
                hook = hooks / name
                # The existing reset also updates HEAD; reject only a snapshot ref in that hook.
                guard = (
                    'grep -q "refs/helmraiser/fixes/" || exit 0\n' if name != "pre-commit" else ""
                )
                hook.write_text(f'#!/bin/sh\n{guard}touch "{sentinel}"\nexit 1\n')
                hook.chmod(0o755)
            _git(cwd, "config", "core.hooksPath", str(hooks))

    def inspect_pending_work(cwd):
        (cwd / ".zshrc").symlink_to("done.txt")

    fix = paid(
        1.25,
        files=[
            ("done.txt", "changed"),
            ("new.txt", "untracked"),
            ("ignored.txt", "ignored"),
            (".gitconfig", ""),
            (".profile", "not a placeholder"),
        ],
        action=inspect_pending_work,
    )
    run, _ = make_run(task, adapter_for(fix, review_action=set_up_review))

    outcome = await run.run()

    initial, stopped = ledger.iterations(run.run_id)
    assert not stopped["verify_results"]
    assert_restored(run, outcome, ledger, initial["commit_sha"])
    (event,) = abandoned_events(ledger, run.run_id)
    saved = event["payload"]
    assert saved["reason"] == "budget:cost" and "save_error" not in saved
    assert saved["failed_steps"] == []
    ref = saved["ref"]
    assert _git(task.project, "rev-parse", f"{ref}^") == initial["commit_sha"]
    assert _git(task.project, "ls-tree", "--name-only", ref).splitlines() == [
        ".profile",
        ".zshrc",
        "README.md",
        "done.txt",
        "new.txt",
    ]
    assert _git(task.project, "show", f"{ref}:done.txt") == "changed"
    assert _git(task.project, "show", f"{ref}:new.txt") == "untracked"
    assert not sentinel.exists()


async def test_unchanged_round_has_no_ref(make_task, make_run, ledger):
    task = make_task(VERIFY, max_iterations=2)
    run, _ = make_run(task, adapter_for(PiScript()))

    outcome = await run.run()

    assert outcome.pending_approval == "merge" and outcome.review_rounds == 1
    (event,) = abandoned_events(ledger, run.run_id)
    assert event["payload"] == {
        "round": 1,
        "reason": "verify_exhausted",
        "failed_steps": [],
        "ref": None,
        "commit": None,
    }
    assert _git(task.project, "for-each-ref", FIXES) == ""


async def test_save_failure_is_recorded_and_still_restores_reviewed_work(
    make_task, make_run, ledger
):
    task = make_task(VERIFY, max_iterations=2)

    def block_snapshot_creation(cwd):
        _git(cwd, "update-ref", f"{FIXES}/{run.run_id}", "HEAD")

    fix = PiScript(files=[("broken.txt", "attempt")], commit=True)
    run, _ = make_run(task, adapter_for(fix, review_action=block_snapshot_creation))

    outcome = await run.run()

    initial, _ = ledger.iterations(run.run_id)
    assert_restored(run, outcome, ledger, initial["commit_sha"])
    (event,) = abandoned_events(ledger, run.run_id)
    saved = event["payload"]
    assert saved["reason"] == "verify_exhausted" and saved["round"] == 1
    assert saved["ref"] is None and saved["commit"] is None
    assert saved["failed_steps"] == ["full-suite"]
    assert saved["save_error"] == "git update-ref exited with status 128"


async def test_cost_stop_keeps_failed_step_names_from_previous_verify(
    make_task, make_run, ledger, config
):
    config["run_cost_ceiling_usd"] = 1.0
    task = make_task(VERIFY + [("success", "true"), ("other-suite", "test ! -f broken.txt")])
    adapter = adapter_for(
        PiScript(files=[("broken.txt", "failed verify")]),
        paid(1.25, files=[("broken.txt", "stopped before verify")]),
    )
    run, _ = make_run(task, adapter)

    outcome = await run.run()

    assert outcome.pending_approval == "merge"
    initial, tried, stopped = ledger.iterations(run.run_id)
    assert initial["verify_passed"] and not tried["verify_passed"] and not stopped["verify_results"]
    (event,) = abandoned_events(ledger, run.run_id)
    assert event["payload"]["reason"] == "budget:cost"
    assert event["payload"]["failed_steps"] == ["full-suite", "other-suite"]
    ref = event["payload"]["ref"]
    assert _git(task.project, "show", f"{ref}:broken.txt") == "stopped before verify"


async def test_rework_without_an_iteration_left_records_skip(
    make_task, make_run, ledger, config, data_dir
):
    task = make_task(VERIFY, max_iterations=1, fallback=False)
    initial = adapter_for()
    initial.scripts["review"] = PiScript(final_text=verdict_text("pass"))
    run, _ = make_run(task, initial)
    assert (await run.run()).pending_approval == "merge"
    hand_back_rework(ledger, run.run_id, task)
    adapter = adapter_for()
    adapter.scripts["implement"] = PiScript(files=[("done.txt", "after rework")])

    outcome = await resume_rework(run.run_id, adapter, config, ledger, data_dir).run()

    assert outcome.pending_approval == "merge" and outcome.review_rounds == 0
    assert outcome.verdict["verdict"] == "concerns"
    assert len(adapter.calls_for("implement")) == len(adapter.calls_for("review")) == 1
    (event,) = ledger.events(
        run.run_id, types=("review_feedback", "review_round_abandoned", "review_round_skipped")
    )
    assert event["stage"] == "implement" and event["type"] == "review_round_skipped"
    assert event["payload"] == {"reason": "no iterations left"}
    assert _git(task.project, "for-each-ref", FIXES) == ""
    assert json.loads(show(run, "--json"))["discarded_fixes"] == [fix_entry(event)]
    for text in (show(run), run.rundir.summary_md.read_text()):
        assert "discarded fix: skipped, no iterations left" in text.split("\n### ", 1)[0]
        assert "git diff <reviewed commit> <ref>" not in text


async def test_rework_keeps_both_refs_but_shows_only_its_own_fix(
    make_task, make_run, ledger, config, data_dir
):
    task = make_task(VERIFY, max_iterations=2, fallback=False)
    run, _ = make_run(task, adapter_for(PiScript(files=[("broken.txt", "first fix")], commit=True)))
    assert (await run.run()).pending_approval == "merge"
    (first,) = abandoned_events(ledger, run.run_id)
    first_ref = first["payload"]["ref"]
    assert json.loads(show(run, "--json"))["discarded_fixes"] == [
        fix_entry(first, **first["payload"])
    ]

    hand_back_rework(ledger, run.run_id, task)
    adapter = adapter_for(PiScript(files=[("broken.txt", "later fix")], commit=True))
    adapter.scripts["implement"][0] = PiScript(files=[("done.txt", "reworked")])
    outcome = await resume_rework(run.run_id, adapter, config, ledger, data_dir).run()

    assert outcome.pending_approval == "merge" and outcome.review_rounds == 1
    assert first_ref not in adapter.calls_for("implement")[0].prompt
    _, later = abandoned_events(ledger, run.run_id)
    later_ref = later["payload"]["ref"]
    assert first["payload"]["round"] == later["payload"]["round"] == 1
    assert later_ref != first_ref
    assert _git(task.project, "show", f"{first_ref}:broken.txt") == "first fix"
    assert _git(task.project, "show", f"{later_ref}:broken.txt") == "later fix"
    assert json.loads(show(run, "--json"))["discarded_fixes"] == [
        fix_entry(later, **later["payload"])
    ]
    for text in (show(run), run.rundir.summary_md.read_text()):
        header = text.split("\n### ", 1)[0]
        assert (
            f"discarded fix: round 1, verify_exhausted (failed: full-suite); kept at {later_ref}"
            in header
        )
        assert first_ref not in text
        assert header.count("git diff <reviewed commit> <ref>") == 1
