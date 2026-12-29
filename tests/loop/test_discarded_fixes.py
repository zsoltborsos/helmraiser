"""Discarded review work is inspectable without becoming the governed result."""

import pytest

from helmraiser.task.project import worktree_manager
from tests.loop.test_cost_ceiling import paid
from tests.loop.test_evidence_review_merge import _git, verdict_text
from tests.loop.test_review_feedback import SEVERE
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
    assert saved["save_error"] == "git update-ref exited with status 128"
