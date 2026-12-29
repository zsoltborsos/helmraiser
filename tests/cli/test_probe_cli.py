"""Probe through the registered CLI with a real ledger and disposable Git checkouts."""

from __future__ import annotations

import copy
import json
import os
import shlex
import signal
import sys
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from helmraiser import config
from helmraiser.cli.app import app
from helmraiser.isolation.process import ProcessIsolation
from helmraiser.ledger.db import Ledger
from helmraiser.ledger.rundir import RunDir
from helmraiser.loop import preflight, preflight_slot, probe
from helmraiser.loop.hints import SOCKET_HINT
from helmraiser.loop.verify import VerifyResult, run_step
from helmraiser.task.loader import parse_task
from helmraiser.utils.markdown import serialize_frontmatter
from tests.loop.test_preflight import git, project_toml
from tests.loop.test_preflight import srt_log as srt_log
from tests.loop.test_probe import INVALID_FILES, commit
from tests.loop.test_probe import invalid_file_sources as invalid_file_sources

AWAITING = "0123abcd-0000-4000-8000-000000000001"
LANDED = "0123fedc-0000-4000-8000-000000000002"
OUTCOMES = ("passes", "regression", "fixed", "fails_on_both", "unknown")
SIDE_KEYS = {"commit", "setup", "services", "host", "error", "warnings"}
COMMAND_SIDE_KEYS = {
    "command",
    "exit_code",
    "passed",
    "timed_out",
    "error",
    "seconds",
    "sandbox",
    "tail",
    "hints",
}


def seed_task(ledger, project, name, **overrides):
    text = serialize_frontmatter({"id": name, "project": str(project), **overrides}, "A task.")
    spec = parse_task(text, project / f"{name}.md", config.DEFAULT_CONFIG)
    return ledger.upsert_task(spec, text)


@pytest.fixture
def project(tmp_project, tmp_path, monkeypatch):
    repo = tmp_project
    base = commit(
        repo, **{"marker": "base", "base-dir/file": "base directory", "base-leaf": "base"}
    )
    git(repo, "rm", "-r", "base-dir", "base-leaf")
    (repo / "link").symlink_to("README.md")
    head = commit(repo, **{"marker": "head", "head-dir/file": "head directory"})
    landed = commit(repo, marker="landed")
    data = tmp_path / "data"
    monkeypatch.setattr(config, "load_config", lambda: copy.deepcopy(config.DEFAULT_CONFIG))
    monkeypatch.setattr(ProcessIsolation, "check_available", lambda self: None)
    monkeypatch.setattr(
        preflight, "run_step", lambda step, *args: VerifyResult(step.name, True, 0, 0.1, "ok")
    )
    with Ledger(data / "helmraiser.db") as ledger:
        task = seed_task(ledger, repo, "fix-widget", env={"CHECK_VALUE": "ledger-secret"})
        for run_id, status, sha in (
            (AWAITING, "awaiting_approval", head),
            (LANDED, "landed", landed),
        ):
            ledger.create_run(
                {
                    "run_id": run_id,
                    "task_id": task,
                    "project": str(repo),
                    "base_commit": base,
                    "head_commit": sha,
                    "status": status,
                    "started_at": 150.0,
                    "policy": "review",
                    "isolation": "process",
                    "model_implement": "test/implement",
                    "model_review": "test/review",
                    "pi_version": "test",
                }
            )
            ledger.append_event(run_id, "test", status, {})
        yield SimpleNamespace(
            repo=repo, data=data, ledger=ledger, task=task, base=base, head=head, landed=landed
        )


def invoke(project, *args):
    return CliRunner().invoke(
        app, ["probe", "--data-dir", str(project.data), *args], catch_exceptions=False
    )


def test_selects_run_and_uses_project_settings_without_ledger_writes(
    project, tmp_path, monkeypatch
):
    active = tmp_path / "active-run-checkout"
    git(project.repo, "worktree", "add", "--detach", str(active), project.head)
    (active / "keep-me").write_text("run's untracked file")
    assert project.ledger.update_run(AWAITING, worktree_path=str(active))
    rundir = RunDir(AWAITING, project.data)
    rundir.create()
    rundir.task_md.write_text(
        "---\nsetup: touch task-setup\nenv: {CHECK_VALUE: snapshot-secret}\n---\nA task\n"
    )
    (project.repo / "fix-widget.md").write_text("---\nsetup: touch source-setup\n---\n")
    project_toml(
        project.repo,
        "[defaults]\nsetup = 'touch project-setup'\nrequire_approval = true\n"
        "[defaults.env]\nCHECK_VALUE = 'project'\n[setup]\nsandbox = 'host'\n",
    )
    before_runs = project.ledger.list_runs()
    before_tasks = project.ledger.list_tasks()
    before_events = [project.ledger.events(run) for run in (AWAITING, LANDED)]
    before_worktrees = git(project.repo, "worktree", "list", "--porcelain")

    def run_step(step, cwd, run_id, tail, env, wrap):
        assert (cwd / "project-setup").is_file()
        assert not (cwd / "task-setup").exists()
        assert not (cwd / "source-setup").exists()
        assert env["CHECK_VALUE"] == "project"
        return VerifyResult(step.name, True, 0, 0.25, (cwd / "marker").read_text(), sandbox="srt")

    monkeypatch.setattr(preflight, "run_step", run_step)
    assert project.task.startswith("-")
    for ref, run_id, head, marker, ignored in (
        (AWAITING, AWAITING, project.head, "head", "setup and env"),
        (AWAITING[:8], AWAITING, project.head, "head", "setup and env"),
        (LANDED, LANDED, project.landed, "landed", "env"),
        (project.task, LANDED, project.landed, "landed", "env"),
        ("fix-widget", LANDED, project.landed, "landed", "env"),
    ):
        result = invoke(project, ref, "--run", "check environment", "--json")
        assert result.exit_code == 0, result.output
        assert result.stderr == ""
        payload = json.loads(result.stdout)
        assert set(payload) == {
            "run_id",
            "task_id",
            "project",
            "files",
            "base",
            "head",
            "commands",
            "warnings",
            "ok",
        }
        assert (payload["run_id"], payload["task_id"], payload["project"]) == (
            run_id,
            project.task,
            str(project.repo),
        )
        assert payload["ok"] is True and payload["files"] == []
        assert payload["warnings"] == [f"Task {ignored} not used; probe uses only project.toml."]
        for side, sha in (("base", project.base), ("head", head)):
            assert set(payload[side]) == SIDE_KEYS
            assert payload[side]["commit"] == sha
            assert payload[side]["setup"]["ok"] is True
            assert payload[side]["setup"]["sandbox"] == "host"
            assert payload[side]["error"] is None
        (command,) = payload["commands"]
        assert set(command) == {"command", "result", "base", "head"}
        assert command["command"] == "check environment" and command["result"] == "passes"
        assert set(command["base"]) == set(command["head"]) == COMMAND_SIDE_KEYS
        assert command["base"]["tail"] == "base" and command["head"]["tail"] == marker
        assert "snapshot-secret" not in result.stdout and "ledger-secret" not in result.stdout

    assert project.ledger.list_runs() == before_runs
    assert project.ledger.list_tasks() == before_tasks
    assert [project.ledger.events(run) for run in (AWAITING, LANDED)] == before_events
    assert git(project.repo, "worktree", "list", "--porcelain") == before_worktrees
    assert (active / "keep-me").read_text() == "run's untracked file"

    # A newer start wins even if its run ID sorts before the other one.
    assert project.ledger.update_run(AWAITING, started_at=151.0)
    result = invoke(project, project.task, "--run", "check environment", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["run_id"] == AWAITING


@pytest.mark.parametrize("command", ["probe", "preflight"])
@pytest.mark.usefixtures("srt_log")
def test_checks_ignore_git_hook_environment(project, tmp_path, monkeypatch, command):
    monkeypatch.setattr(preflight, "run_step", run_step)
    (project.repo / "marker").write_text("caller edit")
    git(project.repo, "add", "marker")
    hook_index = tmp_path / "commit-index"
    before = (project.repo / ".git/index").read_bytes()
    hook_index.write_bytes(before)
    hook_env = {
        "GIT_DIR": str(project.repo / ".git"),
        "GIT_WORK_TREE": str(project.repo),
        "GIT_INDEX_FILE": str(hook_index),
        "GIT_PREFIX": "",
        "GIT_CONFIG_COUNT": "0",
    }
    for key, value in hook_env.items():
        monkeypatch.setenv(key, value)
    check = "git rev-parse HEAD && git rev-parse --show-toplevel && git show :marker"
    if command == "probe":
        result = invoke(project, AWAITING, "--json", "--run", check)
    else:
        result = CliRunner().invoke(
            app,
            [
                "preflight",
                str(project.repo),
                "--data-dir",
                str(project.data),
                "--json",
                "--run",
                check,
            ],
        )
    assert result.exit_code == 0, result.output
    (report,) = json.loads(result.stdout)["commands"]
    if command == "probe":
        steps = [(report["base"], project.base, "base"), (report["head"], project.head, "head")]
    else:
        steps = [(report, project.landed, "landed")]
    for step, expected_sha, expected_marker in steps:
        sha, worktree, marker = step["tail"].splitlines()
        assert (sha, marker) == (expected_sha, expected_marker)
        assert Path(worktree) != project.repo and not Path(worktree).exists()
    assert hook_index.read_bytes() == before
    assert (project.repo / ".git/index").read_bytes() == before
    assert {key: os.environ[key] for key in hook_env} == hook_env


@pytest.mark.parametrize("project_override", [False, True])
@pytest.mark.usefixtures("srt_log")
def test_probe_ignores_caller_pythonpath_but_honors_project_env(
    project, tmp_path, monkeypatch, project_override
):
    monkeypatch.setattr(preflight, "run_step", run_step)
    caller = tmp_path / "caller-checkout"
    caller.mkdir()
    (caller / "probe_module.py").write_text("VALUE = 'base'\n")
    monkeypatch.setenv("PYTHONPATH", str(caller))
    base = commit(project.repo, **{"code/probe_module.py": "VALUE = 'base'\n"})
    head = commit(project.repo, **{"code/probe_module.py": "VALUE = 'head'\n"})
    assert project.ledger.update_run(AWAITING, base_commit=base, head_commit=head)
    if project_override:
        project_toml(project.repo, '[defaults.env]\nPYTHONPATH = "code"\n')
        setup = 'test "$PYTHONPATH" = code && '
    else:
        setup = "PYTHONPATH=${PYTHONPATH:-code} "
    script = "from probe_module import VALUE; print(VALUE); assert VALUE == 'base'"
    check = f"{setup}{shlex.quote(sys.executable)} -P -c {shlex.quote(script)}"
    result = invoke(project, AWAITING, "--json", "--run", check)
    assert result.exit_code == 0, result.output
    (report,) = json.loads(result.stdout)["commands"]
    assert report["result"] == "regression"
    assert report["base"]["tail"] == "base"
    assert "head" in report["head"]["tail"].splitlines()
    assert os.environ["PYTHONPATH"] == str(caller)


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
@pytest.mark.parametrize(
    ("codes", "outcome", "exit_status"),
    [
        ((0, 0), "passes", 0),
        ((0, 3), "regression", 0),
        ((2, 0), "fixed", 0),
        ((2, 3), "fails_on_both", 0),
        ((0, None), "unknown", 1),
        ((-1, 0), "unknown", 1),
    ],
    ids=[*OUTCOMES, "launch-error"],
)
def test_reports_comparison(project, monkeypatch, machine, codes, outcome, exit_status):
    command_line = "first line\nsecond line"

    def run_step(step, cwd, *args):
        side = (cwd / "marker").read_text()
        index = ("base", "head").index(side)
        code = codes[index]
        return VerifyResult(
            step.name,
            code == 0,
            code,
            0.25 + index,
            f"hidden line\n{side}: listen EPERM /tmp/test.pipe",
            sandbox="srt",
            timed_out=code is None,
            error="exec unavailable" if code == -1 else None,
        )

    monkeypatch.setattr(preflight, "run_step", run_step)
    args = ["--json"] if machine else []
    result = invoke(project, AWAITING, *args, "--tail", "1", "--run", command_line)
    assert result.exit_code == exit_status, result.output
    assert result.stderr == ""
    if machine:
        payload = json.loads(result.stdout)
        assert payload["ok"] is (exit_status == 0)
        (command,) = payload["commands"]
        assert command["result"] == outcome and command["command"] == command_line
        for index, side in enumerate(("base", "head")):
            assert command[side] == {
                "command": command_line,
                "exit_code": codes[index],
                "passed": codes[index] == 0,
                "timed_out": codes[index] is None,
                "error": "exec unavailable" if codes[index] == -1 else None,
                "seconds": 0.25 + index,
                "sandbox": "srt",
                "tail": f"{side}: listen EPERM /tmp/test.pipe",
                "hints": [SOCKET_HINT],
            }
    else:

        def status(code, duration):
            if code is None:
                return f"timed out (exit -, {duration}s)"
            if code == -1:
                return f"could not start (exit -1, {duration}s)"
            return f"exit {code} in {duration}s"

        lines = result.stdout.splitlines()
        assert lines[0].startswith(f"probe {AWAITING} ")
        assert f"base {project.base}" in lines and f"head {project.head}" in lines
        assert [line for line in lines if line.startswith("$ ")] == [
            rf"$ first line\nsecond line: {outcome} (base: {status(codes[0], 0.25)}; head: {status(codes[1], 1.25)})"
        ]
        for code, side in zip(codes, ("base", "head"), strict=True):
            assert (f"  {side}: | {side}: listen EPERM /tmp/test.pipe" in lines) is (code != 0)
            assert (f"  {side}: hint: {SOCKET_HINT}" in lines) is (code != 0)
            assert (f"  {side}: exec unavailable" in lines) is (code == -1)
        assert "hidden line" not in result.stdout
        assert lines[-5:] == [f"{kind}: {int(kind == outcome)}" for kind in OUTCOMES]


@pytest.mark.parametrize(
    ("hosts", "comparable", "failed_base_setup"),
    [
        ((None, None), True, False),
        (("lab", "lab"), True, False),
        (("lab", None), False, False),
        ((None, "lab"), False, False),
        (("lab", "other-lab"), False, False),
        pytest.param((None, "lab"), False, True, id="local-fallback-setup-failed"),
    ],
)
def test_only_compares_checks_in_the_same_place(
    project, monkeypatch, hosts, comparable, failed_base_setup
):
    if failed_base_setup:
        project_toml(
            project.repo,
            "[defaults]\nrequire_approval = true\n"
            "setup = 'test \"$(cat marker)\" != base'\n[setup]\nsandbox = 'host'\n",
        )
    run = probe.run_preflight_steps

    def place(*args, ref, **kwargs):
        payload = run(*args, ref=ref, **kwargs)
        index = 0 if ref == project.base else 1
        name = hosts[index]
        if name is None:
            if any(hosts):
                payload["host"] = {"name": None, "fallback": "no free host slot"}
        else:
            payload["host"] = {
                "name": name,
                "seconds": 1.0,
                "timings": dict.fromkeys(("sync", "setup", "services", "steps"), 0.25),
            }
        payload["warnings"].append(f"side {index + 1} cleanup warning")
        return payload

    def run_step(step, cwd, *args):
        code = int(step.run == "some check" and (cwd / "marker").read_text() == "head")
        return VerifyResult(step.name, code == 0, code, 0.1, "ok")

    monkeypatch.setattr(probe, "run_preflight_steps", place)
    monkeypatch.setattr(preflight, "run_step", run_step)
    args = (AWAITING, "--run", "true", "--run", "some check")
    result = invoke(project, *args, "--json")
    assert result.exit_code == (0 if comparable else 1), result.output
    payload = json.loads(result.stdout)
    assert [r["result"] for r in payload["commands"]] == (
        ["passes", "regression"] if comparable else ["unknown", "unknown"]
    )
    assert payload["commands"][1]["head"]["exit_code"] == 1
    if failed_base_setup:
        assert payload["base"]["error"] == "setup: exit 1"
        assert all(row["base"] is None for row in payload["commands"])
    assert payload["ok"] is comparable
    if comparable:
        assert len(payload["warnings"]) == 1  # Ignored task env only.
    else:
        base_place, head_place = [name or "the local machine" for name in hosts]
        assert len(payload["warnings"]) == 2
        assert f"base ran on {base_place}; head ran on {head_place}." in payload["warnings"][1]

    if hosts == ("lab", None):
        rundir = RunDir(AWAITING, project.data)
        rundir.create()
        rundir.task_md.write_text("---\nsetup: ignored-setup\nenv: {ENV: ignored-env}\n---\n")
        text = invoke(project, *args)
        assert text.exit_code == 1, text.output
        assert "base: ran on lab in 1.0s" in text.stdout
        assert "head: ran locally: no free host slot" in text.stdout
        assert "base: [warn] side 1 cleanup warning" in text.stdout
        assert "head: [warn] side 2 cleanup warning" in text.stdout
        assert "[warn] Task setup and env not used; probe uses only project.toml." in text.stdout
        assert "ignored-setup" not in text.stdout and "ignored-env" not in text.stdout
        assert "base ran on lab; head ran on the local machine." in text.stdout
        assert text.stdout.endswith("unknown: 2\n")


@pytest.mark.parametrize("inside_run", ["landed", "awaiting_approval", "different_project"])
def test_warns_about_other_landed_runs_strictly_inside_range(project, monkeypatch, inside_run):
    template = project.ledger.get_run(LANDED)
    assert template is not None
    if inside_run == "different_project":
        assert project.ledger.update_run(
            AWAITING, status="landed", project=str(project.repo / "other")
        )
    else:
        assert project.ledger.update_run(AWAITING, status=inside_run)
    for id_, sha in (("at-base", project.base), ("at-head", project.landed)):
        project.ledger.create_run({**template, "run_id": id_, "head_commit": sha})
    actual_git = probe._git
    rev_lists = []

    def record(repo, *args, **kwargs):
        if args[0] == "rev-list":
            rev_lists.append(args[1:])
        return actual_git(repo, *args, **kwargs)

    monkeypatch.setattr(probe, "_git", record)
    result = invoke(project, LANDED, "--run", "true", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["commands"][0]["result"] == "passes"
    warnings = [warning for warning in payload["warnings"] if "landed work" in warning]
    if inside_run == "landed":
        assert len(warnings) == 1
        assert project.head[:12] in warnings[0]
        assert project.base[:12] not in warnings[0] and project.landed[:12] not in warnings[0]
    else:
        assert warnings == []
    assert rev_lists == [(f"{project.base}..{project.landed}",)]


def test_sandbox_preparation_error_is_reported_for_each_side(project, tmp_path, monkeypatch):
    # This temporary root contains the Git common directory, so neither sandbox can start.
    monkeypatch.setattr(config, "load_config", lambda: {"isolation": {"tmpdir": str(tmp_path)}})
    monkeypatch.setattr(preflight, "run_step", run_step)
    before = git(project.repo, "worktree", "list", "--porcelain")

    result = invoke(project, AWAITING, "--run", "true", "--json")

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    error = f"isolation.tmpdir {tmp_path} contains git common directory {project.repo / '.git'}"
    assert payload["base"]["error"] == payload["head"]["error"] == error
    assert payload["commands"] == [
        {"command": "true", "result": "unknown", "base": None, "head": None}
    ]
    assert preflight_slot.active_checks(project.data) == []
    assert git(project.repo, "worktree", "list", "--porcelain") == before


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
def test_reports_failed_setup_and_unrun_command(project, machine):
    project_toml(
        project.repo,
        "[defaults]\nrequire_approval = true\n"
        "setup = 'test \"$(cat marker)\" != base || { echo cannot-prepare-base; exit 97; }'\n"
        "[setup]\nsandbox = 'host'\n",
    )
    args = ["--json"] if machine else []
    result = invoke(project, AWAITING, *args, "--run", "check")
    assert result.exit_code == 1, result.output
    if machine:
        payload = json.loads(result.stdout)
        assert payload["ok"] is False
        assert payload["base"]["error"] == "setup: exit 97"
        assert payload["base"]["setup"]["tail"] == "cannot-prepare-base"
        (command,) = payload["commands"]
        assert command["result"] == "unknown" and command["base"] is None
        assert command["head"]["passed"] is True
    else:
        assert "base: stopped: setup: exit 97\n" in result.stdout
        assert "  base setup: | cannot-prepare-base\n" in result.stdout
        assert "$ check: unknown (base: not run (exit -, -); head: exit 0 in 0.1s)" in result.stdout
        assert result.stdout.endswith("unknown: 1\n")


@pytest.mark.parametrize(
    ("trailing", "joined"),
    [
        ("echo a && echo b", "echo a && echo b"),
        (("sh", "-c", "printf '%s' 'a b'"), "sh -c 'printf '\"'\"'%s'\"'\"' '\"'\"'a b'\"'\"''"),
        (("echo", "", "x"), "echo '' x"),
    ],
    ids=["shell-string", "argv", "empty-argv-value"],
)
def test_collects_commands_and_files_in_order(project, tmp_path, monkeypatch, trailing, joined):
    (tmp_path / "external").write_text("local content")
    monkeypatch.chdir(tmp_path)

    def run_step(step, cwd, *args):
        assert step.timeout == 19
        assert (cwd / "new").read_text() == "local content"
        assert (cwd / "marker").read_text() == "head"
        return VerifyResult(step.name, True, 0, 0.1, "ok")

    monkeypatch.setattr(preflight, "run_step", run_step)
    suffix = (trailing,) if isinstance(trailing, str) else trailing
    result = invoke(
        project,
        AWAITING,
        "--json",
        "--timeout",
        "19",
        "--file",
        "./new=external",
        "--run",
        "one",
        "--file",
        "marker",
        "--run",
        "two",
        "--",
        *suffix,
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert [row["command"] for row in payload["commands"]] == ["one", "two", joined]
    assert payload["files"] == ["new", "marker"]


def test_separator_as_file_option_value(project, monkeypatch):
    head = commit(project.repo, **{"--": "from head"})
    assert project.ledger.update_run(AWAITING, head_commit=head)

    def run_step(step, cwd, *args):
        assert step.run == "cat ./--"
        return VerifyResult(step.name, True, 0, 0.1, (cwd / "--").read_text())

    monkeypatch.setattr(preflight, "run_step", run_step)
    result = invoke(project, AWAITING, "--json", "--file", "--", "--", "cat", "./--")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["files"] == ["--"]
    (command,) = payload["commands"]
    assert command["base"]["tail"] == command["head"]["tail"] == "from head"


@pytest.mark.parametrize("side", ["base", "head"])
def test_no_wait_exits_busy_on_either_side(project, monkeypatch, side):
    completed = []
    run = probe.run_preflight_steps
    with ExitStack() as holder:

        def occupy():
            holder.enter_context(
                preflight_slot._check_slot(project.data, project.repo, max_checks=2, task="holding")
            )

        def run_and_occupy(*args, **kwargs):
            payload = run(*args, **kwargs)
            completed.append(kwargs["ref"])
            occupy()
            return payload

        if side == "base":
            occupy()
        else:
            monkeypatch.setattr(probe, "run_preflight_steps", run_and_occupy)
        result = invoke(project, AWAITING, "--json", "--no-wait", "--run", "check")
        assert len(preflight_slot.active_checks(project.data)) == 1
    assert result.exit_code == 4, result.output
    assert completed == ([project.base] if side == "head" else [])
    payload = json.loads(result.stdout)
    assert payload["busy"]["holder"]["task"] == "holding"
    assert result.stderr == payload["busy"]["message"] + "\n"
    assert payload["error"] in result.stderr
    assert preflight_slot.active_checks(project.data) == []


def test_wait_prints_on_stderr_and_then_runs(project, monkeypatch):
    monkeypatch.setattr(preflight_slot, "CHECK_POLL_SECONDS", 0.01)
    run = probe.run_preflight_steps
    with ExitStack() as holder:
        holder.enter_context(
            preflight_slot._check_slot(project.data, project.repo, max_checks=2, task="holding")
        )

        def run_and_release(*args, on_wait, **kwargs):
            def report(notice):
                on_wait(notice)
                holder.close()

            return run(*args, on_wait=report, **kwargs)

        monkeypatch.setattr(probe, "run_preflight_steps", run_and_release)
        result = invoke(project, AWAITING, "--json", "--run", "check")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["commands"][0]["result"] == "passes"
    (notice,) = result.stderr.splitlines()
    assert "waiting for another preflight check" in notice and "task holding" in notice


def test_sigterm_cleans_up_and_restores_handler(project, monkeypatch):
    previous = signal.getsignal(signal.SIGTERM)
    before = git(project.repo, "worktree", "list", "--porcelain")
    monkeypatch.setenv("GIT_PREFIX", "caller/")
    monkeypatch.setenv("PYTHONPATH", "/caller/code")
    seen = []

    def interrupt(step, cwd, *args):
        assert cwd.is_dir()
        assert "GIT_PREFIX" not in os.environ and "PYTHONPATH" not in os.environ
        seen.append((cwd / "marker").read_text())
        signal.raise_signal(signal.SIGTERM)
        pytest.fail("signal did not interrupt the check")

    monkeypatch.setattr(preflight, "run_step", interrupt)
    result = invoke(project, AWAITING, "--run", "check", "--json")
    assert result.exit_code == 130, result.output
    assert json.loads(result.stdout) == {"error": "interrupted; cleaned up"}
    assert seen == ["base"]
    assert signal.getsignal(signal.SIGTERM) is previous
    assert os.environ["GIT_PREFIX"] == "caller/"
    assert os.environ["PYTHONPATH"] == "/caller/code"
    assert preflight_slot.active_checks(project.data) == []
    assert git(project.repo, "worktree", "list", "--porcelain") == before


@pytest.fixture
def forbid_worktrees(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("created a worktree before refusing invalid input")

    monkeypatch.setattr(preflight, "create_throwaway_worktree", unexpected)


def assert_refused(project, args, expected):
    result = invoke(project, "--json", *args)
    assert result.exit_code == 2, result.output
    assert expected in json.loads(result.stdout)["error"]


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ((AWAITING,), "no command"),
        (("", "--run", "check"), "run reference must not be blank"),
        (("  ", "--run", "check"), "run reference must not be blank"),
        ((AWAITING, "--run", ""), "command must not be blank"),
        ((AWAITING, "--run", "check", "--", " \t "), "command must not be blank"),
        ((AWAITING, "--", "", "tests/test_x.py"), "command must not be blank"),
        ((AWAITING, "--", " \t ", "tests/test_x.py"), "command must not be blank"),
        ((AWAITING, "--stray", "--run", "check"), "'--stray'"),
        ((AWAITING, "extra", "--", "check"), "'extra'"),
        (("unrecognised", "--run", "check"), "unknown ref: unrecognised"),
        (("0123", "--run", "check"), "ambiguous run prefix: 0123"),
        (("empty", "--run", "check"), "task empty has no runs"),
        (("fix-widget", "--run", "check"), "ambiguous task id: fix-widget"),
    ],
)
@pytest.mark.usefixtures("forbid_worktrees")
def test_refuses_bad_arguments_and_unknown_or_ambiguous_runs(project, tmp_path, args, expected):
    seed_task(project.ledger, project.repo, "empty")
    if args[0] == "fix-widget":
        seed_task(project.ledger, tmp_path / "other-project", "fix-widget")
    assert_refused(project, args, expected)


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"base_commit": None}, "no recorded base commit"),
        ({"head_commit": None}, "no recorded head commit"),
        ({"base_commit": "a" * 40}, f"base commit {'a' * 40} is unavailable"),
        ({"head_commit": "b" * 40}, f"head commit {'b' * 40} is unavailable"),
        ({"project": "absent"}, "absent is not a Git checkout root"),
        ({"project": "subdir"}, "subdir is not a Git checkout root"),
    ],
)
@pytest.mark.usefixtures("forbid_worktrees")
def test_refuses_unavailable_endpoints(project, changes, expected):
    if "project" in changes:
        (project.repo / "subdir").mkdir()
        changes = {"project": str(project.repo / changes["project"])}
    assert project.ledger.update_run(AWAITING, **changes)
    assert_refused(project, (AWAITING, "--run", "check"), expected)


@pytest.mark.usefixtures("forbid_worktrees")
def test_refuses_a_linked_project_checkout_with_its_own_defaults(project, tmp_path):
    linked = tmp_path / "linked-project"
    git(project.repo, "worktree", "add", "--detach", str(linked), project.head)
    project_toml(project.repo, '[defaults.env]\nCHECK_VALUE = "primary"\n')
    project_toml(linked, '[defaults.env]\nCHECK_VALUE = "linked"\n')
    assert project.ledger.update_run(AWAITING, project=str(linked))

    result = invoke(project, AWAITING, "--run", 'test "$CHECK_VALUE" = primary', "--json")

    assert result.exit_code == 2, result.output
    error = json.loads(result.stdout)["error"]
    assert "linked worktree" in error and str(linked) in error
    assert "primary checkout" in error and str(project.repo.resolve()) in error


@pytest.mark.parametrize("diverged", [False, True])
@pytest.mark.usefixtures("forbid_worktrees")
def test_refuses_when_base_is_not_an_ancestor_of_head(project, diverged):
    newer_base = project.landed
    if diverged:
        newer_base = git(
            project.repo,
            "commit-tree",
            f"{project.base}^{{tree}}",
            "-p",
            project.base,
            "-m",
            "diverged",
        )
    assert project.ledger.update_run(AWAITING, base_commit=newer_base)
    assert_refused(
        project,
        (AWAITING, "--run", "check"),
        f"base commit {newer_base} is not an ancestor of head {project.head}; "
        "the run is being reworked or its base has moved",
    )


@pytest.mark.usefixtures("forbid_worktrees")
def test_refuses_missing_ledger(project, tmp_path):
    absent = tmp_path / "no-data"
    assert_refused(
        project, (AWAITING, "--run", "check", "--data-dir", str(absent)), "cannot read ledger"
    )
    assert not absent.exists()


@pytest.mark.usefixtures("forbid_worktrees")
def test_refuses_file_overlay_in_sparse_checkout(project):
    git(project.repo, "sparse-checkout", "set", "--no-cone", "/marker")
    assert_refused(
        project,
        (AWAITING, "--run", "check", "--file", "marker"),
        "--file is not supported with sparse checkout",
    )


@pytest.mark.parametrize("side", ["base", "head"])
@pytest.mark.usefixtures("forbid_worktrees")
def test_refuses_local_overlay_with_a_filter_in_either_commit(project, tmp_path, side):
    attribute = {".gitattributes": "marker filter=example\n"}
    base = commit(project.repo, **(attribute if side == "base" else {"unrelated": "base"}))
    head = commit(
        project.repo, **(attribute if side == "head" else {".gitattributes": "marker -filter\n"})
    )
    # The current checkout disagrees with whichever recorded commit applied the filter.
    (project.repo / ".gitattributes").write_text("marker -filter\n")
    assert project.ledger.update_run(AWAITING, base_commit=base, head_commit=head)
    source = tmp_path / "source"
    source.write_text("local content")
    assert_refused(
        project,
        (AWAITING, "--run", "check", "--file", f"marker={source}"),
        f"'marker' has a Git filter on {side}",
    )


@pytest.mark.parametrize(
    ("rules", "data", "changed_side"),
    [
        ("recorded-head", b"reproducer\n", "head"),
        ("ident", b"reproducer $Id$\n", "head"),
        ("overlay", b"reproducer\n", "base"),
        ("core.autocrlf", b"reproducer\n", "base"),
        ("recorded-head", b"reproducer\r\n", None),
    ],
)
def test_local_overlay_must_survive_checkout_unchanged(
    project, tmp_path, monkeypatch, rules, data, changed_side
):
    source = tmp_path / "source"
    source.write_bytes(data)
    args = [AWAITING, "--run", "check", "--file", f"fixture.txt={source}"]
    attributes = "fixture.txt text eol=crlf\n"
    if rules in ("recorded-head", "ident"):
        if rules == "ident":
            attributes = "fixture.txt ident\n"
        head = commit(project.repo, **{".gitattributes": attributes})
        assert project.ledger.update_run(AWAITING, head_commit=head)
        (project.repo / ".gitattributes").write_text("fixture.txt -text\n")
    elif rules == "overlay":
        attrs_source = tmp_path / "attrs"
        attrs_source.write_text(attributes)
        args.extend(("--file", f".gitattributes={attrs_source}"))
    else:
        git(project.repo, "config", "core.autocrlf", "true")

    if changed_side:

        def unexpected(*args, **kwargs):
            pytest.fail("created a worktree before refusing checkout conversion")

        monkeypatch.setattr(preflight, "create_throwaway_worktree", unexpected)
        assert_refused(
            project, args, f"checkout would change --file 'fixture.txt' on {changed_side}"
        )
    else:

        def run_step(step, cwd, *args):
            assert (cwd / "fixture.txt").read_bytes() == data
            return VerifyResult(step.name, True, 0, 0.1, "ok")

        monkeypatch.setattr(preflight, "run_step", run_step)
        result = invoke(project, *args, "--json")
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["commands"][0]["result"] == "passes"


@pytest.mark.parametrize(("files", "expected"), INVALID_FILES)
@pytest.mark.usefixtures("forbid_worktrees", "invalid_file_sources")
def test_refuses_invalid_file_arguments(project, files, expected):
    file_options = [arg for path in files for arg in ("--file", path)]
    assert_refused(project, (AWAITING, "--run", "check", *file_options), expected)
