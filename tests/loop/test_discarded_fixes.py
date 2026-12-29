"""Discarded review work is inspectable without becoming the governed result."""

import json
import os
import shlex
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from helmraiser.cli import app, clean_commands, commands
from helmraiser.loop import runner as run_module
from helmraiser.loop.cleanup import clean_discarded_fixes
from helmraiser.loop.discarded_fixes import FixSaveError
from helmraiser.loop.experiments import RunArm, RunPair
from helmraiser.task.project import worktree_manager
from tests.loop.test_cleanup import seed_run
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


@pytest.mark.parametrize("blinded", [False, True])
async def test_failed_committed_fix_survives_rollback_and_worktree_removal(
    make_task, make_run, ledger, blinded
):
    task = make_task(VERIFY, max_iterations=2)
    options = {}
    if blinded:
        experiment = ledger.start_experiment("compare", {"A": {}, "B": {}}, quota_brake=0.85)
        options = {"arm": RunArm("A"), "pair": RunPair(experiment, RunArm("B"))}
    run, _ = make_run(
        task, adapter_for(PiScript(files=[("broken.txt", "attempt")], commit=True)), **options
    )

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
    summary = run.rundir.summary_md.read_text()
    if blinded:
        assert ledger.pair_for_run(run.run_id)["pick"] is None
        assert ref not in summary and "discarded fix:" not in summary
        assert "git diff <reviewed commit> <ref>" not in summary
    else:
        assert (
            f"discarded fix: round 1, verify_exhausted (failed: full-suite); kept at {ref}"
            in summary
        )
    worktree_manager(task.project).remove(task.id, run.run_id)
    assert not run.worktree.exists()
    assert _git(task.project, "show", f"{ref}:broken.txt") == "attempt"


@pytest.mark.parametrize("hooks_kind", ["none", "files", "config"])
async def test_cost_stop_keeps_pending_work_without_hooks_or_placeholders(
    make_task, make_run, ledger, config, tmp_path, hooks_kind
):
    config["run_cost_ceiling_usd"] = 1.0
    task = make_task(VERIFY)
    (task.project / ".mcp.json").write_text("{}\n")
    _git(task.project, "add", ".mcp.json")
    _git(task.project, "commit", "-qm", "Track a file with a placeholder name")
    hooks = tmp_path / "hooks"
    sentinel = tmp_path / "hook-ran"
    quoted_sentinel = shlex.quote(str(sentinel))

    def set_up_review(cwd):
        exclude = _git(cwd, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude")
        with open(exclude, "a", encoding="utf-8") as f:
            f.write("\nignored.txt\n")
        # The existing reset also updates HEAD; reject only a snapshot ref in that hook.
        guard_ref = f'grep -q "{FIXES}/" || exit 0\n'
        if hooks_kind == "files":
            hooks.mkdir()
            for name, guard in (("pre-commit", ""), ("reference-transaction", guard_ref)):
                hook = hooks / name
                hook.write_text(f"#!/bin/sh\n{guard}touch {quoted_sentinel}\nexit 1\n")
                hook.chmod(0o755)
            _git(cwd, "config", "core.hooksPath", str(hooks))
        elif hooks_kind == "config":
            # Older Git ignores these config hooks. On Git 2.56+ they are active even
            # with core.hooksPath disabled. Let reset write the live index normally.
            index = _git(cwd, "rev-parse", "--path-format=absolute", "--git-path", "index")
            guard_index = f'[ -n "$GIT_INDEX_FILE" ] && [ "$GIT_INDEX_FILE" != {shlex.quote(index)} ] || exit 0\n'
            for name, event, guard in (
                ("test-ref", "reference-transaction", guard_ref),
                ("test-index", "post-index-change", guard_index),
            ):
                hook = tmp_path / name
                hook.write_text(f"#!/bin/sh\n{guard}touch {quoted_sentinel}\nexit 1\n")
                hook.chmod(0o755)
                _git(cwd, "config", f"hook.{name}.event", event)
                _git(cwd, "config", f"hook.{name}.command", shlex.quote(str(hook)))

    def inspect_pending_work(cwd):
        (cwd / ".zshrc").symlink_to("done.txt")

    fix = paid(
        1.25,
        files=[
            ("done.txt", "changed"),
            ("new.txt", "untracked"),
            ("ignored.txt", "ignored"),
            (".gitconfig", ""),
            (".mcp.json", ""),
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
        ".mcp.json",
        ".profile",
        ".zshrc",
        "README.md",
        "done.txt",
        "new.txt",
    ]
    assert _git(task.project, "show", f"{ref}:done.txt") == "changed"
    assert _git(task.project, "show", f"{ref}:new.txt") == "untracked"
    assert _git(task.project, "cat-file", "-s", f"{ref}:.mcp.json") == "0"
    assert (run.worktree / ".mcp.json").read_text() == "{}\n"
    assert not sentinel.exists()

    if hooks_kind == "config":
        ledger.update_run(run.run_id, status="landed", ended_at=0)
        (removed,) = clean_discarded_fixes(ledger, config=config, now=20 * 86400)
        assert removed["refs"] == [{"ref": ref, "action": "removed", "detail": None}]
        assert _git(task.project, "for-each-ref", ref) == ""
        assert not sentinel.exists()


async def test_cost_stop_keeps_same_size_edit_racy_with_live_index(
    make_task, make_run, ledger, config
):
    config["run_cost_ceiling_usd"] = 1.0
    task = make_task(VERIFY)
    stamp = 1_600_000_000_000_000_000

    def set_cached_file_time(cwd):
        _git(cwd, "config", "core.trustctime", "false")
        os.utime(cwd / "done.txt", ns=(stamp, stamp))

    def match_file_and_index_times(cwd):
        os.utime(cwd / "done.txt", ns=(stamp, stamp))
        index = _git(cwd, "rev-parse", "--path-format=absolute", "--git-path", "index")
        os.utime(index, ns=(stamp, stamp))

    adapter = adapter_for(
        paid(1.25, files=[("done.txt", "changed!\n")], action=match_file_and_index_times)
    )
    adapter.scripts["implement"][0].action = set_cached_file_time
    run, _ = make_run(task, adapter)

    outcome = await run.run()

    initial, _ = ledger.iterations(run.run_id)
    assert_restored(run, outcome, ledger, initial["commit_sha"])
    (event,) = abandoned_events(ledger, run.run_id)
    saved = event["payload"]
    assert saved["reason"] == "budget:cost" and "save_error" not in saved
    assert _git(task.project, "show", f"{saved['ref']}:done.txt") == "changed!"


@pytest.mark.parametrize("verify_artifact", [False, True])
async def test_unchanged_round_has_no_ref(make_task, make_run, ledger, verify_artifact):
    verify = [("full-suite", "echo report > report.tmp")] if verify_artifact else VERIFY
    task = make_task(verify, max_iterations=2)

    def check_inherited_work(cwd):
        if verify_artifact:
            assert (cwd / "report.tmp").read_text() == "report\n"

    run, _ = make_run(task, adapter_for(PiScript(action=check_inherited_work)))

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


async def test_stage_timeout_does_not_lock_the_index_needed_for_rollback(
    make_task, make_run, ledger, monkeypatch
):
    task = make_task(
        [("full-suite", "if test -f broken.txt; then echo output > fix-output.tmp; exit 1; fi")],
        max_iterations=2,
    )
    fix = PiScript(files=[("broken.txt", "attempt")], commit=True)
    run, _ = make_run(task, adapter_for(fix))
    git = run._git
    lock_paths = []

    def time_out_staging(*args, **kwargs):
        if "add" in args and "--" in args:
            # Model Git being killed after it locks whichever index this add is using.
            live_index = _git(
                run.worktree, "rev-parse", "--path-format=absolute", "--git-path", "index"
            )
            index = (kwargs.get("env_overrides") or {}).get("GIT_INDEX_FILE", live_index)
            lock = Path(f"{index}.lock")
            lock.touch()
            lock_paths.append(lock)
            raise subprocess.TimeoutExpired(["git", *args], 60)
        return git(*args, **kwargs)

    monkeypatch.setattr(run, "_git", time_out_staging)
    outcome = await run.run()

    initial, failed_fix = ledger.iterations(run.run_id)
    assert failed_fix["commit_sha"] != initial["commit_sha"] and not failed_fix["verify_passed"]
    assert_restored(run, outcome, ledger, initial["commit_sha"])
    (lock,) = lock_paths
    assert not lock.parent.exists(), "the timed-out staging index and its lock must be removed"
    (event,) = abandoned_events(ledger, run.run_id)
    assert event["payload"] == {
        "round": 1,
        "reason": "verify_exhausted",
        "ref": None,
        "commit": None,
        "failed_steps": ["full-suite"],
        "save_error": "git add timed out",
    }


async def test_failed_reset_does_not_offer_the_discarded_fix_for_approval(
    make_task, make_run, ledger
):
    task = make_task(
        [
            (
                "full-suite",
                'if test -f broken.txt; then touch "$(git rev-parse --git-path index).lock"; exit 1; fi',
            )
        ],
        max_iterations=2,
    )
    fix = PiScript(files=[("broken.txt", "attempt")], commit=True)
    run, _ = make_run(task, adapter_for(fix))

    outcome = await run.run()

    initial, failed_fix = ledger.iterations(run.run_id)
    assert failed_fix["commit_sha"] != initial["commit_sha"] and not failed_fix["verify_passed"]
    assert _git(run.worktree, "rev-parse", "HEAD") == failed_fix["commit_sha"]
    assert outcome.status == "failed" and outcome.failure_reason.startswith(
        "review_round_reset_failed:"
    )
    assert ledger.pending_approval(run.run_id) is None
    (event,) = abandoned_events(ledger, run.run_id)
    saved = event["payload"]
    ref = saved["ref"]
    assert saved["reason"] == "verify_exhausted" and saved["failed_steps"] == ["full-suite"]
    assert _git(task.project, "rev-parse", ref) == saved["commit"]
    assert _git(task.project, "show", f"{ref}:broken.txt") == "attempt"
    assert json.loads(show(run, "--json"))["discarded_fixes"] == [fix_entry(event, **saved)]
    assert f"kept at {ref}" in run.rundir.summary_md.read_text()


@pytest.mark.parametrize("baseline_fails", [False, True])
async def test_cost_stop_keeps_edits_to_inherited_untracked_file(
    make_task, make_run, ledger, config, monkeypatch, baseline_fails
):
    config["run_cost_ceiling_usd"] = 1.0
    task = make_task([("full-suite", "echo before > report.tmp")])
    if baseline_fails:

        def fail_baseline(*args):
            raise FixSaveError("git add timed out")

        monkeypatch.setattr(run_module, "review_fix_tree", fail_baseline)
    run, _ = make_run(task, adapter_for(paid(1.25, files=[("report.tmp", "edited\n")])))

    outcome = await run.run()

    initial, stopped = ledger.iterations(run.run_id)
    assert stopped["commit_sha"] is None
    assert_restored(run, outcome, ledger, initial["commit_sha"])
    (event,) = abandoned_events(ledger, run.run_id)
    assert event["payload"]["reason"] == "budget:cost"
    assert "save_error" not in event["payload"]
    ref = event["payload"]["ref"]
    assert _git(task.project, "show", f"{ref}:report.tmp") == "edited"
    message = _git(task.project, "log", "-1", "--format=%B", ref)
    assert ("may include changes that predate the round" in message) is baseline_fails


@pytest.mark.parametrize("unexpected", [False, True])
async def test_save_failure_is_recorded_and_still_restores_reviewed_work(
    make_task, make_run, ledger, monkeypatch, unexpected
):
    task = make_task(VERIFY, max_iterations=2)

    def block_snapshot_creation(cwd):
        _git(cwd, "update-ref", f"{FIXES}/{run.run_id}", "HEAD")

    if unexpected:

        def fail_unexpectedly(*args):
            raise RuntimeError("private exception text")

        monkeypatch.setattr(run_module, "save_discarded_fix", fail_unexpectedly)
    fix = PiScript(files=[("broken.txt", "attempt")], commit=True)
    review_action = None if unexpected else block_snapshot_creation
    run, _ = make_run(task, adapter_for(fix, review_action=review_action))

    outcome = await run.run()

    initial, _ = ledger.iterations(run.run_id)
    assert_restored(run, outcome, ledger, initial["commit_sha"])
    (event,) = abandoned_events(ledger, run.run_id)
    saved = event["payload"]
    assert saved["reason"] == "verify_exhausted" and saved["round"] == 1
    assert saved["ref"] is None and saved["commit"] is None
    assert saved["failed_steps"] == ["full-suite"]
    assert saved["save_error"] == (
        "snapshot failed (RuntimeError)" if unexpected else "git update-ref exited with status 128"
    )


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


async def test_clean_expires_only_old_ended_run_refs(
    make_task, make_run, ledger, config, tmp_path, git_init, monkeypatch
):
    now = 1_800_000_000.0
    cutoff = now - 7 * 86400
    monkeypatch.setattr(clean_commands, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(commands, "load_config", lambda: config)
    rows = {}
    eligible = {}
    for i, (status, ended_at) in enumerate(
        [
            ("landed", cutoff - 1),
            ("failed", cutoff - 1),
            ("aborted", cutoff - 1),
            ("failed", cutoff),
            ("aborted", None),
            ("awaiting_approval", cutoff - 1),
        ]
    ):
        task = make_task(VERIFY, task_id=f"cleanup-{i}", max_iterations=2)
        run, _ = make_run(
            task, adapter_for(PiScript(files=[("broken.txt", "attempt")], commit=True))
        )
        outcome = await run.run()
        assert outcome.pending_approval == "merge"
        (event,) = abandoned_events(ledger, run.run_id)
        ref = event["payload"]["ref"]
        if i == 0:
            worktree_manager(task.project).remove(task.id, run.run_id)
            assert not run.worktree.exists()
        ledger.update_run(run.run_id, status=status, ended_at=ended_at)
        rows[ref] = (run, outcome.branch_name, outcome.head_commit)
        if i < 3:
            eligible[run.run_id] = ref

    project = task.project
    other = tmp_path / "other"
    other.mkdir()
    git_init(other)
    outside_run = seed_run(ledger, other, ended=cutoff - 1)
    outside_ref = f"{FIXES}/{outside_run['run_id']}/snapshot"
    _git(other, "update-ref", outside_ref, "HEAD")
    copy = next(iter(eligible.values()))
    _git(other, "update-ref", copy, "HEAD")
    unknown = f"{FIXES}/{uuid4()}/snapshot"
    unrelated = f"refs/helmraiser/other/{next(iter(eligible))}/snapshot"
    nested = f"{FIXES}/{next(iter(eligible))}/unexpected/nested"
    alias = f"{FIXES}/{next(iter(eligible))}/symref"
    for ref in (unknown, unrelated, nested):
        _git(project, "update-ref", ref, "HEAD")
    _git(project, "symbolic-ref", alias, unknown)
    # A second valid ref for an old run needs no corresponding event.
    older = f"{FIXES}/{next(iter(eligible))}/another"
    _git(project, "update-ref", older, "HEAD")

    def clean(*args):
        result = CliRunner().invoke(app, ["clean", "--data-dir", str(ledger.db_path.parent), *args])
        assert result.exit_code == 0, result.output
        return result.stdout

    def refs(repo):
        return set(_git(repo, "for-each-ref", "--format=%(refname)").splitlines())

    def expected(action):
        return [
            {
                "project": str(project),
                "run_id": run_id,
                "refs": [
                    {"ref": name, "action": action, "detail": None}
                    for name in sorted([ref, older] if ref == copy else [ref])
                ],
            }
            for run_id, ref in sorted(eligible.items())
        ]

    before, other_before = refs(project), refs(other)
    config["cleanup"] = {"failed_after_days": None}
    assert json.loads(clean("--json")) == {"dry_run": False, "runs": [], "discarded_fixes": []}
    assert refs(project) == before and refs(other) == other_before
    config.pop("cleanup")

    scope = ("--project", str(project))
    dry_run = json.loads(clean(*scope, "--dry-run", "--json"))
    assert dry_run["discarded_fixes"] == expected("would_remove")
    assert refs(project) == before and refs(other) == other_before
    text = clean(*scope, "--dry-run")
    for run_id, ref in eligible.items():
        assert f"would_remove {project} {run_id} {ref}" in text
    assert text.endswith("0 removed, 2 would remove, 0 kept\n")

    removed = json.loads(clean(*scope, "--json"))
    assert removed["discarded_fixes"] == expected("removed")
    assert refs(project) == before - (set(eligible.values()) | {older})
    assert refs(other) == other_before
    for ref, (run, branch, head) in rows.items():
        assert _git(project, "rev-parse", f"refs/heads/{branch}") == head
        # History reports the recorded ref even after cleanup.
        assert json.loads(show(run, "--json"))["discarded_fixes"][0]["ref"] == ref

    outside = json.loads(clean("--json"))
    assert outside["discarded_fixes"] == [
        {
            "project": str(other),
            "run_id": outside_run["run_id"],
            "refs": [{"ref": outside_ref, "action": "removed", "detail": None}],
        }
    ]
    assert refs(other) == other_before - {outside_ref}
    assert json.loads(clean("--json")) == {"dry_run": False, "runs": [], "discarded_fixes": []}
