"""Worker-led rebase reworks exercise real Git and scripted model sessions."""

import subprocess
from pathlib import Path

import pytest

from helmraiser.loop.prompts import REBASE_NOTE
from helmraiser.task.project import worktree_manager
from tests.loop.test_evidence_review_merge import _git
from tests.loop.test_rework import hand_back_rework, resume_rework
from tests.loop.test_rework_rebase import (
    move_base,
    park_run,
    rebase_and_resolve,
    rework_adapter,
    start_rebase,
)
from tests.mocks.scripted_pi_adapter import PiScript


def move_base_cleanly(project):
    (project / "upstream.txt").write_text("landed meanwhile\n")
    _git(project, "add", "upstream.txt")
    _git(project, "commit", "-m", "move base")
    return _git(project, "rev-parse", "HEAD")


async def test_mechanical_rebase_skips_the_implement_session(
    make_task, make_run, ledger, data_dir, config
):
    task, run_id, parked = await park_run(make_task, make_run)
    moved = move_base_cleanly(task.project)
    base = ledger.get_run(run_id)["base_branch"]
    hand_back_rework(ledger, run_id, task, note=REBASE_NOTE, rebase=True, mechanical=True)
    adapter = rework_adapter(PiScript())
    outcome = await resume_rework(run_id, adapter, config, ledger, data_dir).run()

    assert adapter.calls_for("implement") == []
    (review,) = adapter.calls_for("review")
    assert REBASE_NOTE in review.prompt.split("## Owner's rework requests", 1)[1]
    assert outcome.status == "awaiting_approval", outcome.failure_reason
    assert outcome.pending_approval == "merge"
    assert ledger.pending_approval(run_id)["kind"] == "merge"
    assert outcome.verify_results and all(r["passed"] for r in outcome.verify_results)
    assert outcome.evidence_results and all(r["ok"] for r in outcome.evidence_results)
    assert outcome.iterations == parked.iterations
    assert outcome.base_commit == ledger.get_run(run_id)["base_commit"] == moved
    manager = worktree_manager(task.project)
    assert manager.metadata(run_id)["base_commit"] == moved
    _git(task.project, "merge-base", "--is-ancestor", moved, outcome.branch_name)
    (rebased,) = ledger.events(run_id, types=("rebased",))
    assert rebased["payload"] == {
        "base_branch": base,
        "base_commit": moved,
        "previous": parked.base_commit,
        "mechanical": True,
    }
    assert ledger.events(run_id, types=("rebase_mechanical_fallback",)) == []
    manager.finalize_local(task.id, run_id)
    assert (task.project / "done.txt").read_text() == "task version\n"


async def test_mechanical_rebase_conflict_falls_back_to_implement(
    make_task, make_run, ledger, data_dir, config
):
    task, run_id, parked = await park_run(make_task, make_run)
    move_base(task.project)
    base = ledger.get_run(run_id)["base_branch"]
    hand_back_rework(ledger, run_id, task, note=REBASE_NOTE, rebase=True, mechanical=True)

    def resolve(worktree):
        assert _git(worktree, "rev-parse", "HEAD") == parked.head_commit
        assert _git(worktree, "status", "--porcelain") == ""
        for name in ("rebase-merge", "rebase-apply"):
            assert not (worktree / _git(worktree, "rev-parse", "--git-path", name)).exists()
        rebase_and_resolve(base)(worktree)

    adapter = rework_adapter(PiScript(action=resolve))
    outcome = await resume_rework(run_id, adapter, config, ledger, data_dir).run()

    (implement,) = adapter.calls_for("implement")
    assert implement.prompt.startswith("## Rebase request")
    assert "conflicts in done.txt" in implement.prompt
    assert "attempt was aborted" in implement.prompt
    (fallback,) = ledger.events(run_id, types=("rebase_mechanical_fallback",))
    assert fallback["payload"] == {"reason": "conflict", "base_branch": base, "detail": "done.txt"}
    (rebased,) = ledger.events(run_id, types=("rebased",))
    assert "mechanical" not in rebased["payload"]
    assert outcome.status == "awaiting_approval", outcome.failure_reason
    assert ledger.pending_approval(run_id)["kind"] == "merge"
    assert ledger.reworks(run_id)[0]["note"] == ledger.approvals(run_id)[0]["note"] == REBASE_NOTE


@pytest.mark.parametrize("failure", ["integration", "diagnostics", "abort"])
async def test_mechanical_rebase_checks_restoration_after_git_exceptions(
    make_task, make_run, ledger, data_dir, config, monkeypatch, failure
):
    task, run_id, parked = await park_run(make_task, make_run)
    tree = Path(parked.worktree_path)
    move_base(task.project)
    base = ledger.get_run(run_id)["base_branch"]
    hand_back_rework(ledger, run_id, task, note=REBASE_NOTE, rebase=True, mechanical=True)
    rebase_states = [
        tree / _git(tree, "rev-parse", "--git-path", name)
        for name in ("rebase-merge", "rebase-apply")
    ]

    def resolve(worktree):
        assert _git(worktree, "rev-parse", "HEAD") == parked.head_commit
        assert _git(worktree, "symbolic-ref", "--short", "HEAD") == parked.branch_name
        assert _git(worktree, "status", "--porcelain") == ""
        assert not any(state.exists() for state in rebase_states)
        rebase_and_resolve(base)(worktree)

    adapter = rework_adapter(PiScript(action=resolve))
    resumed = resume_rework(run_id, adapter, config, ledger, data_dir)
    git = resumed._git

    def fail_git(*args):
        if failure == "abort" and args == ("rebase", "--abort"):
            raise subprocess.TimeoutExpired(args, 60)
        if failure == "diagnostics" and "--diff-filter=U" in args:
            raise OSError("cannot read conflict paths")
        result = git(*args)
        if failure == "integration" and "rebase" in args and args[-1] == f"refs/heads/{base}":
            # The real integration has changed Git state before the timeout is reported.
            assert result.returncode != 0 and any(state.is_dir() for state in rebase_states)
            raise subprocess.TimeoutExpired(args, 60)
        return result

    monkeypatch.setattr(resumed, "_git", fail_git)
    outcome = await resumed.run()

    if failure == "abort":
        assert outcome.status == "failed"
        assert outcome.failure_reason.startswith("rebase_mechanical_cleanup:")
        assert adapter.calls_for("implement") == []
        assert any(state.is_dir() for state in rebase_states)
        assert ledger.events(run_id, types=("rebase_mechanical_fallback",)) == []
    else:
        assert outcome.status == "awaiting_approval", outcome.failure_reason
        assert len(adapter.calls_for("implement")) == 1
        (fallback,) = ledger.events(run_id, types=("rebase_mechanical_fallback",))
        assert fallback["payload"]["reason"] == "conflict"
        assert fallback["payload"]["detail"]
        (rebased,) = ledger.events(run_id, types=("rebased",))
        assert "mechanical" not in rebased["payload"]


async def test_mechanical_rebase_verify_failure_falls_back_to_implement(
    make_task, make_run, ledger, data_dir, config
):
    def task_with_verify(**kwargs):
        return make_task(
            verify=[
                (
                    "upstream-compat",
                    "test ! -f upstream.txt || grep -q fixed done.txt || "
                    "{ printf '%s\\n' 'upstream needs' 'the fix'; exit 1; }",
                )
            ],
            **kwargs,
        )

    task, run_id, parked = await park_run(task_with_verify, make_run)
    moved = move_base_cleanly(task.project)
    base = ledger.get_run(run_id)["base_branch"]
    hand_back_rework(ledger, run_id, task, note=REBASE_NOTE, rebase=True, mechanical=True)

    def fix(worktree):
        _git(worktree, "merge-base", "--is-ancestor", moved, "HEAD")
        assert ledger.get_run(run_id)["base_commit"] == moved
        (worktree / "done.txt").write_text("task version fixed\n")

    adapter = rework_adapter(PiScript(action=fix))
    outcome = await resume_rework(run_id, adapter, config, ledger, data_dir).run()

    rebased, fallback = ledger.events(run_id, types=("rebased", "rebase_mechanical_fallback"))
    assert rebased["type"] == "rebased" and rebased["payload"]["mechanical"] is True
    assert fallback["type"] == "rebase_mechanical_fallback"
    assert fallback["payload"] == {
        "reason": "verify_failed",
        "base_branch": base,
        "detail": "upstream-compat",
    }
    (implement,) = adapter.calls_for("implement")
    assert "## Rebase request" not in implement.prompt
    assert "integrated the base without conflicts" in implement.prompt
    assert "### upstream-compat (exit 1)" in implement.prompt
    assert "upstream needs\nthe fix" in implement.prompt
    assert outcome.status == "awaiting_approval", outcome.failure_reason
    assert ledger.pending_approval(run_id)["kind"] == "merge"
    assert outcome.iterations == parked.iterations + 1
    assert ledger.reworks(run_id)[0]["note"] == ledger.approvals(run_id)[0]["note"] == REBASE_NOTE


async def test_mechanical_rebase_merges_a_published_pr_without_an_implement_session(
    make_task, make_run, ledger, data_dir, config
):
    task, run_id, parked = await park_run(make_task, make_run)
    tree = Path(parked.worktree_path)
    published = _git(tree, "rev-parse", "HEAD")
    ledger.update_run(run_id, pr_url="https://example/pr/1")
    moved = move_base_cleanly(task.project)
    hand_back_rework(ledger, run_id, task, note=REBASE_NOTE, rebase=True, mechanical=True)
    adapter = rework_adapter(PiScript())
    outcome = await resume_rework(run_id, adapter, config, ledger, data_dir).run()

    assert adapter.calls_for("implement") == []
    assert len(adapter.calls_for("review")) == 1
    assert outcome.status == "awaiting_approval", outcome.failure_reason
    assert ledger.pending_approval(run_id)["kind"] == "merge"
    _git(tree, "merge-base", "--is-ancestor", published, "HEAD")
    _git(tree, "merge-base", "--is-ancestor", moved, "HEAD")
    (rebased,) = ledger.events(run_id, types=("rebased",))
    assert rebased["payload"]["mechanical"] is True
    assert rebased["payload"]["base_commit"] == moved


@pytest.mark.parametrize("staged", [False, True])
async def test_mechanical_rebase_hands_tracked_edits_to_implement(
    make_task, make_run, ledger, data_dir, config, staged
):
    def task_with_verify(**kwargs):
        return make_task(
            verify=[("upstream-compat", "test ! -f upstream.txt || grep -q fixed done.txt")],
            **kwargs,
        )

    task, run_id, parked = await park_run(task_with_verify, make_run)
    tree = Path(parked.worktree_path)
    ledger.update_run(run_id, pr_url="https://example/pr/1")
    moved = move_base_cleanly(task.project)
    base = ledger.get_run(run_id)["base_branch"]
    hand_back_rework(ledger, run_id, task, note=REBASE_NOTE, rebase=True, mechanical=True)
    # Verify would pass on this edit even though it is not in the commit under review.
    (tree / "done.txt").write_text("task version fixed\n")
    if staged:
        _git(tree, "add", "done.txt")
    status_before = _git(tree, "status", "--porcelain")

    def integrate(worktree):
        assert _git(worktree, "rev-parse", "HEAD") == parked.head_commit
        assert _git(worktree, "status", "--porcelain") == status_before
        assert (worktree / "done.txt").read_text() == "task version fixed\n"
        _git(worktree, "add", "done.txt")
        _git(worktree, "commit", "-m", "record the fix")
        _git(worktree, "merge", "--no-edit", base)

    adapter = rework_adapter(PiScript(action=integrate))
    outcome = await resume_rework(run_id, adapter, config, ledger, data_dir).run()

    (implement,) = adapter.calls_for("implement")
    assert implement.prompt.startswith("## Published pull request")
    assert f"## Approver's rework note\n\n{REBASE_NOTE}" in implement.prompt
    assert "Preserve existing work" in implement.prompt
    assert "uncommitted tracked changes" in implement.prompt
    assert ledger.reworks(run_id)[0]["note"] == REBASE_NOTE
    (fallback,) = ledger.events(run_id, types=("rebase_mechanical_fallback",))
    assert fallback["payload"]["reason"] == "conflict"
    assert "uncommitted tracked changes" in fallback["payload"]["detail"]
    assert outcome.status == "awaiting_approval", outcome.failure_reason
    (rebased,) = ledger.events(run_id, types=("rebased",))
    assert "mechanical" not in rebased["payload"]
    assert rebased["payload"]["base_commit"] == moved
    assert _git(tree, "show", "HEAD:done.txt") == "task version fixed"


@pytest.mark.parametrize("visible", ["before", "after"])
async def test_mechanical_rebase_hands_untracked_work_to_implement(
    make_task, make_run, ledger, data_dir, config, tmp_project, visible
):
    def task_with_verify(*, paths, **kwargs):
        return make_task(
            paths=(*paths, "compat.txt"),
            verify=[("compatible", "test ! -f upstream.txt || test -f compat.txt")],
            **kwargs,
        )

    if visible == "after":
        # The integration itself can expose a previously ignored file.
        (tmp_project / ".gitignore").write_text("compat.txt\n")
        _git(tmp_project, "add", ".gitignore")
        _git(tmp_project, "commit", "-m", "ignore local compatibility file")
    task, run_id, parked = await park_run(task_with_verify, make_run)
    tree = Path(parked.worktree_path)
    if visible == "after":
        _git(tmp_project, "rm", ".gitignore")
    moved = move_base_cleanly(tmp_project)
    base = ledger.get_run(run_id)["base_branch"]
    hand_back_rework(ledger, run_id, task, note=REBASE_NOTE, rebase=True, mechanical=True)
    (tree / "compat.txt").write_text("owner's work\n")
    _git(tree, "config", "status.showUntrackedFiles", "no")

    def preserve(worktree):
        assert (worktree / "compat.txt").read_text() == "owner's work\n"
        if visible == "before":
            assert _git(worktree, "rev-parse", "HEAD") == parked.head_commit
            _git(worktree, "rebase", base)
        else:
            _git(worktree, "merge-base", "--is-ancestor", moved, "HEAD")
        _git(worktree, "add", "compat.txt")
        _git(worktree, "commit", "-m", "record compatibility file")

    adapter = rework_adapter(PiScript(action=preserve))
    outcome = await resume_rework(run_id, adapter, config, ledger, data_dir).run()

    (implement,) = adapter.calls_for("implement")
    assert "compat.txt" in implement.prompt
    (fallback,) = ledger.events(run_id, types=("rebase_mechanical_fallback",))
    (rebased,) = ledger.events(run_id, types=("rebased",))
    if visible == "before":
        assert implement.prompt.startswith("## Rebase request")
        assert "Preserve existing work" in implement.prompt
        assert fallback["payload"]["reason"] == "conflict"
        assert "compat.txt" in fallback["payload"]["detail"]
        assert "mechanical" not in rebased["payload"]
    else:
        assert "## Rebase request" not in implement.prompt
        assert fallback["payload"]["reason"] == "verify_failed"
        assert rebased["payload"]["mechanical"] is True
    assert outcome.status == "awaiting_approval", outcome.failure_reason
    assert _git(tree, "show", "HEAD:compat.txt") == "owner's work"


@pytest.mark.parametrize("switch_at", ["before_resume", "during_setup"])
async def test_mechanical_rebase_never_integrates_on_another_branch(
    make_task, make_run, ledger, data_dir, config, tmp_path, monkeypatch, switch_at
):
    task, run_id, parked = await park_run(make_task, make_run)
    tree = Path(parked.worktree_path)
    move_base_cleanly(task.project)
    hand_back_rework(ledger, run_id, task, note=REBASE_NOTE, rebase=True, mechanical=True)
    adapter = rework_adapter(PiScript())
    resumed = resume_rework(run_id, adapter, config, ledger, data_dir)

    def switch_checkout():
        _git(tree, "switch", "-c", "other-branch")
        _git(task.project, "worktree", "add", str(tmp_path / "elsewhere"), parked.branch_name)

    if switch_at == "before_resume":
        switch_checkout()
    else:
        resumed.rework_request["worktree_recreated"] = True
        monkeypatch.setattr(resumed, "_run_setup", switch_checkout)
    outcome = await resumed.run()

    assert _git(tree, "rev-parse", "other-branch") == parked.head_commit
    assert _git(tree, "rev-parse", parked.branch_name) == parked.head_commit
    assert outcome.status == "failed" and parked.branch_name in outcome.failure_reason
    assert adapter.calls == []
    assert ledger.events(run_id, types=("rebased", "rebase_mechanical_fallback")) == []


async def test_mechanical_rebase_blocks_on_a_detached_rebase(
    make_task, make_run, ledger, data_dir, config
):
    task, run_id, parked = await park_run(make_task, make_run)
    tree = Path(parked.worktree_path)
    moved = move_base(task.project)
    hand_back_rework(ledger, run_id, task, note=REBASE_NOTE, rebase=True, mechanical=True)
    start_rebase(tree, ledger.get_run(run_id)["base_branch"])
    (tree / "done.txt").write_text("owner's resolution\n")
    _git(tree, "add", "done.txt")
    staged = _git(tree, "diff", "--cached")
    adapter = rework_adapter(PiScript())
    outcome = await resume_rework(run_id, adapter, config, ledger, data_dir).run()

    assert outcome.status == "failed" and outcome.failure_reason.startswith("blocked:")
    assert "already in progress" in outcome.failure_reason
    assert adapter.calls == []
    assert _git(tree, "rev-parse", "REBASE_HEAD") == parked.head_commit
    assert _git(tree, "rev-parse", "HEAD") == moved
    assert _git(tree, "diff", "--cached") == staged


async def test_mechanical_rebase_leaves_an_existing_merge_untouched(
    make_task, make_run, ledger, data_dir, config
):
    task, run_id, parked = await park_run(make_task, make_run)
    tree = Path(parked.worktree_path)
    ledger.update_run(run_id, pr_url="https://example/pr/1")
    moved = move_base(task.project)
    base = ledger.get_run(run_id)["base_branch"]
    hand_back_rework(ledger, run_id, task, note=REBASE_NOTE, rebase=True, mechanical=True)
    # An owner starts resolving the merge after hand-back but before worker pickup.
    with pytest.raises(subprocess.CalledProcessError):
        _git(tree, "merge", "--no-edit", base)
    (tree / "done.txt").write_text("owner's staged resolution\n")
    _git(tree, "add", "done.txt")
    staged = _git(tree, "diff", "--cached")

    adapter = rework_adapter(PiScript())
    outcome = await resume_rework(run_id, adapter, config, ledger, data_dir).run()

    assert _git(tree, "rev-parse", "--verify", "MERGE_HEAD") == moved
    assert _git(tree, "rev-parse", "HEAD") == parked.head_commit
    assert _git(tree, "diff", "--cached") == staged
    assert (tree / "done.txt").read_text() == "owner's staged resolution\n"
    assert adapter.calls_for("implement") == []
    assert outcome.status == "failed"
    assert "already in progress" in outcome.failure_reason


async def test_rebase_without_the_mechanical_marker_still_implements(
    make_task, make_run, ledger, data_dir, config
):
    task, run_id, _ = await park_run(make_task, make_run)
    move_base(task.project)
    base = ledger.get_run(run_id)["base_branch"]
    hand_back_rework(ledger, run_id, task, note=REBASE_NOTE, rebase=True)
    adapter = rework_adapter(PiScript(action=rebase_and_resolve(base)))
    outcome = await resume_rework(run_id, adapter, config, ledger, data_dir).run()

    (implement,) = adapter.calls_for("implement")
    assert implement.prompt.startswith("## Rebase request")
    assert outcome.status == "awaiting_approval", outcome.failure_reason
    assert ledger.pending_approval(run_id)["kind"] == "merge"
    (rebased,) = ledger.events(run_id, types=("rebased",))
    assert "mechanical" not in rebased["payload"]
    assert ledger.events(run_id, types=("rebase_mechanical_fallback",)) == []


async def test_mechanical_rebase_failed_evidence_does_not_start_implement(
    make_task, make_run, ledger, data_dir, config
):
    def task_with_evidence(*, evidence, **kwargs):
        (step,) = evidence
        run = "test ! -f upstream.txt && " + step["run"]
        return make_task(evidence=[{**step, "run": run}], **kwargs)

    task, run_id, parked = await park_run(task_with_evidence, make_run)
    assert parked.evidence_results[0]["ok"]
    move_base_cleanly(task.project)
    hand_back_rework(ledger, run_id, task, note=REBASE_NOTE, rebase=True, mechanical=True)
    adapter = rework_adapter(PiScript())
    outcome = await resume_rework(run_id, adapter, config, ledger, data_dir).run()

    assert adapter.calls_for("implement") == []
    assert len(adapter.calls_for("review")) == 1
    assert ledger.events(run_id, types=("rebase_mechanical_fallback",)) == []
    assert not outcome.evidence_results[0]["ok"]
    assert outcome.verdict["verdict"] == "uncertain"
    assert outcome.status == "awaiting_approval", outcome.failure_reason
    assert ledger.pending_approval(run_id)["kind"] == "merge"
