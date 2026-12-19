"""CLI intake acceptance checks against temporary Git repositories."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from helmraiser.cli import app, commands, supervisor
from helmraiser.cli.supervisor import code_version as resolve_code_version
from helmraiser.code_snapshot import PACKAGE_PATH, SNAPSHOT_ENV, SOURCE_REPO_ENV
from helmraiser.ledger.db import Ledger
from helmraiser.loop import intake
from helmraiser.task.loader import load_task
from helmraiser.task.model import VerifyStep
from helmraiser.utils.markdown import parse_frontmatter
from tests.loop.conftest import FakeClock
from tests.mocks.scripted_pi_adapter import ScriptedPiAdapter

DRAFT = """---
id: fix-widget
title: Fix the widget
project: {project}
status: draft
policy: review
verify:
  - name: tests
    run: echo verify
    timeout: 12
evidence:
  - name: evidence
    run: echo evidence
    timeout: 34
    artifacts: [out.txt]
    criteria: works
---
Make the widget work.
"""


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


OMIT_METADATA = object()
LAB_PLACEMENT = {
    "name": "lab",
    "seconds": 1.5,
    "timings": {"sync": 0.4, "setup": 0.2, "services": 0.1, "steps": 0.6},
}


@dataclass
class Preflight:
    calls: list[tuple[str, str, list[VerifyStep]]] = field(default_factory=list)
    error: str | None = None
    exit_code: int = 0
    output: str = "regression marker"
    tail: str = "shown output"
    host: object = OMIT_METADATA
    wait: object = OMIT_METADATA
    tasks: list[str | None] = field(default_factory=list)

    def run(
        self,
        repo: Path,
        steps: list[VerifyStep],
        *,
        config,
        data_dir,
        ref: str,
        task: str | None,
        wait: bool,
        on_wait,
        on_admitted,
    ) -> dict:
        if on_admitted is not None:
            on_admitted()
        head = git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
        self.calls.append((ref, head, steps))
        self.tasks.append(task)
        return {
            "head": head,
            **({"host": self.host} if self.host is not OMIT_METADATA else {}),
            **({"wait": self.wait} if self.wait is not OMIT_METADATA else {}),
            "error": self.error,
            "commands": [
                {
                    "name": step.name,
                    "command": step.run,
                    "red_on_base": step.red_on_base,
                    "red_output": step.red_output,
                    "exit_code": self.exit_code if index == 0 else 0,
                    "seconds": 0.25,
                    "output": self.output,
                    "tail": self.tail,
                    "hints": [],
                }
                for index, step in enumerate(steps)
                if self.error is None
            ],
        }


@pytest.fixture
def draft(tmp_project: Path) -> Path:
    path = tmp_project / "intake.md"
    path.write_text(DRAFT.format(project=tmp_project), encoding="utf-8")
    return path


@pytest.fixture
def preflight(monkeypatch, configured_config) -> Preflight:
    stub = Preflight()
    monkeypatch.setattr(commands, "load_config", lambda: configured_config)
    monkeypatch.setattr(commands, "get_intake_adapter", lambda _: ScriptedPiAdapter({}))
    monkeypatch.setattr(intake, "run_preflight_steps", stub.run)
    monkeypatch.setattr(supervisor, "code_version", lambda: supervisor.CodeVersion("abc", "tree"))
    return stub


@pytest.fixture
def cache_clock(monkeypatch) -> FakeClock:
    clock = FakeClock()
    monkeypatch.setattr(intake, "time", clock)
    return clock


def invoke(draft: Path, data_dir: Path, *options: str) -> Result:
    return CliRunner().invoke(app, ["intake", str(draft), "--data-dir", str(data_dir), *options])


def check(draft: Path, data_dir: Path, *options: str) -> dict:
    result = invoke(draft, data_dir, "--check", "--json", *options)
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_passing_check_stores_normalized_result(
    draft, data_dir, preflight, tmp_project, cache_clock
):
    payload = check(draft, data_dir)

    head = git(tmp_project, "rev-parse", "HEAD")
    assert preflight.calls == [
        (
            "HEAD",
            head,
            [VerifyStep("tests", "echo verify", 12), VerifyStep("evidence", "echo evidence", 34)],
        )
    ]
    (entry,) = (data_dir / "intake-checks").glob("*.json")
    stored = json.loads(entry.read_text())
    assert stored == {
        "commit": head,
        "created_at": cache_clock.now,
        "result": {
            **payload["check"],
            "steps": [{**step, "tail": ""} for step in payload["check"]["steps"]],
        },
    }
    assert "reused" not in payload["check"]


@pytest.mark.parametrize(
    "wait_metadata", [{"seconds": 0.25, "reason": "project", "holder": None}, None]
)
def test_preflight_cap_fresh_wait_is_not_cached(
    draft, data_dir, preflight, configured_config, monkeypatch, wait_metadata
):
    preflight.wait = wait_metadata
    spec = load_task(draft, configured_config)
    options = {"config": configured_config, "data_dir": data_dir}
    fresh = intake.check_acceptance(spec, **options)
    assert fresh["wait"] == wait_metadata and "reused" not in fresh
    (entry,) = (data_dir / "intake-checks").glob("*.json")
    stored = json.loads(entry.read_text())
    assert set(stored["result"]) == {"summary", "error", "steps"}
    checked = intake.run_acceptance_check(spec, **options)
    assert checked.payload is not None and checked.payload["wait"] == wait_metadata
    assert set(checked.result) == {"summary", "error", "steps"}
    assert preflight.tasks == ["fix-widget", "fix-widget"]

    def must_not_run(*args, **kwargs):
        pytest.fail("a cached check has no slot to contend for")

    monkeypatch.setattr(intake, "run_preflight_steps", must_not_run)
    reused = intake.check_acceptance(spec, wait=False, **options)
    assert "reused" in reused and "wait" not in reused
    assert reused == {**stored["result"], "reused": reused["reused"]}


@pytest.mark.parametrize("failure", ["command", "preflight"])
def test_failed_check_is_not_stored(draft, data_dir, preflight, failure):
    if failure == "command":
        preflight.exit_code = 1
    else:
        preflight.error = "setup: exit 1"

    for _ in range(2):
        result = invoke(draft, data_dir, "--check", "--json")
        assert result.exit_code == 2, result.output
        assert json.loads(result.output)["check"]["summary"] == "fail(1)"
        assert not list((data_dir / "intake-checks").glob("*.json"))
    assert len(preflight.calls) == 2


def declare_red_on_base(draft: Path) -> None:
    draft.write_text(
        draft.read_text().replace(
            "    timeout: 12\n",
            "    timeout: 12\n    red_on_base: true\n    red_output: regression marker\n",
        )
    )


@pytest.mark.parametrize("classification", ["green", "expected red"])
def test_check_then_check_yes_reuses_and_queues(
    draft, data_dir, preflight, classification, cache_clock, monkeypatch
):
    if classification == "expected red":
        declare_red_on_base(draft)
        preflight.exit_code = 1
    original = draft.read_bytes()
    fresh = check(draft, data_dir)["check"]
    assert fresh["summary"] == classification
    assert "reused" not in fresh
    _, head, _ = preflight.calls[0]
    reused = {
        "created_at": datetime.fromtimestamp(cache_clock.now, UTC).isoformat(),
        "commit": head,
    }
    cache_clock.advance(60)
    # A docs-only Helmraiser commit doesn't change the package tree.
    monkeypatch.setattr(supervisor, "code_version", lambda: supervisor.CodeVersion("def", "tree"))

    preview = check(draft, data_dir)
    assert preview["check"] == {
        **fresh,
        "steps": [{**step, "tail": ""} for step in fresh["steps"]],
        "reused": reused,
    }
    assert preview["status"] == "draft"
    assert draft.read_bytes() == original
    assert not (data_dir / "helmraiser.db").exists()

    queued = check(draft, data_dir, "--yes")
    assert queued["check"] == preview["check"]
    assert queued["status"] == "queued"
    assert len(preflight.calls) == 1
    saved = parse_frontmatter(draft.read_text())["frontmatter"]
    assert saved["status"] == "queued"
    assert saved["intake"]["approved_at"]
    assert Ledger(data_dir / "helmraiser.db").get_task(queued["task_id"])["status"] == "queued"


PROJECT_VERIFY = '[[verify]]\nname = "import-weight"\nrun = "echo project"\n'
EXTRA_PROJECT_VERIFY = '[[verify]]\nname = "lint"\nrun = "echo lint"\n'


def test_project_verify_is_checked_but_not_saved(draft, data_dir, preflight, tmp_project):
    project_config = tmp_project / ".helmraiser" / "project.toml"
    project_config.parent.mkdir()
    project_config.write_text(
        '[[verify]]\nname = "tests"\nrun = "false"\n' + PROJECT_VERIFY + "timeout = 56\n"
    )
    own_steps = parse_frontmatter(draft.read_text())["frontmatter"]["verify"]

    preview = check(draft, data_dir)
    assert preview["status"] == "draft"
    assert "reused" not in preview["check"]
    queued = check(draft, data_dir, "--yes")

    assert queued["status"] == "queued"
    assert "reused" in queued["check"]
    assert preflight.calls == [
        (
            "HEAD",
            git(tmp_project, "rev-parse", "HEAD"),
            [
                VerifyStep("tests", "echo verify", 12),
                VerifyStep("import-weight", "echo project", 56),
                VerifyStep("evidence", "echo evidence", 34),
            ],
        )
    ]
    assert parse_frontmatter(draft.read_text())["frontmatter"]["verify"] == own_steps
    snapshot = Ledger(data_dir / "helmraiser.db").get_task(queued["task_id"])["snapshot"]
    assert parse_frontmatter(snapshot)["frontmatter"]["verify"] == own_steps


@pytest.mark.parametrize(
    "changed", ["verify", "evidence", "base", "setup", "env", "code tree", "project_verify"]
)
def test_changed_inputs_run_again(draft, data_dir, preflight, changed, tmp_project, monkeypatch):
    project_config = tmp_project / ".helmraiser" / "project.toml"
    if changed == "base":
        git(tmp_project, "branch", "intake-base")
        draft.write_text(
            draft.read_text().replace("policy: review", "policy: review\nbase: intake-base")
        )
    elif changed in ("setup", "env"):
        project_config.parent.mkdir()
        project_config.write_text(
            '[defaults]\nsetup = "echo init"\n[defaults.env]\nMODE = "test"\n'
        )
    elif changed == "project_verify":
        project_config.parent.mkdir()
        project_config.write_text(PROJECT_VERIFY)
    check(draft, data_dir)
    assert len(preflight.calls) == 1

    if changed in ("verify", "evidence"):
        draft.write_text(draft.read_text().replace(f"echo {changed}", f"echo new {changed}"))
    elif changed == "base":
        ref, head, _ = preflight.calls[0]
        assert ref == "refs/heads/intake-base"
        tree = git(tmp_project, "rev-parse", f"{head}^{{tree}}")
        new_head = git(tmp_project, "commit-tree", tree, "-p", head, "-m", "Advance the base")
        git(tmp_project, "update-ref", ref, new_head)
        assert git(tmp_project, "rev-parse", "HEAD") == head
    elif changed in ("setup", "env"):
        old, new = ("echo init", "echo setup") if changed == "setup" else ('"test"', '"new"')
        project_config.write_text(project_config.read_text().replace(old, new))
    elif changed == "project_verify":
        assert "reused" in check(draft, data_dir)["check"]
        updated_project_verify = PROJECT_VERIFY.replace("echo project", "echo updated")
        project_config.write_text(updated_project_verify)
    else:
        monkeypatch.setattr(
            supervisor, "code_version", lambda: supervisor.CodeVersion("def", "new")
        )

    assert "reused" not in check(draft, data_dir)["check"]
    assert len(preflight.calls) == 2
    if changed == "base":
        assert preflight.calls[1][:2] == (ref, new_head)
    elif changed == "project_verify":
        first = VerifyStep("import-weight", "echo updated")
        second = VerifyStep("lint", "echo lint")
        head = git(tmp_project, "rev-parse", "HEAD")
        task_step = VerifyStep("tests", "echo verify", 12)
        evidence_step = VerifyStep("evidence", "echo evidence", 34)
        assert preflight.calls[-1] == ("HEAD", head, [task_step, first, evidence_step])
        for count, (body, steps) in enumerate(
            (
                (updated_project_verify + EXTRA_PROJECT_VERIFY, [first, second]),
                (EXTRA_PROJECT_VERIFY + updated_project_verify, [second, first]),
                (EXTRA_PROJECT_VERIFY, [second]),
            ),
            start=3,
        ):
            project_config.write_text(body)
            assert "reused" not in check(draft, data_dir)["check"]
            assert len(preflight.calls) == count
            assert preflight.calls[-1] == ("HEAD", head, [task_step, *steps, evidence_step])


@pytest.mark.parametrize("snapshot_available", [True, False])
def test_snapshot_does_not_borrow_pass_from_source_head(
    draft, data_dir, preflight, tmp_path, git_init, monkeypatch, snapshot_available
):
    source = tmp_path / "helmraiser-source"
    source.mkdir()
    git_init(source)
    package = source / PACKAGE_PATH / "__init__.py"
    package.parent.mkdir(parents=True)
    package.write_text("# snapshot package\n")
    git(source, "add", PACKAGE_PATH)
    git(source, "commit", "-m", "Code snapshot")
    snapshot = git(source, "rev-parse", "HEAD")
    package.write_text("# newer package\n")
    git(source, "commit", "-am", "Advance source checkout")
    assert git(source, "rev-parse", f"{snapshot}:{PACKAGE_PATH}") != git(
        source, "rev-parse", f"HEAD:{PACKAGE_PATH}"
    )
    monkeypatch.setenv(SOURCE_REPO_ENV, str(source))
    monkeypatch.setattr(supervisor, "code_version", resolve_code_version)
    check(draft, data_dir)
    assert "reused" in check(draft, data_dir)["check"]

    monkeypatch.setenv(SNAPSHOT_ENV, snapshot if snapshot_available else "0" * len(snapshot))
    assert "reused" not in check(draft, data_dir)["check"]
    assert len(preflight.calls) == 2
    assert ("reused" in check(draft, data_dir)["check"]) is snapshot_available
    assert len(preflight.calls) == (2 if snapshot_available else 3)
    assert len(list((data_dir / "intake-checks").glob("*.json"))) == (
        2 if snapshot_available else 1
    )


@pytest.mark.parametrize(
    "env_config",
    [
        '[defaults.env]\nMODE = "$CHECK_MODE"\nROOT = "${HELMRAISER_WORKTREE}"\n',
        '[[services]]\nname = "db"\nimage = "test-db"\nport = 5432\n'
        'env = { MODE = "$CHECK_MODE", ROOT = "${HELMRAISER_WORKTREE}" }\n',
    ],
    ids=["project env", "service env"],
)
def test_reuse_tracks_expanded_host_env(
    draft, data_dir, preflight, tmp_project, monkeypatch, env_config
):
    project_config = tmp_project / ".helmraiser" / "project.toml"
    project_config.parent.mkdir()
    project_config.write_text(env_config)
    monkeypatch.setenv("CHECK_MODE", "a")
    monkeypatch.setenv("HELMRAISER_WORKTREE", "/original-host-worktree")
    first = check(draft, data_dir)["check"]
    assert first["summary"] == "green"
    assert "reused" not in first

    monkeypatch.setenv("CHECK_MODE", "b")
    assert "reused" not in check(draft, data_dir)["check"]
    assert len(preflight.calls) == 2

    monkeypatch.setenv("CHECK_MODE", "a")
    # Preflight supplies its own HELMRAISER_WORKTREE regardless of the host value.
    monkeypatch.setenv("HELMRAISER_WORKTREE", "/different-host-worktree")
    assert "reused" in check(draft, data_dir)["check"]
    assert len(preflight.calls) == 2


@pytest.mark.parametrize(
    "project_toml",
    [
        '[defaults]\nsetup = "echo setup"\n[setup]\nwrite = ["$CACHE_ROOT"]\n',
        '[defaults]\nworktree_dir = "$CACHE_ROOT/worktrees"\n',
    ],
    ids=["setup write root", "worktree directory"],
)
def test_reuse_tracks_resolved_paths(
    draft, data_dir, preflight, tmp_project, monkeypatch, project_toml
):
    project_config = tmp_project / ".helmraiser" / "project.toml"
    project_config.parent.mkdir()
    project_config.write_text(project_toml)
    monkeypatch.setenv("CACHE_ROOT", str(tmp_project / "first"))
    assert check(draft, data_dir)["check"]["summary"] == "green"

    monkeypatch.setenv("CACHE_ROOT", str(tmp_project / "second"))
    preflight.error = "could not prepare the worktree"
    queued = invoke(draft, data_dir, "--check", "--yes", "--json")
    assert queued.exit_code == 2, queued.output
    assert len(preflight.calls) == 2
    assert not (data_dir / "helmraiser.db").exists()

    monkeypatch.setenv("CACHE_ROOT", str(tmp_project / "first"))
    assert "reused" in check(draft, data_dir)["check"]
    assert len(preflight.calls) == 2


def test_setup_write_root_depending_on_run_stays_uncached(draft, data_dir, preflight, tmp_project):
    project_config = tmp_project / ".helmraiser" / "project.toml"
    project_config.parent.mkdir()
    project_config.write_text(
        '[defaults]\nsetup = "echo setup"\n[defaults.env]\nCACHE = "$HELMRAISER_WORKTREE/cache"\n'
        '[setup]\nwrite = ["${CACHE}/nested"]\n'
    )

    for _ in range(2):
        assert "reused" not in check(draft, data_dir)["check"]
    assert len(preflight.calls) == 2
    assert not (data_dir / "intake-checks").exists()


def test_passing_step_output_is_not_cached(draft, data_dir, preflight, tmp_project, monkeypatch):
    project_config = tmp_project / ".helmraiser" / "project.toml"
    project_config.parent.mkdir()
    project_config.write_text(
        '[defaults.env]\nAPI_TOKEN = "private-prefix-${HELMRAISER_BASE_SHA}"\n'
    )
    monkeypatch.delenv("HELMRAISER_BASE_SHA", raising=False)
    head = git(tmp_project, "rev-parse", "HEAD")
    preflight.tail = f"API_TOKEN=private-prefix-{head}"

    checked = check(draft, data_dir)["check"]
    assert checked["summary"] == "green"
    assert checked["steps"][0]["tail"] == preflight.tail
    assert "reused" not in checked
    (entry,) = (data_dir / "intake-checks").glob("*.json")
    stored = entry.read_text()
    assert "private-prefix" not in stored
    assert [step["tail"] for step in json.loads(stored)["result"]["steps"]] == ["", ""]

    reused = check(draft, data_dir)["check"]
    assert "reused" in reused
    assert [step["tail"] for step in reused["steps"]] == ["", ""]
    assert len(preflight.calls) == 1


@pytest.mark.parametrize("changed", ["draft", "checkout HEAD"])
def test_changed_implicit_red_inputs_expose_failure(
    draft, data_dir, preflight, tmp_project, changed
):
    candidate = "tests/new.py"
    git(tmp_project, "branch", "intake-base")
    original = draft.read_text().replace("policy: review", "policy: review\nbase: intake-base")
    draft.write_text(f"{original}\nCreate `{candidate}`.\n")
    preflight.exit_code = 1
    preflight.output = f"ERROR: file or directory not found: {candidate}"
    assert check(draft, data_dir)["check"]["summary"] == "expected red"
    assert "reused" in check(draft, data_dir)["check"]

    if changed == "draft":
        draft.write_text(original)
    else:
        new_file = tmp_project / candidate
        new_file.parent.mkdir()
        new_file.touch()
        git(tmp_project, "add", candidate)
        git(tmp_project, "commit", "-m", "Add the candidate on the checkout branch")

    result = invoke(draft, data_dir, "--check", "--yes", "--json")
    assert result.exit_code == 2, result.output
    checked = json.loads(result.output)["check"]
    assert checked["steps"][0]["class"] == "fail"
    assert "reused" not in checked
    assert len(preflight.calls) == 2
    assert preflight.calls[0][:2] == preflight.calls[1][:2]
    assert not (data_dir / "helmraiser.db").exists()


def test_expired_entry_runs_again_and_prunes_other_old_entries(
    draft, data_dir, preflight, cache_clock
):
    check(draft, data_dir)
    (entry,) = (data_dir / "intake-checks").glob("*.json")
    old = entry.with_name("0" * 64 + ".json")
    unrelated = entry.with_name("unrelated.json")
    for path in (old, unrelated):
        path.write_bytes(entry.read_bytes())
    cache_clock.advance(24 * 60 * 60)

    assert "reused" not in check(draft, data_dir)["check"]
    assert len(preflight.calls) == 2
    assert json.loads(entry.read_text())["created_at"] == cache_clock.now
    assert not old.exists()
    assert unrelated.exists()


@pytest.mark.parametrize(
    ("bad", "declared_red"),
    [
        ("broken JSON", False),
        ("incomplete result", False),
        ("unexpected stored tail", False),
        ("green with nonzero exit", False),
        ("expected red without candidate files", False),
        ("expected red with zero exit", True),
        ("expected red without exit", True),
        ("expected red with sandbox hint", True),
        ("green for declared red", True),
        ("unreadable", False),
    ],
)
def test_bad_entry_runs_again(draft, data_dir, preflight, bad, declared_red):
    if declared_red:
        declare_red_on_base(draft)
        preflight.exit_code = 1
    check(draft, data_dir)
    (entry,) = (data_dir / "intake-checks").glob("*.json")
    if bad == "broken JSON":
        entry.write_text("{")
    elif bad == "unreadable":
        entry.unlink()
        entry.mkdir()
    else:
        stored = json.loads(entry.read_text())
        step = stored["result"]["steps"][0]
        if bad == "incomplete result":
            del step["tail"]
        elif bad == "unexpected stored tail":
            step["tail"] = "unexpected output"
        elif bad == "green with nonzero exit":
            step["exit_code"] = 1
        elif bad == "expected red without candidate files":
            step["exit_code"] = 1
            stored["result"]["summary"] = step["class"] = "expected red"
        elif bad == "expected red with sandbox hint":
            step["hint"] = "Sandbox denied access"
        else:
            step["exit_code"] = None if bad == "expected red without exit" else 0
            if bad == "green for declared red":
                stored["result"]["summary"] = step["class"] = "green"
        entry.write_text(json.dumps(stored))

    # The malformed entry must neither queue the task nor survive a failed refresh.
    preflight.exit_code = 0 if declared_red else 1
    result = invoke(draft, data_dir, "--check", "--yes", "--json")
    assert result.exit_code == 2, result.output
    assert json.loads(result.output)["check"]["error"] is None
    assert len(preflight.calls) == 2
    assert not (data_dir / "helmraiser.db").exists()
    if bad != "unreadable":
        assert not entry.exists()

    preflight.exit_code = 1 if declared_red else 0
    assert "reused" not in check(draft, data_dir)["check"]
    assert len(preflight.calls) == 3


def test_missing_code_version_runs_uncached(draft, data_dir, preflight, monkeypatch):
    monkeypatch.setattr(supervisor, "code_version", lambda: None)
    for _ in range(2):
        assert "reused" not in check(draft, data_dir)["check"]
    assert len(preflight.calls) == 2
    assert not (data_dir / "intake-checks").exists()


@pytest.mark.parametrize("changed", ["base", "setup", "project_verify"])
def test_inputs_changing_during_preflight_do_not_publish(
    draft, data_dir, preflight, tmp_project, monkeypatch, changed
):
    def run(repo, steps, **kwargs):
        if changed == "base":
            git(repo, "commit", "--allow-empty", "-m", "Move HEAD before preflight resolves it")
        payload = preflight.run(repo, steps, **kwargs)
        if changed in ("setup", "project_verify"):
            config = tmp_project / ".helmraiser" / "project.toml"
            config.parent.mkdir()
            config.write_text(
                '[defaults]\nsetup = "echo new setup"\n' if changed == "setup" else PROJECT_VERIFY
            )
        return payload

    monkeypatch.setattr(intake, "run_preflight_steps", run)
    assert check(draft, data_dir)["check"]["summary"] == "green"
    assert not (data_dir / "intake-checks").exists()


@pytest.fixture
def verify_opt_in(configured_config, tmp_project, tmp_path):
    configured_config["hosts"] = {
        name: {"ssh": f"dev@{name}", "root": str(tmp_path / name)} for name in ("lab", "second")
    }
    stages = {"verify": ["lab"]}
    configured_config["remote_projects"] = {str(tmp_project): stages}
    return stages


@pytest.mark.parametrize(
    ("before", "after", "reuse"),
    [
        ({}, {"verify": ["lab"]}, False),
        ({"verify": ["lab"]}, {}, False),
        ({"verify": ["lab"]}, {"verify": ["second"]}, False),
        ({"verify": ["lab", "second"]}, {"verify": ["second", "lab"]}, False),
        ({}, {"evidence": ["second"]}, True),
    ],
    ids=["enabling", "disabling", "replacing", "reordering", "evidence-only"],
)
def test_remote_checks_host_order_is_part_of_cache_key(
    draft, data_dir, preflight, verify_opt_in, before, after, reuse
):
    verify_opt_in.clear()
    verify_opt_in.update(before)
    assert "reused" not in check(draft, data_dir)["check"]
    assert "reused" in check(draft, data_dir)["check"]

    verify_opt_in.clear()
    verify_opt_in.update(after)
    assert ("reused" in check(draft, data_dir)["check"]) is reuse
    assert len(preflight.calls) == (1 if reuse else 2)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ssh", "dev@replacement"),
        ("port", 2222),
        ("root", "/other-root"),
        ("identity", "/other-key"),
    ],
)
def test_remote_checks_replaced_endpoint_cannot_reuse_pass(
    draft, data_dir, preflight, verify_opt_in, configured_config, field, value
):
    preflight.host = LAB_PLACEMENT
    assert "reused" not in check(draft, data_dir)["check"]
    assert "reused" in check(draft, data_dir)["check"]
    registry = configured_config["hosts"]
    registry["lab"] = {**registry["lab"], field: value}

    queued = check(draft, data_dir, "--yes")
    assert queued["status"] == "queued"
    assert queued["check"]["host"] == LAB_PLACEMENT
    assert "reused" not in queued["check"]
    assert len(preflight.calls) == 2


@pytest.mark.parametrize("change", ["patterns", "add", "move", "delete", "rename"])
def test_remote_checks_reuse_tracks_synced_refs(
    draft, data_dir, preflight, verify_opt_in, tmp_project, change
):
    config = tmp_project / ".helmraiser" / "project.toml"
    config.parent.mkdir()
    config.write_text('[remote]\nrefs = ["refs/remotes/origin/release/*"]\n')
    ref = "refs/remotes/origin/release/stable/v1"
    head = git(tmp_project, "rev-parse", "HEAD")
    if change != "add":
        git(tmp_project, "update-ref", ref, head)
    preflight.host = LAB_PLACEMENT
    assert check(draft, data_dir)["check"]["host"] == LAB_PLACEMENT
    git(tmp_project, "update-ref", "refs/remotes/origin/unrelated", head)
    assert "reused" in check(draft, data_dir)["check"]

    if change == "patterns":
        # No matching tags: the configured patterns themselves must still affect reuse.
        config.write_text('[remote]\nrefs = ["refs/remotes/origin/release/*", "refs/tags/*"]\n')
    elif change == "add":
        git(tmp_project, "update-ref", ref, head)
    elif change == "move":
        tip = git(tmp_project, "commit-tree", "HEAD^{tree}", "-p", head, "-m", "Release")
        git(tmp_project, "update-ref", ref, tip)
    else:
        git(tmp_project, "update-ref", "-d", ref)
        if change == "rename":
            git(tmp_project, "update-ref", f"{ref}-renamed", head)
    assert git(tmp_project, "rev-parse", "HEAD") == head

    preflight.exit_code = 1
    queued = invoke(draft, data_dir, "--check", "--yes", "--json")
    assert queued.exit_code == 2, queued.output
    assert json.loads(queued.output)["check"]["summary"] == "fail(1)"
    assert len(preflight.calls) == 2
    assert not (data_dir / "helmraiser.db").exists()


def test_remote_checks_ref_change_during_preflight_does_not_publish(
    draft, data_dir, preflight, verify_opt_in, tmp_project, monkeypatch
):
    config = tmp_project / ".helmraiser" / "project.toml"
    config.parent.mkdir()
    config.write_text('[remote]\nrefs = ["refs/tags/*"]\n')
    preflight.host = LAB_PLACEMENT

    def run(repo, steps, **kwargs):
        payload = preflight.run(repo, steps, **kwargs)
        git(repo, "update-ref", "refs/tags/release", "HEAD")
        return payload

    monkeypatch.setattr(intake, "run_preflight_steps", run)
    assert check(draft, data_dir)["check"]["summary"] == "green"
    assert not (data_dir / "intake-checks").exists()


def test_remote_checks_unreadable_refs_bypass_reuse_only_for_verify_hosts(
    draft, data_dir, preflight, verify_opt_in, tmp_project, monkeypatch
):
    config = tmp_project / ".helmraiser" / "project.toml"
    config.parent.mkdir()
    config.write_text('[remote]\nrefs = ["refs/tags/*"]\n')
    preflight.host = LAB_PLACEMENT
    check(draft, data_dir)
    run = subprocess.run

    def refuse_refs(args, *rest, **kwargs):
        if args[:2] == ["git", "for-each-ref"]:
            raise subprocess.CalledProcessError(1, args)
        return run(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "run", refuse_refs)
    assert "reused" not in check(draft, data_dir)["check"]
    verify_opt_in.clear()
    preflight.host = None
    assert "reused" not in check(draft, data_dir)["check"]
    assert "reused" in check(draft, data_dir)["check"]
    assert len(preflight.calls) == 3


def test_remote_checks_malformed_hosts_bypass_cache(draft, data_dir, preflight, configured_config):
    check(draft, data_dir)
    (entry,) = (data_dir / "intake-checks").glob("*.json")
    original = entry.read_bytes()
    configured_config["hosts"] = "invalid"

    assert "reused" not in check(draft, data_dir)["check"]
    assert len(preflight.calls) == 2
    assert list((data_dir / "intake-checks").iterdir()) == [entry]
    assert entry.read_bytes() == original


def test_remote_checks_hosts_changed_during_preflight_do_not_publish(
    draft, data_dir, preflight, verify_opt_in, monkeypatch
):
    def run(repo, steps, **kwargs):
        payload = preflight.run(repo, steps, **kwargs)
        verify_opt_in["verify"] = ["second"]
        return payload

    monkeypatch.setattr(intake, "run_preflight_steps", run)
    assert check(draft, data_dir)["check"]["summary"] == "green"
    assert len(preflight.calls) == 1
    assert not (data_dir / "intake-checks").exists()


def test_remote_checks_success_reuses_and_queues(
    draft, data_dir, preflight, verify_opt_in, cache_clock
):
    preflight.host = LAB_PLACEMENT
    fresh = check(draft, data_dir)["check"]
    assert fresh["host"] == LAB_PLACEMENT
    assert "reused" not in fresh
    assert len(preflight.calls) == 1
    (entry,) = (data_dir / "intake-checks").glob("*.json")
    stored = json.loads(entry.read_text())["result"]
    assert stored == {
        "summary": "green",
        "error": None,
        "steps": [{**step, "tail": ""} for step in fresh["steps"]],
    }

    cache_clock.advance(60)
    assert check(draft, data_dir, "--recheck")["check"] == fresh
    assert len(preflight.calls) == 2

    queued = check(draft, data_dir, "--yes")
    assert queued["status"] == "queued"
    assert queued["check"] == {
        **stored,
        "reused": {
            "created_at": datetime.fromtimestamp(cache_clock.now, UTC).isoformat(),
            "commit": preflight.calls[1][1],
        },
    }
    assert len(preflight.calls) == 2
    assert Ledger(data_dir / "helmraiser.db").get_task(queued["task_id"])["status"] == "queued"


@pytest.mark.parametrize(
    ("reason", "cacheable"),
    [("no free slot", False), ("ineligible: step uses sandbox: host", True)],
)
def test_remote_checks_fallback_cache_policy(
    draft, data_dir, preflight, verify_opt_in, reason, cacheable
):
    preflight.host = {"name": None, "fallback": reason}
    fresh = check(draft, data_dir)["check"]
    assert fresh["host"] == preflight.host
    assert fresh["summary"] == "green"
    assert len(preflight.calls) == 1
    entries = list((data_dir / "intake-checks").glob("*.json"))
    assert len(entries) == int(cacheable)
    if cacheable:
        assert set(json.loads(entries[0].read_text())["result"]) == {"summary", "error", "steps"}

    again = check(draft, data_dir)["check"]
    assert ("reused" in again) is cacheable
    assert ("host" in again) is not cacheable
    assert len(preflight.calls) == (1 if cacheable else 2)


def test_remote_checks_transient_recheck_keeps_prior_pass(
    draft, data_dir, preflight, verify_opt_in, cache_clock
):
    preflight.host = LAB_PLACEMENT
    check(draft, data_dir)
    (entry,) = (data_dir / "intake-checks").glob("*.json")
    proven = entry.read_bytes()
    cache_clock.advance(60)

    preflight.host = {"name": None, "fallback": "no free slot"}
    result = check(draft, data_dir, "--recheck")["check"]
    assert result["summary"] == "green" and result["host"] == preflight.host
    assert len(preflight.calls) == 2
    assert entry.read_bytes() == proven


@pytest.mark.parametrize("host", [LAB_PLACEMENT, None])
def test_remote_checks_uncached_return_and_scout_result(
    draft, data_dir, preflight, configured_config, monkeypatch, host
):
    preflight.host = host
    monkeypatch.setattr(supervisor, "code_version", lambda: None)
    fresh = check(draft, data_dir)["check"]
    assert fresh["host"] == host
    assert "reused" not in fresh
    assert not (data_dir / "intake-checks").exists()

    spec = load_task(draft, configured_config)
    checked = intake.run_acceptance_check(spec, config=configured_config, data_dir=data_dir)
    assert checked.payload is not None and checked.payload["host"] == host
    assert set(checked.result) == {"summary", "error", "steps"}
    assert fresh == {**checked.result, "host": host}


def test_recheck_refreshes_passing_entry(draft, data_dir, preflight, cache_clock):
    check(draft, data_dir)
    cache_clock.advance(60)

    fresh = check(draft, data_dir, "--recheck")["check"]
    assert "reused" not in fresh
    assert len(preflight.calls) == 2

    reused = check(draft, data_dir)["check"]
    assert reused == {
        **fresh,
        "steps": [{**step, "tail": ""} for step in fresh["steps"]],
        "reused": {
            "created_at": datetime.fromtimestamp(cache_clock.now, UTC).isoformat(),
            "commit": preflight.calls[1][1],
        },
    }
    assert len(preflight.calls) == 2


@pytest.mark.parametrize("failure", ["command", "preflight"])
def test_failed_recheck_invalidates_prior_pass(draft, data_dir, preflight, failure):
    original = draft.read_bytes()
    assert check(draft, data_dir)["check"]["summary"] == "green"
    if failure == "command":
        preflight.exit_code = 1
    else:
        preflight.error = "setup: exit 1"

    forced = invoke(draft, data_dir, "--check", "--recheck", "--json")
    assert forced.exit_code == 2, forced.output
    assert "reused" not in json.loads(forced.output)["check"]

    queued = invoke(draft, data_dir, "--check", "--yes", "--json")
    assert queued.exit_code == 2, queued.output
    assert json.loads(queued.output)["check"]["summary"] == "fail(1)"
    assert len(preflight.calls) == 3
    assert not list((data_dir / "intake-checks").glob("*.json"))
    assert draft.read_bytes() == original
    assert not (data_dir / "helmraiser.db").exists()


def test_human_reuse_notice_precedes_steps(draft, data_dir, preflight, cache_clock):
    fresh = invoke(draft, data_dir, "--check")
    assert fresh.exit_code == 0, fresh.output
    assert fresh.output.splitlines()[:2] == ["tests: green", "evidence: green"]

    reused = invoke(draft, data_dir, "--check")
    assert reused.exit_code == 0, reused.output
    timestamp = datetime.fromtimestamp(cache_clock.now, UTC).isoformat()
    assert reused.output.splitlines()[:3] == [
        f"acceptance check reused from {timestamp} (base {preflight.calls[0][1][:8]}); --recheck runs it again",
        "tests: green",
        "evidence: green",
    ]
    assert "step output is not kept in the cache" in reused.output.splitlines()
    assert len(preflight.calls) == 1


def test_remote_checks_intake_human_placement(draft, data_dir, preflight, verify_opt_in):
    def lines_for(*options):
        result = invoke(draft, data_dir, "--check", *options)
        assert result.exit_code == 0, result.output
        return result.output.splitlines()

    def placement(lines):
        return [line for line in lines if line.startswith(("ran on ", "ran locally:"))]

    preflight.host = LAB_PLACEMENT
    fresh = lines_for()
    assert placement(fresh) == [
        "ran on lab in 1.5s (sync 0.4s, setup 0.2s, services 0.1s, steps 0.6s)"
    ]
    assert fresh[:2] == [placement(fresh)[0], "tests: green"]
    reused = lines_for()
    assert reused[0].startswith("acceptance check reused from ")
    assert not placement(reused)
    assert len(preflight.calls) == 1

    preflight.host = {"name": None, "fallback": "no free slot"}
    fallback = lines_for("--recheck")
    assert placement(fallback) == ["ran locally: no free slot"]
    assert fallback[:2] == ["ran locally: no free slot", "tests: green"]
    assert len(preflight.calls) == 2


def test_remote_checks_fresh_queue_json_includes_host(draft, data_dir, preflight, verify_opt_in):
    preflight.host = LAB_PLACEMENT
    queued = check(draft, data_dir, "--yes")
    assert queued["status"] == "queued"
    assert queued["check"]["host"] == LAB_PLACEMENT
    assert "reused" not in queued["check"]
    assert len(preflight.calls) == 1


def test_recheck_requires_check(draft, data_dir):
    draft.unlink()  # Invalid options are reported before looking for the task.
    result = invoke(draft, data_dir, "--yes", "--recheck", "--json")
    assert result.exit_code == 2, result.output
    assert json.loads(result.output) == {"error": "--recheck requires --check"}
    assert not data_dir.exists()
