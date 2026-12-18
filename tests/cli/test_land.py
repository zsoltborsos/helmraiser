"""End-to-end owner landing with a local bare origin and a file-scripted gh."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from helmraiser import config as global_config
from helmraiser import leeboard
from helmraiser.cli import app, commands
from helmraiser.ledger.db import Ledger
from helmraiser.ledger.rundir import RunDir
from helmraiser.loop import landing
from helmraiser.pipeline.worktree import WorktreeManager
from helmraiser.storage.state import StateManager
from helmraiser.task.project import worktree_manager
from tests.cli.test_approve_reject import REVIEW_PASS, cli_env, invoke, queue_and_run  # noqa: F401
from tests.loop.test_landing import clock  # noqa: F401
from tests.pipeline.test_worktree import git

runner = CliRunner()
STEP_NAMES = ["preflight", "leeboard", "approve", "ci", "sync", "push", "local", "confirm"]

GH = r"""#!/bin/sh
printf '%s\n' "$*" >> "$LAND_GH_LOG"
pr_map=${LAND_PR_MAP:-"$LAND_GH_LOG.prs"}
case "$1 $2" in
  "pr view"|"pr checks")
    number=${3##*/}
    case "$number" in ''|*[!0-9]*) exit 64 ;; esac
    branch=$(sed -n "${number}p" "$pr_map")
    if [ -z "$branch" ]; then echo "unknown fake PR: $3" >&2; exit 64; fi ;;
esac
case "$1 $2" in
  "pr create")
    while [ "$#" -gt 1 ] && [ "$1" != --head ]; do shift; done
    if [ "$1" != --head ] || [ -z "$2" ]; then exit 64; fi
    printf '%s\n' "$2" >> "$pr_map" || exit 64
    echo "https://example.test/pr/$(wc -l < "$pr_map")" ;;
  "pr checks")
    checks="$LAND_CHECKS"
    head=$(cat "$LAND_VISIBLE_HEAD" 2>/dev/null || git --git-dir="$LAND_ORIGIN" rev-parse "refs/heads/$branch")
    if [ -f "$LAND_CHECKS_BY_HEAD/$head" ]; then checks="$LAND_CHECKS_BY_HEAD/$head"; fi
    IFS='|' read -r code text < "$checks"
    if [ "$(wc -l < "$checks")" -gt 1 ]; then
      tail -n +2 "$checks" > "$checks.next"
      mv "$checks.next" "$checks"
    fi
    echo "$text" >&2
    exit "$code" ;;
  "pr view")
    if [ "$5" = headRefOid ]; then
      if [ -s "$LAND_HEADS" ]; then
        head=$(head -n 1 "$LAND_HEADS")
        if [ "$(wc -l < "$LAND_HEADS")" -gt 1 ]; then
          tail -n +2 "$LAND_HEADS" > "$LAND_HEADS.next"
          mv "$LAND_HEADS.next" "$LAND_HEADS"
        fi
      else
        head=$(git --git-dir="$LAND_ORIGIN" rev-parse "refs/heads/$branch")
      fi
      printf '%s\n' "$head" > "$LAND_VISIBLE_HEAD"
      printf '{"headRefOid":"%s"}\n' "$head"
      exit 0
    fi
    state=$(cat "$LAND_STATE")
    if [ "$state" = auto ]; then
      if git --git-dir="$LAND_ORIGIN" merge-base --is-ancestor "refs/heads/$branch" refs/heads/main; then
        state=MERGED
      else
        state=OPEN
      fi
    fi
    if [ "$state" = invalid ]; then echo nope; else printf '{"state":"%s"}\n' "$state"; fi ;;
  *) echo "unexpected gh: $*" >&2; exit 64 ;;
esac
"""


@pytest.fixture
def env(tmp_project, tmp_path, fake_pi, monkeypatch, clock, cli_env):  # noqa: F811
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(tmp_project, "remote", "add", "origin", str(origin))
    git(tmp_project, "push", "origin", "main")
    bin_dir = tmp_path / "gh-bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(GH)
    gh.chmod(0o755)
    checks = tmp_path / "checks"
    checks.write_text("0|passed\n")
    state = tmp_path / "state"
    state.write_text("auto")
    heads = tmp_path / "heads"
    visible_head = tmp_path / "visible-head"
    checks_by_head = tmp_path / "checks-by-head"
    checks_by_head.mkdir()
    log = tmp_path / "gh.log"
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    for key, value in {
        "LAND_GH_LOG": log,
        "LAND_PR_MAP": tmp_path / "pr-map",
        "LAND_CHECKS": checks,
        "LAND_STATE": state,
        "LAND_ORIGIN": origin,
        "LAND_HEADS": heads,
        "LAND_VISIBLE_HEAD": visible_head,
        "LAND_CHECKS_BY_HEAD": checks_by_head,
    }.items():
        monkeypatch.setenv(key, str(value))
    data = tmp_path / "data"
    ledger = Ledger(data / "helmraiser.db")

    def new(**kwargs):
        return queue_and_run(tmp_project, data, fake_pi, delivery="pr", **kwargs)

    def land_refs(refs, *args, json_output=True, stdin=None):
        return runner.invoke(
            app,
            [
                "land",
                *refs,
                "--interval",
                "0",
                "--timeout",
                "30",
                "--data-dir",
                str(data),
                *(["--json"] if json_output else []),
                *args,
            ],
            input=stdin,
        )

    def land(outcome, *args, json_output=True, stdin=None):
        return land_refs([outcome["run_id"]], *args, json_output=json_output, stdin=stdin)

    return SimpleNamespace(
        project=tmp_project,
        origin=origin,
        data=data,
        ledger=ledger,
        new=new,
        land=land,
        land_refs=land_refs,
        checks=checks,
        state=state,
        heads=heads,
        visible_head=visible_head,
        checks_by_head=checks_by_head,
        log=log,
        gh=gh,
        calls=lambda: log.read_text().splitlines() if log.exists() else [],
    )


@pytest.mark.parametrize(
    "mode", ["failed", "pending", "timeout", "absent", "no_ci", "no_ci_failed", "registers"]
)
def test_checks_and_recovery(env, monkeypatch, mode):
    out = env.new()
    before = git(env.origin, "rev-parse", "main")
    responses = {
        "failed": "1|test failed\n",
        "pending": "8|pending\n8|pending\n0|passed\n",
        "timeout": "8|pending\n",
        "absent": "1|No Checks Reported\n",
        "no_ci": "1|no checks reported\n",
        "no_ci_failed": "1|test failed\n",
        "registers": "1|no checks reported\n8|pending\n0|passed\n",
    }
    env.checks.write_text(responses[mode])
    monkeypatch.setattr(landing, "NO_CHECKS_GRACE", 0.5)
    extra = ["--no-ci"] if mode.startswith("no_ci") else []
    if mode == "timeout":
        extra += ["--timeout", "1"]
    result = env.land(out, *extra)
    if mode in ("pending", "no_ci", "registers"):
        assert result.exit_code == 0, result.output
        return
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["steps"][-1]["name"] == "ci"
    assert (
        "--no-ci" if mode == "absent" else "after 1 s" if mode == "timeout" else "test failed"
    ) in payload["error"]
    assert git(env.origin, "rev-parse", "main") == git(env.project, "rev-parse", "main") == before
    assert env.ledger.get_run(out["run_id"])["status"] == "landed"
    env.checks.write_text("0|passed\n")
    result = env.land(out)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["steps"][2]["status"] == "skipped"
    assert sum(c.startswith("pr create") for c in env.calls()) == 1


def _seed_severe_review(env, run_id):
    env.ledger.append_event(
        run_id,
        "helmraiser",
        "review_verdict",
        {"verdict": "concerns", "findings": [{"severity": "severe", "note": "double charge"}]},
    )


def test_land_severe_note_required_only_when_approving(env):
    out = env.new()
    run_id = out["run_id"]
    _seed_severe_review(env, run_id)
    row = env.ledger.get_run(run_id)
    approvals = env.ledger.approvals(run_id)
    local, remote = (git(repo, "show-ref") for repo in (env.project, env.origin))

    for args, stdin in (([], None), (["--note", " \t"], None), (["--note", "-"], " \n")):
        result = env.land(out, *args, stdin=stdin)
        assert result.exit_code == 2, result.output
        payload = json.loads(result.stdout)
        error = payload["error"]
        assert payload == {"landed": False, "error": error, "steps": []}
        if stdin is not None:
            assert error == "note read from stdin was empty"
        else:
            assert f"run {run_id} has 1 severe finding(s) in its last review" in error
            assert f"land it alone with `helmraiser land {run_id} --note" in error
            assert f"helmraiser show {run_id} --json" in error and "rework" in error
        assert env.ledger.get_run(run_id) == row and row["status"] == "awaiting_approval"
        assert env.ledger.approvals(run_id) == approvals and approvals[0]["decision"] == "pending"
        assert env.ledger.events(run_id, types=("land",)) == []
        assert git(env.project, "show-ref") == local
        assert git(env.origin, "show-ref") == remote
        assert env.calls() == []

    env.checks.write_text("1|test failed\n")
    note = "The charge is idempotent.\nThe test covers replay."
    result = env.land(out, "--note", "-", stdin=note + "\n")
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["steps"][-1]["name"] == "ci"
    landed = env.ledger.get_run(run_id)
    assert landed["status"] == "landed" and landed["pr_url"] == "https://example.test/pr/1"
    assert landing.pr_state(env.project, landed["pr_url"]) == "OPEN"
    assert git(env.origin, "rev-parse", "main") != landed["head_commit"]
    (approved,) = env.ledger.approvals(run_id)
    assert (approved["id"], approved["decision"], approved["note"]) == (
        approvals[0]["id"],
        "approved",
        note,
    )

    env.checks.write_text("0|passed\n")
    result = env.land(out)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["landed"] and payload["pr_url"] == landed["pr_url"]
    assert (payload["steps"][2]["name"], payload["steps"][2]["status"]) == ("approve", "skipped")
    assert env.ledger.approvals(run_id) == [approved]
    assert git(env.origin, "rev-parse", "main") == landed["head_commit"]
    assert sum(call.startswith("pr create") for call in env.calls()) == 1


@pytest.mark.parametrize("approve_first", [False, True])
def test_land_reworked_run_uses_original_pr(env, fake_pi, approve_first):
    out = env.new()
    run_id = out["run_id"]
    result = invoke("approve", run_id, "--json", data_dir=env.data)
    assert result.exit_code == 0, result.output
    url = json.loads(result.output)["pr_url"]
    old = env.ledger.get_run(run_id)["head_commit"]
    result = invoke("rework", run_id, "--note", "fix CI", "--json", data_dir=env.data)
    assert result.exit_code == 0, result.output
    fake_pi.write_script(
        {
            "sessions": {
                "*-implement": {"text": "Fixed", "files": [["done.txt", "fixed\\n"]]},
                "*-review*": {"text": REVIEW_PASS},
            }
        }
    )
    result = invoke("work", "--once", "--json", data_dir=env.data)
    assert result.exit_code == 0, result.output
    assert env.ledger.get_run(run_id)["status"] == "awaiting_approval"
    new = git(env.project, "rev-parse", out["branch_name"])
    assert new != old
    if approve_first:
        result = invoke("approve", run_id, "--json", data_dir=env.data)
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["pr_url"] == url
    result = env.land(out)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["landed"] and payload["pr_url"] == url and payload["head"] == new
    assert payload["steps"][2]["status"] == ("skipped" if approve_first else "ok")
    assert f"pr checks {url}" in env.calls()
    assert sum(c.startswith("pr create") for c in env.calls()) == 1
    assert git(env.origin, "rev-parse", "main") == new
    git(env.origin, "merge-base", "--is-ancestor", old, new)
    assert env.ledger.get_run(run_id)["head_commit"] == new


@pytest.mark.parametrize("approve_first", [False, True])
@pytest.mark.parametrize(
    "old_checks,new_checks,lands",
    [
        ("0|old green\n", "8|new pending\n", False),
        ("0|old green\n", "1|new red\n", False),
        ("1|old red\n", "0|new green\n", True),
    ],
)
def test_land_waits_for_updated_pr_head_before_reading_checks(
    env, fake_pi, approve_first, old_checks, new_checks, lands
):
    out = env.new()
    run_id = out["run_id"]
    result = invoke("approve", run_id, "--json", data_dir=env.data)
    assert result.exit_code == 0, result.output
    old_head = env.ledger.get_run(run_id)["head_commit"]
    base_before = git(env.origin, "rev-parse", "main")
    result = invoke("rework", run_id, "--note", "fix CI", "--json", data_dir=env.data)
    assert result.exit_code == 0, result.output
    fake_pi.write_script(
        {
            "sessions": {
                "*-implement": {"text": "Fixed", "files": [["done.txt", "fixed\n"]]},
                "*-review*": {"text": REVIEW_PASS},
            }
        }
    )
    result = invoke("work", "--once", "--json", data_dir=env.data)
    assert result.exit_code == 0, result.output
    new_head = git(env.project, "rev-parse", out["branch_name"])
    assert new_head != old_head
    if approve_first:
        result = invoke("approve", run_id, "--json", data_dir=env.data)
        assert result.exit_code == 0, result.output
    # GitHub still exposes the previous head and its checks after the push.
    env.visible_head.write_text(old_head)
    env.heads.write_text(f"{old_head}\n{old_head}\n{new_head}\n")
    (env.checks_by_head / old_head).write_text(old_checks)
    (env.checks_by_head / new_head).write_text(new_checks)
    calls_before = len(env.calls())
    result = env.land(out, "--timeout", "3")
    assert result.exit_code == (0 if lands else 1), result.output
    payload = json.loads(result.output)
    assert git(env.origin, "rev-parse", "main") == (new_head if lands else base_before)
    if not lands:
        assert payload["steps"][-1]["name"] == "ci"
        assert ("pending after 3 s" if "pending" in new_checks else "new red") in payload["error"]
    calls = env.calls()[calls_before:]
    head_reads = [i for i, call in enumerate(calls) if call.endswith("--json headRefOid")]
    assert len(head_reads) == 3
    assert head_reads[-1] < next(i for i, call in enumerate(calls) if call.startswith("pr checks"))
    if not approve_first:
        assert payload["steps"][2]["detail"] == "updated https://example.test/pr/1"


@pytest.mark.parametrize("destination", ["main", "forbidden"])
def test_approval_push_mapping_cannot_bypass_ci(env, destination):
    out = env.new()
    branch = out["branch_name"]
    before = git(env.origin, "rev-parse", "main")
    git(
        env.project,
        "config",
        "remote.origin.push",
        f"refs/heads/{branch}:refs/heads/{destination}",
    )
    env.checks.write_text("1|test failed\n")

    result = env.land(out)

    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["steps"][-1]["name"] == "ci"
    assert git(env.origin, "rev-parse", "main") == before
    head = git(env.project, "rev-parse", branch)
    assert head != before
    assert git(env.origin, "rev-parse", branch) == head
    assert set(git(env.origin, "for-each-ref", "--format=%(refname)").splitlines()) == {
        "refs/heads/main",
        f"refs/heads/{branch}",
    }
    assert env.ledger.get_run(out["run_id"])["status"] == "landed"
    assert [call.split()[:2] for call in env.calls()] == [
        ["pr", "create"],
        ["pr", "view"],
        ["pr", "checks"],
    ]


def test_origin_ahead_refuses(env, tmp_path):
    out = env.new()
    before = _advance_origin(env, tmp_path, path="done.txt")
    result = env.land(out)
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["steps"][-1]["name"] == "integrate"
    assert f"helmraiser rework {out['run_id']} --rebase" in payload["error"]
    assert "update local main from origin" in payload["error"]
    assert git(env.origin, "rev-parse", "main") == before


def _advance_origin(env, tmp_path, *, path="upstream.txt"):
    writer = tmp_path / "writer"
    git(tmp_path, "clone", "--branch", "main", str(env.origin), str(writer))
    git(writer, "config", "user.name", "Test")
    git(writer, "config", "user.email", "test@example.com")
    (writer / path).write_text("landed elsewhere\n")
    git(writer, "add", path)
    git(writer, "commit", "-m", "upstream change")
    git(writer, "push", "origin", "main")
    return git(writer, "rev-parse", "HEAD")


def _reworked_pr_with_moved_base(env, fake_pi, tmp_path, *, path="upstream.txt"):
    out = env.new()
    run_id = out["run_id"]
    result = invoke("approve", run_id, "--json", data_dir=env.data)
    assert result.exit_code == 0, result.output
    url = json.loads(result.output)["pr_url"]
    old_head = env.ledger.get_run(run_id)["head_commit"]
    result = invoke("rework", run_id, "--note", "fix CI", "--json", data_dir=env.data)
    assert result.exit_code == 0, result.output
    fake_pi.write_script(
        {
            "sessions": {
                "*-implement": {"text": "Fixed", "files": [["done.txt", "fixed\n"]]},
                "*-review*": {"text": REVIEW_PASS},
            }
        }
    )
    result = invoke("work", "--once", "--json", data_dir=env.data)
    assert result.exit_code == 0, result.output
    assert env.ledger.get_run(run_id)["status"] == "awaiting_approval"
    assert env.ledger.pending_approval(run_id)["kind"] == "merge"
    reworked_head = git(env.project, "rev-parse", out["branch_name"])
    assert reworked_head != old_head

    advanced = _advance_origin(env, tmp_path, path=path)
    git(env.project, "pull", "--ff-only", "origin", "main")
    assert git(env.project, "rev-parse", "main") == advanced
    return out, url, reworked_head, advanced


@pytest.fixture
def approved(env):
    out = env.new()
    result = invoke("approve", out["run_id"], "--json", data_dir=env.data)
    assert result.exit_code == 0, result.output
    return out, env.ledger.get_run(out["run_id"])


def test_land_integrates_moved_base(env, approved, tmp_path):
    out, delivered = approved
    run_id, old_head = out["run_id"], delivered["head_commit"]
    advanced = _advance_origin(env, tmp_path)
    env.visible_head.write_text(old_head)
    (env.checks_by_head / old_head).write_text("1|old red\n")
    calls_before = len(env.calls())

    result = env.land(out)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    merged = payload["head"]
    assert git(env.origin, "rev-parse", "main") == merged
    assert git(env.origin, "show", "-s", "--format=%P", merged).split() == [old_head, advanced]
    steps = payload["steps"]
    assert [s["name"] for s in steps] == [*STEP_NAMES[:3], "integrate", *STEP_NAMES[3:]]
    assert steps[3]["status"] == "ok"
    assert all(text in steps[3]["detail"] for text in (merged, advanced, "moved files: 1"))
    calls = env.calls()[calls_before:]
    (head_read,) = [i for i, call in enumerate(calls) if call.endswith("--json headRefOid")]
    assert head_read < next(i for i, call in enumerate(calls) if call.startswith("pr checks"))
    assert env.visible_head.read_text().strip() == merged
    row = env.ledger.get_run(run_id)
    assert (row["head_commit"], row["base_commit"]) == (merged, advanced)
    (event,) = env.ledger.events(run_id, types=("rebased",))
    assert (event["source"], event["stage"]) == ("helmraiser", "land")
    assert event["payload"] == {
        "base_branch": "main",
        "base_commit": advanced,
        "previous": delivered["base_commit"],
        "head": merged,
        "previous_head": old_head,
        "by": "land",
    }
    assert _show(env, out)["last_land"]["result"] == "merged"


def test_land_integrates_reworked_stale_pr(env, fake_pi, tmp_path):
    out, url, reworked_head, advanced = _reworked_pr_with_moved_base(env, fake_pi, tmp_path)
    (env.checks_by_head / reworked_head).write_text("1|reworked head failed\n")

    result = env.land(out)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["landed"] and payload["pr_url"] == url
    assert [(s["name"], s["status"]) for s in payload["steps"][2:5]] == [
        ("approve", "ok"),
        ("integrate", "ok"),
        ("ci", "ok"),
    ]
    merged = payload["head"]
    assert git(env.origin, "rev-parse", "main") == merged
    assert git(env.origin, "show", "-s", "--format=%P", merged).split() == [reworked_head, advanced]
    assert env.visible_head.read_text().strip() == merged
    assert sum(c.startswith("pr create") for c in env.calls()) == 1
    (event,) = env.ledger.events(out["run_id"], types=("rebased",))
    assert event["payload"]["by"] == "land"


def test_land_integrates_when_base_moves_during_ci(env, approved, tmp_path, monkeypatch):
    out, delivered = approved
    real_wait = landing.wait_for_checks
    heads, advances = [], []

    def wait(*args, **kwargs):
        heads.append(kwargs["expected_head"])
        detail = real_wait(*args, **kwargs)
        if len(heads) == 1:
            advances.append(_advance_origin(env, tmp_path))
        return detail

    monkeypatch.setattr(landing, "wait_for_checks", wait)
    result = env.land(out)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    merged = payload["head"]
    assert heads == [delivered["head_commit"], merged]
    assert [(s["name"], s["status"]) for s in payload["steps"][3:8]] == [
        ("ci", "ok"),
        ("sync", "warn"),
        ("integrate", "ok"),
        ("ci", "ok"),
        ("sync", "ok"),
    ]
    assert "moved during CI" in payload["steps"][4]["detail"]
    assert git(env.origin, "rev-parse", "main") == merged
    assert git(env.origin, "show", "-s", "--format=%P", merged).split() == [heads[0], advances[0]]


def test_land_integration_gives_up_after_three(env, approved, tmp_path, monkeypatch):
    out, delivered = approved
    real_wait = landing.wait_for_checks
    advances = []

    def wait(*args, **kwargs):
        detail = real_wait(*args, **kwargs)
        attempt = len(advances) + 1
        assert attempt <= 4, "waited again after three integrations"
        directory = tmp_path / f"advance-{attempt}"
        directory.mkdir()
        advances.append(_advance_origin(env, directory, path=f"upstream-{attempt}.txt"))
        return detail

    monkeypatch.setattr(landing, "wait_for_checks", wait)
    result = env.land(out)

    assert result.exit_code == 1, result.output
    payload = json.loads(result.output)
    steps = [(s["name"], s["status"]) for s in payload["steps"]]
    assert len(advances) == steps.count(("ci", "ok")) == 4
    assert steps.count(("integrate", "ok")) == 3
    assert steps[-1] == ("sync", "failed")
    assert "origin/main kept moving" in payload["error"]
    assert f"run helmraiser land {out['run_id']} again" in payload["error"]
    assert not any(name == "push" for name, _ in steps)
    assert git(env.origin, "rev-parse", "main") == advances[-1]
    assert git(env.origin, "rev-list", "--count", f"{delivered['base_commit']}..main") == "4"


def test_land_integration_refuses_changed_pr_head_after_ci(env, approved, tmp_path, monkeypatch):
    out, _ = approved
    branch = out["branch_name"]
    advanced = _advance_origin(env, tmp_path)
    real_wait = landing.wait_for_checks

    def wait(*args, **kwargs):
        detail = real_wait(*args, **kwargs)
        head = kwargs["expected_head"]
        tree = git(env.project, "rev-parse", f"{head}^{{tree}}")
        other = git(env.project, "commit-tree", tree, "-p", head, "-m", "untested PR update")
        git(env.project, "update-ref", f"refs/heads/{branch}", other, head)
        landing.push_branch(env.project, branch)
        return detail

    monkeypatch.setattr(landing, "wait_for_checks", wait)
    result = env.land(out)

    assert result.exit_code == 1, result.output
    payload = json.loads(result.output)
    assert payload["steps"][-1]["name"] == "sync"
    assert "differs from CI head" in payload["error"]
    assert git(env.origin, "rev-parse", "main") == advanced


def test_land_refuses_integration_published_by_another_attempt_during_ci(
    env, approved, tmp_path, monkeypatch
):
    out, delivered = approved
    branch = out["branch_name"]
    real_wait = landing.wait_for_checks
    integrations = []

    def wait(*args, **kwargs):
        assert kwargs["expected_head"] == delivered["head_commit"]
        detail = real_wait(*args, **kwargs)
        _advance_origin(env, tmp_path)
        git(env.project, "fetch", "origin", "main")
        info = landing.integrate(
            env.project, branch, "main", delivered["head_commit"], out["run_id"]
        )
        integrations.append(info)
        return detail

    monkeypatch.setattr(landing, "wait_for_checks", wait)
    result = env.land(out)

    assert result.exit_code == 1, result.output
    payload = json.loads(result.output)
    (info,) = integrations
    assert payload["steps"][-1]["name"] == "sync"
    assert info["head"] in payload["error"] and "differs from CI head" in payload["error"]
    assert git(env.origin, "rev-parse", "main") == info["base_commit"]
    assert git(env.origin, "rev-parse", branch) == info["head"]


def test_land_integration_overlap_refuses(env, approved, tmp_path):
    out, delivered = approved
    advanced = _advance_origin(env, tmp_path, path="done.txt")

    result = env.land(out)

    assert result.exit_code == 1, result.output
    payload = json.loads(result.output)
    steps = payload["steps"]
    assert (steps[-1]["name"], steps[-1]["status"]) == ("integrate", "failed")
    assert "overlapping paths: done.txt" in payload["error"]
    assert f"helmraiser rework {out['run_id']} --rebase" in payload["error"]
    assert not any(s["name"] in ("ci", "push") for s in steps)
    assert git(env.origin, "rev-parse", "main") == advanced
    assert env.ledger.get_run(out["run_id"])["head_commit"] == delivered["head_commit"]


def test_land_reworked_stale_overlap_refuses(env, fake_pi, tmp_path):
    out, url, reworked_head, advanced = _reworked_pr_with_moved_base(
        env, fake_pi, tmp_path, path="done.txt"
    )
    run_id = out["run_id"]

    result = env.land(out)

    assert result.exit_code == 1, result.output
    payload = json.loads(result.output)
    steps = payload["steps"]
    assert [(s["name"], s["status"]) for s in steps[2:]] == [
        ("approve", "ok"),
        ("integrate", "failed"),
    ]
    assert "overlapping paths: done.txt" in payload["error"]
    assert f"helmraiser rework {run_id} --rebase" in payload["error"]
    assert git(env.origin, "rev-parse", "main") == advanced
    row = env.ledger.get_run(run_id)
    assert row["status"] == "landed"
    assert env.ledger.pending_approval(run_id) is None
    assert row["pr_url"] == url
    assert row["head_commit"] == git(env.origin, "rev-parse", out["branch_name"]) == reworked_head

    result = invoke("rework", run_id, "--rebase", "--json", data_dir=env.data)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["rebase"] is True
    assert payload["status"] == "resuming"


def test_land_integration_records_head_before_ci_failure(env, approved, tmp_path):
    out, delivered = approved
    run_id = out["run_id"]
    advanced = _advance_origin(env, tmp_path)
    env.checks.write_text("1|test failed\n")

    result = env.land(out)

    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["steps"][-1]["name"] == "ci"
    assert git(env.origin, "rev-parse", "main") == advanced
    merged = git(env.origin, "rev-parse", out["branch_name"])
    assert merged != delivered["head_commit"]
    row = env.ledger.get_run(run_id)
    assert (row["head_commit"], row["base_commit"]) == (merged, advanced)
    events = env.ledger.events(run_id, types=("rebased",))
    assert len(events) == 1

    env.checks.write_text("0|passed\n")
    env.visible_head.write_text(delivered["head_commit"])
    result = env.land(out)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert [s["name"] for s in payload["steps"]] == STEP_NAMES
    assert payload["head"] == env.visible_head.read_text().strip() == merged
    assert git(env.origin, "rev-parse", "main") == merged
    assert env.ledger.events(run_id, types=("rebased",)) == events


def test_rework_preserves_integrated_base_after_ci_failure(env, approved, tmp_path):
    out, delivered = approved
    run_id = out["run_id"]
    advanced = _advance_origin(env, tmp_path)
    env.checks.write_text("1|test failed\n")
    result = env.land(out)
    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["steps"][-1]["name"] == "ci"
    assert env.ledger.get_run(run_id)["base_commit"] == advanced
    assert git(env.project, "rev-parse", "main") == delivered["base_commit"]

    result = invoke("rework", run_id, "--note", "fix failing CI", "--json", data_dir=env.data)

    assert result.exit_code == 0, result.output
    row = env.ledger.get_run(run_id)
    assert row["base_commit"] == advanced
    assert worktree_manager(env.project).metadata(run_id)["base_commit"] == advanced
    changed = git(Path(row["worktree_path"]), "diff", "--name-only", row["base_commit"], "HEAD")
    assert changed.splitlines() == ["done.txt"]


@pytest.mark.parametrize("as_json", [False, True])
def test_stale_base_other_worktree_refuses_at_approval(env, tmp_path, as_json):
    out = env.new()
    run_id = out["run_id"]
    git(env.project, "branch", "--set-upstream-to=origin/main", "main")
    git(env.project, "checkout", "-b", "scratch")
    side = tmp_path / "side"
    git(env.project, "worktree", "add", str(side), "main")
    old = git(env.project, "rev-parse", "main")
    _advance_origin(env, tmp_path)
    before = env.ledger.get_run(run_id)
    events = env.ledger.events(run_id)
    approvals = env.ledger.approvals(run_id)
    manager = worktree_manager(env.project)
    metadata = manager._metadata_path(run_id).read_bytes()
    summary = RunDir(run_id, env.data).summary_md.read_bytes()
    with StateManager(env.project / ".helmraiser" / "state.db") as state:
        project_run = state.get_run(run_id)

    result = env.land(out, json_output=as_json)

    assert result.exit_code == 1, result.output
    if as_json:
        payload = json.loads(result.stdout)
        assert [s["name"] for s in payload["steps"]] == STEP_NAMES[:3]
        assert payload["steps"][-1]["status"] == "failed"
        error = payload["error"]
    else:
        error = result.output
        assert "approve" in error
    assert all(word in error for word in ("finalize_refused", "main", "origin", "fetch"))
    row = env.ledger.get_run(run_id)
    assert row["status"] == env.ledger.get_task(row["task_id"])["status"] == "awaiting_approval"
    assert row["ended_at"] == before["ended_at"] and row["pr_url"] is None
    assert {k: v for k, v in row.items() if k != "failure_reason"} == {
        k: v for k, v in before.items() if k != "failure_reason"
    }
    assert env.ledger.approvals(run_id) == approvals
    assert env.ledger.pending_approval(run_id)["decision"] == "pending"
    assert not any(e["type"] == "delivered" for e in env.ledger.events(run_id))
    assert env.ledger.events(run_id) == events
    with StateManager(env.project / ".helmraiser" / "state.db") as state:
        assert state.get_run(run_id) == project_run
    assert git(env.project, "rev-parse", out["branch_name"]) == out["head_commit"]
    assert git(env.project, "rev-parse", "main") == old
    for checkout in (env.project, side):
        assert git(checkout, "rev-parse", "HEAD") == old
        assert git(checkout, "status", "--porcelain", "--untracked-files=no") == ""
        assert (checkout / "README.md").read_text() == "# Test Project\n"
        assert not (checkout / "upstream.txt").exists()
    assert Path(out["worktree_path"]).is_dir()
    assert git(Path(out["worktree_path"]), "rev-parse", "HEAD") == out["head_commit"]
    assert manager._metadata_path(run_id).read_bytes() == metadata
    assert RunDir(run_id, env.data).summary_md.read_bytes() == summary
    assert git(env.origin, "for-each-ref", f"refs/heads/{out['branch_name']}") == ""
    assert env.calls() == []


def test_stale_unchecked_base_synchronizes_and_lands(env, tmp_path):
    out = env.new()
    run_id = out["run_id"]
    git(env.project, "branch", "--set-upstream-to=origin/main", "main")
    git(env.project, "checkout", "-b", "scratch")
    old = git(env.project, "rev-parse", "HEAD")
    new = _advance_origin(env, tmp_path)
    since = env.ledger.events(run_id)[-1]["id"]

    result = env.land(out)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["landed"] is True
    assert [s["name"] for s in payload["steps"]] == STEP_NAMES
    assert [s["status"] for s in payload["steps"]] == ["ok"] * 6 + ["warn", "ok"]
    assert payload["local"] == "skipped"
    assert "not_checked_out" in payload["steps"][6]["detail"]
    head = payload["head"]
    assert git(env.project, "rev-parse", "main") == new
    assert git(env.project, "rev-parse", f"{head}^") == new
    assert git(env.origin, "rev-parse", "main") == head
    assert git(env.origin, "rev-parse", out["branch_name"]) == head
    assert env.ledger.get_run(run_id)["status"] == "landed"
    events = env.ledger.events(run_id, since_id=since)
    (sync,) = [e for e in events if e["type"] == "base_sync"]
    (delivered,) = [e for e in events if e["type"] == "delivered"]
    assert sync["id"] < delivered["id"]
    assert sync["payload"]["status"] == "synced"
    assert sync["payload"]["reason"] == "fast_forward"
    assert sync["payload"]["from_commit"] == old
    assert sync["payload"]["to_commit"] == sync["payload"]["upstream_commit"] == new
    assert sum(c.startswith("pr create") for c in env.calls()) == 1
    assert git(env.project, "symbolic-ref", "--short", "HEAD") == "scratch"
    assert git(env.project, "rev-parse", "HEAD") == old
    assert git(env.project, "status", "--porcelain", "--untracked-files=no") == ""
    assert (env.project / "README.md").read_text() == "# Test Project\n"
    assert not (env.project / "upstream.txt").exists()


def test_remote_branch_mismatch(env):
    out = env.new()
    env.checks.write_text("1|failed\n")
    assert env.land(out).exit_code == 1  # Open the PR, without merging.
    head = git(env.project, "rev-parse", out["branch_name"])
    before = git(env.origin, "rev-parse", "main")
    git(env.origin, "update-ref", f"refs/heads/{out['branch_name']}", before)
    env.heads.write_text(f"{head}\n")  # GitHub CI metadata still shows the approved head.
    env.state.write_text("OPEN")
    env.checks.write_text("0|passed\n")
    result = env.land(out)
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["steps"][-1]["name"] == "sync"
    assert head in payload["error"] and before in payload["error"]
    assert git(env.origin, "rev-parse", "main") == before


def test_racing_push_rejected(env, monkeypatch):
    out = env.new()
    real_push = landing.push_base
    competitor = []

    def push(project, base, head):
        (project / "README.md").write_text("competitor")
        git(project, "commit", "-am", "competitor")
        git(project, "push", "origin", "main")
        competitor.append(git(project, "rev-parse", "main"))
        real_push(project, base, head)

    monkeypatch.setattr(landing, "push_base", push)
    result = env.land(out)
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["steps"][-1]["name"] == "push"
    assert "rejected" in payload["error"]
    assert git(env.origin, "rev-parse", "main") == competitor[0]
    assert not any(c.endswith("--json state") for c in env.calls())


@pytest.mark.parametrize(
    "condition,reason",
    [
        ("branch", "not_checked_out"),
        ("dirty", "dirty_checkout"),
        ("worktree", "other_worktree"),
        ("raises", "git_failed"),
    ],
)
def test_local_warnings_do_not_fail(env, tmp_path, monkeypatch, condition, reason):
    out = env.new()
    before = git(env.project, "rev-parse", "main")
    if condition in ("branch", "worktree"):
        git(env.project, "checkout", "-b", "scratch")
        if condition == "worktree":
            git(env.project, "worktree", "add", str(tmp_path / "other"), "main")
    elif condition == "dirty":
        (env.project / "README.md").write_text("dirty")
    else:

        def fail(*a):
            raise RuntimeError("local failed")

        monkeypatch.setattr(WorktreeManager, "fast_forward_base", fail)
    result = env.land(out)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    local = payload["steps"][6]
    assert local["status"] == "warn" and reason in local["detail"]
    assert "git merge --ff-only" in local["detail"]
    assert git(env.project, "rev-parse", "main") == before
    assert git(env.origin, "rev-parse", "main") == payload["head"]
    if condition == "dirty":
        assert (env.project / "README.md").read_text() == "dirty"


def test_confirm_open_then_safe_rerun(env):
    out = env.new()
    env.state.write_text("OPEN")
    result = env.land(out)
    assert result.exit_code == 1, result.output
    assert "pushed, but the pull request still shows OPEN" in json.loads(result.stdout)["error"]
    head = git(env.project, "rev-parse", out["branch_name"])
    assert git(env.origin, "rev-parse", "main") == head
    env.state.write_text("auto")
    assert env.land(out).exit_code == 0
    assert sum(c.startswith("pr create") for c in env.calls()) == 1


def test_approved_closed_pr_stops_at_approve(env):
    out = env.new()
    env.checks.write_text("1|failed\n")
    assert env.land(out).exit_code == 1
    env.state.write_text("CLOSED")
    before_calls = len(env.calls())
    result = env.land(out)
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["steps"][-1]["name"] == "approve"
    assert "closed without merging" in result.output
    assert env.calls()[before_calls:] == ["pr view https://example.test/pr/1 --json state"]


def test_rebase_refusal_keeps_merge_approval(env):
    out = env.new(marker="README.md", content="run change\n")
    (env.project / "README.md").write_text("base change\n")
    git(env.project, "commit", "-am", "base change")
    result = env.land(out)
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["steps"][-1]["name"] == "approve"
    assert payload["error"].startswith("finalize_refused: rebase onto moved HEAD failed")
    assert f"helmraiser rework {out['run_id']} --rebase" in payload["error"]
    assert env.ledger.get_run(out["run_id"])["status"] == "awaiting_approval"
    assert env.ledger.pending_approval(out["run_id"])["decision"] == "pending"
    assert not Path(
        git(Path(out["worktree_path"]), "rev-parse", "--git-path", "rebase-merge")
    ).exists()
    assert env.calls() == []


@pytest.mark.parametrize("case", ["gh", "origin", "branch_name", "base_branch", "upstream"])
def test_preflight_refuses_before_approval(env, monkeypatch, case):
    out = env.new()
    if case == "gh":
        monkeypatch.setattr(landing.shutil, "which", lambda _: None)
    elif case == "origin":
        git(env.project, "remote", "remove", "origin")
    elif case == "upstream":
        git(env.project, "config", "branch.main.remote", "elsewhere")
    else:
        env.ledger.update_run(out["run_id"], **{case: None})
    result = env.land(out)
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["steps"][-1]["name"] == "preflight"
    assert env.ledger.get_run(out["run_id"])["status"] == "awaiting_approval"
    assert env.calls() == []


def test_invalid_gh_json(env):
    out = env.new()
    env.state.write_text("invalid")
    result = env.land(out)
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["steps"][-1]["name"] == "confirm"
    assert "invalid JSON" in result.output


def test_clean_json_and_merged_rerun(env):
    out = env.new()
    result = env.land({**out, "run_id": out["run_id"][:12]})
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    head = git(env.project, "rev-parse", out["branch_name"])
    assert payload == {
        "landed": True,
        "run_id": out["run_id"],
        "task_id": out["task_id"],
        "pr_url": "https://example.test/pr/1",
        "base_branch": "main",
        "branch_name": out["branch_name"],
        "head": head,
        "local": "updated",
        "steps": payload["steps"],
    }
    assert [s["name"] for s in payload["steps"]] == STEP_NAMES
    assert all(s["status"] == "ok" for s in payload["steps"])
    assert git(env.origin, "rev-parse", "main") == git(env.project, "rev-parse", "main") == head
    assert not Path(out["worktree_path"]).exists()
    row = env.ledger.get_run(out["run_id"])
    assert (
        row["status"] == "landed"
        and row["head_commit"] == head
        and row["pr_url"] == payload["pr_url"]
    )
    assert [line.split()[:2] for line in env.calls()] == [
        ["pr", "create"],
        ["pr", "view"],
        ["pr", "checks"],
        ["pr", "view"],
    ]
    # An externally merged PR must not refresh even an intentionally lagging local base.
    git(env.project, "reset", "--hard", "HEAD^")
    lagging = git(env.project, "rev-parse", "main")
    result = env.land(out)
    assert result.exit_code == 0, result.output
    assert all(s["status"] == "skipped" for s in json.loads(result.stdout)["steps"][2:])
    assert git(env.project, "rev-parse", "main") == lagging
    assert sum(c.startswith("pr create") for c in env.calls()) == 1


def test_human_progress_before_ci(env, monkeypatch):
    from helmraiser.cli import land_commands

    out = env.new()
    lines = []
    real_echo = land_commands.typer.echo

    def echo(text, **kw):
        lines.append(text)
        return real_echo(text, **kw)

    monkeypatch.setattr(land_commands.typer, "echo", echo)
    real_wait = landing.wait_for_checks

    def wait(*a, **kw):
        assert any(line.startswith("approve: ok: opened ") for line in lines)
        return real_wait(*a, **kw)

    monkeypatch.setattr(landing, "wait_for_checks", wait)
    result = env.land(out, json_output=False)
    assert result.exit_code == 0, result.output
    assert "confirm: ok: pull request MERGED" in result.output
    assert "https://example.test/pr/1\n" in result.output
    assert "\nopened " not in result.output


@pytest.mark.parametrize("blocks", ["push", "merge"])
def test_holds_before_approval(env, fake_lb, blocks):
    out = env.new()
    before = git(env.origin, "rev-parse", "main")
    holds = [
        {
            "id": "hold-1",
            "title": "Tunnel open",
            "release": "close tunnel " + "x" * 400,
            "until": "tomorrow",
        }
    ]
    fake_lb.write_script({f"check#{blocks}": {"exit": 3, "stdout": json.dumps(holds)}})
    result = env.land(out)
    assert result.exit_code == 3, result.output
    payload = json.loads(result.stdout)
    assert payload["holds"] == holds and "x" * 400 in payload["error"]
    assert payload["steps"][-1]["status"] == "blocked"
    assert env.calls() == []
    assert env.ledger.get_run(out["run_id"])["status"] == "awaiting_approval"
    assert env.ledger.pending_approval(out["run_id"])["decision"] == "pending"
    assert git(env.origin, "rev-parse", "main") == before


@pytest.mark.parametrize("missing", [False, True])
def test_lb_unavailable_warns_and_continues(env, fake_lb, monkeypatch, missing):
    out = env.new()
    if missing:
        monkeypatch.setattr(leeboard, "find_lb", lambda: None)
    else:
        fake_lb.write_script({"check": {"exit": 6, "stderr": "broken"}})
    result = env.land(out)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["steps"][1]["status"] == ("ok" if missing else "warn")


@pytest.mark.parametrize("case", ["merge", "plan", "scope", "none", "failed", "landed"])
def test_ineligible_changes_nothing(env, case):
    out = env.new()
    run_id = out["run_id"]
    if case == "merge":
        env.ledger.update_run(run_id, delivery="merge")
    elif case in ("plan", "scope", "none"):
        env.ledger.decide_approval(env.ledger.pending_approval(run_id)["id"], "approved")
        if case != "none":
            env.ledger.record_approval(run_id, case, "pending")
    else:
        env.ledger.update_run(run_id, status=case)
    before = env.ledger.get_run(run_id)
    result = env.land(out)
    assert result.exit_code == 2, result.output
    assert case in json.loads(result.stdout)["error"]
    assert env.ledger.get_run(run_id) == before
    assert env.calls() == []


def _show(env, out):
    result = runner.invoke(app, ["show", out["run_id"], "--json", "--data-dir", str(env.data)])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def test_failed_land_after_approval_shows_in_show(env, tmp_path):
    """An integration refusal leaves the run Landed (its PR is open), and show says so."""
    out = env.new()
    _advance_origin(env, tmp_path, path="done.txt")
    assert env.land(out).exit_code == 1
    shown = _show(env, out)
    assert shown["status"] == "landed"
    land = shown["last_land"]
    assert (land["result"], land["step"]) == ("failed", "integrate")
    assert f"helmraiser rework {out['run_id']} --rebase" in land["error"]
    text = runner.invoke(app, ["show", out["run_id"], "--data-dir", str(env.data)]).stdout
    assert "last_land: failed at integrate: overlapping paths:" in text


def test_later_merged_land_replaces_failed_one_in_show(env):
    out = env.new()
    env.state.write_text("OPEN")
    assert env.land(out).exit_code == 1
    assert _show(env, out)["last_land"]["step"] == "confirm"
    env.state.write_text("auto")
    assert env.land(out).exit_code == 0
    land = _show(env, out)["last_land"]
    assert (land["result"], land["step"], land["error"]) == ("merged", None, None)
    text = runner.invoke(app, ["show", out["run_id"], "--data-dir", str(env.data)]).stdout
    assert "last_land: merged (" in text


def test_land_blocked_by_hold_is_recorded_after_approval(env, fake_lb):
    out = env.new()
    env.checks.write_text("1|failed\n")
    assert env.land(out).exit_code == 1
    assert _show(env, out)["last_land"]["step"] == "ci"
    fake_lb.write_script({"check#push": {"exit": 3, "stdout": json.dumps([{"id": "hold-1"}])}})
    assert env.land(out).exit_code == 3
    land = _show(env, out)["last_land"]
    assert (land["result"], land["step"]) == ("blocked", "leeboard")


def test_rework_clears_last_land_until_the_next_attempt(env, fake_pi):
    out = env.new()
    run_id = out["run_id"]
    env.checks.write_text("1|failed\n")
    assert env.land(out).exit_code == 1
    assert _show(env, out)["last_land"]["step"] == "ci"
    result = invoke("rework", run_id, "--note", "fix CI", "--json", data_dir=env.data)
    assert result.exit_code == 0, result.output
    assert _show(env, out)["last_land"] is None
    fake_pi.write_script(
        {
            "sessions": {
                "*-implement": {"text": "Fixed", "files": [["done.txt", "fixed\\n"]]},
                "*-review*": {"text": REVIEW_PASS},
            }
        }
    )
    assert invoke("work", "--once", "--json", data_dir=env.data).exit_code == 0
    assert _show(env, out)["last_land"] is None
    env.checks.write_text("0|passed\n")
    assert env.land(out).exit_code == 0
    assert _show(env, out)["last_land"]["result"] == "merged"


@pytest.fixture
def series(env, cli_env):  # noqa: F811
    cli_env["max_runs_per_project"] = 2
    first = env.new(task_id="first", marker="first.txt", paths=("first.txt",))
    second = env.new(task_id="second", marker="second.txt", paths=("second.txt",))
    return first, second


def test_land_series_disjoint(env, series, fake_pi):
    first, second = series
    ids = [first["run_id"], second["run_id"]]
    pi_calls = fake_pi.calls()

    result = env.land_refs([ids[0][:12], ids[1]])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["landed"] and payload["remaining"] == [] and "error" not in payload
    assert [run["run_id"] for run in payload["runs"]] == ids
    urls = ["https://example.test/pr/1", "https://example.test/pr/2"]
    assert [run["pr_url"] for run in payload["runs"]] == urls
    assert [call for call in env.calls() if call.startswith("pr checks ")] == [
        f"pr checks {url}" for url in urls
    ]
    assert all(_show(env, run)["last_land"]["result"] == "merged" for run in series)
    assert git(env.origin, "rev-parse", "main") == payload["runs"][-1]["head"]
    assert git(
        env.origin, "ls-tree", "--name-only", "main", "first.txt", "second.txt"
    ).splitlines() == [
        "first.txt",
        "second.txt",
    ]
    assert fake_pi.calls() == pi_calls


@pytest.mark.parametrize(
    "case, message",
    [
        ("status", "has status failed"),
        ("duplicate", "duplicate run"),
        ("unknown", "unknown run: missing"),
        ("base", "base branch"),
        ("project", "project"),
        ("duration", "--timeout must be finite and nonnegative"),
    ],
)
def test_land_series_refuses_upfront(env, series, case, message, tmp_path, git_init, fake_pi):
    first, second = series
    if case == "project":
        other = tmp_path / "other"
        other.mkdir()
        git_init(other)
        second = queue_and_run(other, env.data, fake_pi, delivery="pr", task_id="other")
    ids = [first["run_id"], second["run_id"]]
    refs, remaining = ids.copy(), ids
    if case == "status":
        env.ledger.update_run(ids[1], status="failed")
    elif case == "duplicate":
        refs.insert(1, ids[0][:12])
        remaining = [ids[0], *ids]
    elif case == "unknown":
        refs.insert(1, "missing")
    elif case == "base":
        env.ledger.update_run(ids[1], base_branch="other-base")
    args = ["--timeout", "nan"] if case == "duration" else []
    rows = [env.ledger.get_run(run_id) for run_id in ids]
    approvals = [env.ledger.approvals(run_id) for run_id in ids]
    refs_before = git(env.origin, "show-ref")

    result = env.land_refs(refs, *args)

    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    assert payload == {
        "landed": False,
        "error": payload["error"],
        "runs": [],
        "remaining": remaining,
    }
    assert message in payload["error"]
    assert env.calls() == []
    assert [env.ledger.get_run(run_id) for run_id in ids] == rows
    assert [env.ledger.approvals(run_id) for run_id in ids] == approvals
    assert git(env.origin, "show-ref") == refs_before


@pytest.mark.parametrize("supplied_note", [False, True])
def test_land_series_severe_note_refuses_upfront(env, series, supplied_note):
    ids = [run["run_id"] for run in series]
    args = ["--note", "-"] if supplied_note else []
    if not supplied_note:
        _seed_severe_review(env, ids[1])
    rows = [env.ledger.get_run(rid) for rid in ids]
    approvals = [env.ledger.approvals(rid) for rid in ids]
    local, remote = (git(repo, "show-ref") for repo in (env.project, env.origin))

    result = env.land_refs([ids[0][:12], ids[1]], *args)

    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    error = payload["error"]
    assert payload == {"landed": False, "error": error, "runs": [], "remaining": ids}
    if supplied_note:
        assert error == "--note is only supported when landing one run"
    else:
        assert f"run {ids[1]} has 1 severe finding(s)" in error
        assert f"land it alone with `helmraiser land {ids[1]} --note" in error
    assert env.calls() == []
    assert [env.ledger.get_run(rid) for rid in ids] == rows
    assert [env.ledger.approvals(rid) for rid in ids] == approvals
    assert all(env.ledger.events(rid, types=("land",)) == [] for rid in ids)
    assert git(env.project, "show-ref") == local
    assert git(env.origin, "show-ref") == remote


def test_land_series_overlap_keeps_pending(env, cli_env):  # noqa: F811
    cli_env["max_runs_per_project"] = 2
    middle = "context\n" * 12
    (env.project / "shared.txt").write_text(f"top\n{middle}bottom\n")
    git(env.project, "add", "shared.txt")
    git(env.project, "commit", "-m", "Add shared file")
    git(env.project, "push", "origin", "main")
    before = git(env.origin, "rev-parse", "main")
    first = env.new(
        task_id="first",
        marker="shared.txt",
        content=f"first edit\n{middle}bottom\n",
        paths=("shared.txt",),
    )
    a = first["run_id"]
    approved = invoke("approve", a, "--json", data_dir=env.data)
    assert approved.exit_code == 0, approved.output
    assert json.loads(approved.stdout)["pr_url"] == "https://example.test/pr/1"
    first_head = git(env.origin, "rev-parse", f"refs/heads/{first['branch_name']}")
    assert git(env.origin, "rev-parse", "main") == before

    content = f"top\n{middle}second edit\n"
    second = env.new(task_id="second", marker="shared.txt", content=content, paths=("shared.txt",))
    third = env.new(task_id="third", marker="third.txt", paths=("third.txt",))
    b, c = second["run_id"], third["run_id"]
    branch = f"refs/heads/{second['branch_name']}"
    second_head = git(env.project, "rev-parse", branch)
    # Git can merge these edits: the series refuses because the *path* overlaps.
    assert git(env.project, "merge-tree", "--write-tree", first_head, second_head)
    approvals = env.ledger.approvals(b)
    second_row, third_row = env.ledger.get_run(b), env.ledger.get_run(c)
    worktree = Path(second["worktree_path"])
    worktree_status = git(worktree, "status", "--porcelain")
    ids = [a, b, c]

    result = env.land_refs(ids)

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert not payload["landed"] and payload["remaining"] == [c]
    merged, stopped = payload["runs"]
    assert merged["landed"] and merged["run_id"] == a
    assert _show(env, first)["last_land"]["result"] == "merged"
    assert git(env.origin, "rev-parse", "main") == first_head
    assert stopped["run_id"] == b and not stopped["landed"]
    assert stopped["steps"][-1] == {
        "name": "approve",
        "status": "failed",
        "detail": payload["error"],
    }
    assert "overlapping paths: shared.txt" in payload["error"]
    assert f"helmraiser rework {b} --rebase" in payload["error"]
    assert env.ledger.get_run(b) == second_row and env.ledger.get_run(c) == third_row
    assert second_row["status"] == "awaiting_approval" and not second_row["pr_url"]
    assert (
        env.ledger.approvals(b) == approvals and env.ledger.pending_approval(b)["kind"] == "merge"
    )
    assert git(env.project, "rev-parse", branch) == second_head
    assert git(env.origin, "for-each-ref", branch) == ""
    assert git(worktree, "status", "--porcelain") == worktree_status
    assert (worktree / "shared.txt").read_text() == content
    assert env.ledger.events(b, types=("land",)) == []
    assert sum(call.startswith("pr create ") for call in env.calls()) == 1

    result = env.land_refs(ids, json_output=False)

    assert result.exit_code == 1, result.output
    lines = result.stdout.splitlines()
    assert lines[0] == f"Run {a}" and lines[1].startswith("preflight: ok:")
    assert lines[lines.index(f"Run {b}") + 1].startswith("preflight: ok:")
    assert f"Run {c}" not in lines
    assert lines[-1] == f"Landed: {a}; stopped: {b}; remaining: {c}"


@pytest.mark.parametrize("reworked", [False, True], ids=["new-pr", "open-pr"])
def test_land_series_checks_base_fetched_during_approval(
    env,
    cli_env,  # noqa: F811
    tmp_path,
    monkeypatch,
    fake_pi,
    reworked,
):
    cli_env["max_runs_per_project"] = 2
    middle = "context\n" * 12
    shared = env.project / "shared.txt"
    shared.write_text(f"top\n{middle}bottom\n")
    git(env.project, "add", "shared.txt")
    git(env.project, "commit", "-m", "Add shared file")
    git(env.project, "push", "-u", "origin", "main")
    first = env.new(task_id="first", marker="first.txt", paths=("first.txt",))
    content = f"run edit\n{middle}bottom\n"
    second = env.new(task_id="second", marker="shared.txt", content=content, paths=("shared.txt",))
    a, b = first["run_id"], second["run_id"]
    if reworked:
        result = invoke("approve", b, "--json", data_dir=env.data)
        assert result.exit_code == 0, result.output
        url = json.loads(result.stdout)["pr_url"]
        result = invoke("rework", b, "--note", "revise the edit", "--json", data_dir=env.data)
        assert result.exit_code == 0, result.output
        content = f"reworked edit\n{middle}bottom\n"
        fake_pi.write_script(
            {
                "sessions": {
                    "*-implement": {"text": "Revised", "files": [["shared.txt", content]]},
                    "*-review*": {"text": REVIEW_PASS},
                }
            }
        )
        result = invoke("work", "--once", "--json", data_dir=env.data)
        assert result.exit_code == 0, result.output
    pending = env.ledger.pending_approval(b)
    assert pending and pending["kind"] == "merge"
    events = env.ledger.events(b, types=("land", "delivered"))
    branch = f"refs/heads/{second['branch_name']}"
    head = git(env.project, "rev-parse", branch)
    if reworked:
        published_head = git(env.origin, "rev-parse", branch)
        assert head != published_head
    worktree = Path(second["worktree_path"])
    writer = tmp_path / "writer"
    git(tmp_path, "clone", "--branch", "main", str(env.origin), str(writer))
    git(writer, "config", "user.name", "Test")
    git(writer, "config", "user.email", "test@example.com")
    require_current_base = WorktreeManager.require_current_base

    def sync(manager, base):
        if env.ledger.get_run(a)["status"] == "landed":
            # The initial overlap guard has already fetched the first run's head.
            git(writer, "pull", "--ff-only")
            (writer / "shared.txt").write_text(f"top\n{middle}upstream edit\n")
            git(writer, "commit", "-am", "Change the same file upstream")
            git(writer, "push", "origin", "main")
        return require_current_base(manager, base)

    monkeypatch.setattr(WorktreeManager, "require_current_base", sync)
    result = env.land_refs([a, b])

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    first_result, stopped = payload["runs"]
    assert first_result["run_id"] == a and first_result["landed"]
    assert not payload["landed"] and payload["remaining"] == []
    assert stopped["run_id"] == b and stopped["steps"][-1]["name"] == "approve"
    assert "overlapping paths: shared.txt" in stopped["error"]
    assert f"helmraiser rework {b} --rebase" in stopped["error"]
    advanced = git(writer, "rev-parse", "HEAD")
    assert git(writer, "rev-parse", "HEAD^") == first_result["head"]
    assert git(env.project, "rev-parse", "main") == git(env.origin, "rev-parse", "main") == advanced
    assert git(env.project, "merge-tree", "--write-tree", advanced, head)
    assert env.ledger.pending_approval(b) == pending
    row = env.ledger.get_run(b)
    assert row["status"] == "awaiting_approval"
    assert git(env.project, "rev-parse", branch) == head
    assert (worktree / "shared.txt").read_text() == content
    if reworked:
        assert row["pr_url"] == url
        assert git(env.origin, "rev-parse", branch) == published_head
    else:
        assert not row["pr_url"]
        assert git(env.origin, "for-each-ref", branch) == ""
        assert events == []
    assert env.ledger.events(b, types=("land", "delivered")) == events
    assert sum(call.startswith("pr create ") for call in env.calls()) == (2 if reworked else 1)


def test_land_series_first_ci_failure(env, series):
    first, second = series
    a, b = first["run_id"], second["run_id"]
    base = git(env.origin, "rev-parse", "main")
    branch = f"refs/heads/{second['branch_name']}"
    second_head = git(env.project, "rev-parse", branch)
    second_row = env.ledger.get_run(b)
    pending = env.ledger.pending_approval(b)
    env.checks.write_text("1|checks failed\n")

    result = env.land_refs([a, b], "--no-ci")

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert not payload["landed"] and payload["remaining"] == [b]
    (stopped,) = payload["runs"]
    assert stopped["run_id"] == a and not stopped["landed"]
    assert stopped["steps"][-1] == {"name": "ci", "status": "failed", "detail": payload["error"]}
    assert "checks failed" in payload["error"]
    assert git(env.origin, "rev-parse", "main") == base
    create, view, check = env.calls()
    assert create.startswith(f"pr create --base main --head {first['branch_name']} ")
    assert view == "pr view https://example.test/pr/1 --json headRefOid"
    assert check == "pr checks https://example.test/pr/1"
    assert env.ledger.get_run(b) == second_row and env.ledger.pending_approval(b) == pending
    assert git(env.project, "rev-parse", branch) == second_head
    assert git(env.origin, "for-each-ref", branch) == ""


def test_land_series_hold(env, series, fake_lb):
    ids = [run["run_id"] for run in series]
    approvals = [env.ledger.approvals(run_id) for run_id in ids]
    refs_before = git(env.origin, "show-ref")
    holds = [{"id": "hold-1", "title": "Tunnel open", "release": "close tunnel", "until": None}]
    fake_lb.write_script({"check#merge": {"exit": 3, "stdout": json.dumps(holds)}})

    result = env.land_refs(ids)

    assert result.exit_code == 3, result.output
    payload = json.loads(result.stdout)
    assert not payload["landed"] and payload["remaining"] == ids[1:]
    (stopped,) = payload["runs"]
    assert stopped["run_id"] == ids[0] and stopped["holds"] == holds
    assert stopped["steps"][-1] == {
        "name": "leeboard",
        "status": "blocked",
        "detail": payload["error"],
    }
    assert env.calls() == []
    assert [env.ledger.approvals(run_id) for run_id in ids] == approvals
    assert git(env.origin, "show-ref") == refs_before


def test_land_series_refreshes_eligibility(env, series, monkeypatch):
    first, second = series
    a, b = first["run_id"], second["run_id"]
    pending = env.ledger.pending_approval(b)
    real_wait = landing.wait_for_checks

    def wait(*args, **kwargs):
        env.ledger.decide_approval(pending["id"], "superseded")
        env.ledger.record_approval(b, "scope", "pending")
        return real_wait(*args, **kwargs)

    monkeypatch.setattr(landing, "wait_for_checks", wait)
    branch = f"refs/heads/{second['branch_name']}"
    second_head = git(env.project, "rev-parse", branch)
    result = env.land_refs([a, b])

    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    assert not payload["landed"] and payload["remaining"] == []
    merged, stopped = payload["runs"]
    assert merged["run_id"] == a and merged["landed"]
    assert git(env.origin, "rev-parse", "main") == merged["head"]
    assert stopped == {"run_id": b, "landed": False, "error": payload["error"], "steps": []}
    assert "pending approval scope, not merge" in payload["error"]
    assert env.ledger.pending_approval(b)["kind"] == "scope"
    assert not env.ledger.get_run(b)["pr_url"]
    assert env.ledger.events(b, types=("land",)) == []
    assert all(second["branch_name"] not in call and "/pr/2" not in call for call in env.calls())
    assert git(env.project, "rev-parse", branch) == second_head
    assert git(env.origin, "for-each-ref", branch) == ""


@pytest.mark.parametrize("case", ["project", "late-project", "global"])
def test_land_series_reports_malformed_config(env, series, monkeypatch, case):
    ids = [run["run_id"] for run in series]
    approvals = [env.ledger.approvals(run_id) for run_id in ids]
    config = env.project / ".helmraiser" / "project.toml"
    original = git(env.origin, "rev-parse", "main")
    if case == "global":
        config = global_config.CONFIG_FILE
        config.parent.mkdir(exist_ok=True)
        config.write_text("{")
        monkeypatch.setattr(commands, "load_config", global_config.load_config)
    elif case == "project":
        config.write_text("[defaults\n")
    else:
        real_wait = landing.wait_for_checks

        def wait(*args, **kwargs):
            config.write_text("[defaults\n")
            return real_wait(*args, **kwargs)

        monkeypatch.setattr(landing, "wait_for_checks", wait)

    result = env.land_refs([run_id[:12] for run_id in ids])

    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    assert not payload["landed"] and str(config) in payload["error"]
    if case != "late-project":
        assert payload["runs"] == [] and payload["remaining"] == ids
        assert git(env.origin, "rev-parse", "main") == original
        human = env.land_refs(ids, json_output=False)
        assert human.exit_code == 2 and f"Error: {payload['error']}" in human.stdout
        assert human.stdout.splitlines()[-1] == (
            f"Landed: none; stopped: none; remaining: {', '.join(ids)}"
        )
        single = env.land_refs(ids[:1])
        assert isinstance(single.exception, ValueError) and str(config) in str(single.exception)
        assert env.calls() == []
    else:
        first, stopped = payload["runs"]
        assert first["run_id"] == ids[0] and first["landed"]
        assert git(env.origin, "rev-parse", "main") == first["head"]
        assert stopped == {
            "run_id": ids[1],
            "landed": False,
            "error": payload["error"],
            "steps": [],
        }
        assert payload["remaining"] == []
        assert sum(call.startswith("pr create ") for call in env.calls()) == 1
    assert env.ledger.approvals(ids[1]) == approvals[1]
    assert env.ledger.events(ids[1], types=("land",)) == []


def test_land_series_resumes_after_stop(env, series):
    ids = [run["run_id"] for run in series]
    env.checks.write_text("0|passed\n1|second failed\n")
    result = env.land_refs(ids)
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert not payload["landed"] and payload["remaining"] == []
    merged, stopped = payload["runs"]
    assert merged["run_id"] == ids[0] and merged["landed"]
    assert stopped["run_id"] == ids[1] and not stopped["landed"]
    assert stopped["steps"][-1]["name"] == "ci" and "second failed" in stopped["error"]
    assert git(env.origin, "rev-parse", "main") == merged["head"]
    approvals = [env.ledger.approvals(run_id) for run_id in ids]
    calls_before = len(env.calls())
    env.checks.write_text("0|passed\n")

    result = env.land_refs(ids)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["landed"] and payload["remaining"] == []
    assert [run["run_id"] for run in payload["runs"]] == ids
    assert [run["pr_url"] for run in payload["runs"]] == [
        "https://example.test/pr/1",
        "https://example.test/pr/2",
    ]
    assert [call for call in env.calls()[calls_before:] if "/pr/1" in call] == [
        "pr view https://example.test/pr/1 --json state"
    ]
    assert sum(call.startswith("pr create ") for call in env.calls()) == 2
    assert [env.ledger.approvals(run_id) for run_id in ids] == approvals
    for path in ("first.txt", "second.txt"):
        assert git(env.origin, "show", f"main:{path}") == "ok"
