"""``helmraiser preflight`` (loop/preflight.py): a throwaway worktree of HEAD, the project's
setup and services, and each command under the verify command sandbox settings, with hints for
known sandbox signatures. The fake srt runs the command after ``--``."""

from __future__ import annotations

import copy
import fcntl
import json
import os
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from helmraiser import hosts
from helmraiser.cli.scout_commands import _acceptance_callback
from helmraiser.config import DEFAULT_CONFIG
from helmraiser.isolation.process import ProcessIsolation
from helmraiser.loop import intake, preflight, preflight_slot, remote_steps, services, verify
from helmraiser.loop.hints import (
    DENIED_HINT,
    NOT_PERMITTED_HINT,
    SOCKET_HINT,
    loopback_hint,
    sandbox_hints,
)
from helmraiser.loop.preflight import (
    PreflightBusy,
    PreflightError,
    create_throwaway_worktree,
    remove_throwaway_worktree,
    run_preflight,
    run_preflight_steps,
)
from helmraiser.loop.preflight_slot import active_check, active_checks
from helmraiser.loop.shell import ShellResult
from helmraiser.task.loader import TaskLoadError, parse_task, render_task
from helmraiser.task.model import EvidenceStep, VerifyStep, project_slug
from helmraiser.task.project import worktree_manager
from helmraiser.task.schema import validate_task
from helmraiser.utils.process import process_start_token
from tests.conftest import FakeDocker
from tests.isolation.test_process_settings import REAL_SRT, needs_real_srt
from tests.loop.test_remote_steps import _fake_ssh_fixture, batch, ssh_log  # noqa: F401
from tests.loop.test_remote_steps import remote_host as remote_host

_PYTEST_MISSING = "ERROR: file or directory not found: "

# Stands in for srt: logs argv, cwd, the settings and REDIS_URL; a step behind the relay
# bootstrap is only recorded (exit 0); anything else runs.
FAKE_SRT = """import json, os, sys
argv = sys.argv[1:]
assert argv[0] == "--settings" and argv[2] == "--", argv
with open(argv[1]) as fh:
    srt_settings = json.load(fh)
entry = {"argv": argv, "cwd": os.getcwd(), "settings": srt_settings,
         "REDIS_URL": os.environ.get("REDIS_URL"), "FOO": os.environ.get("FOO"),
         "npm_config_cache": os.environ.get("npm_config_cache"),
         "PIP_CACHE_DIR": os.environ.get("PIP_CACHE_DIR"),
         "HELMRAISER_BASE_SHA": os.environ.get("HELMRAISER_BASE_SHA")}
with open(os.environ["FAKE_SRT_LOG"], "a") as log:
    log.write(json.dumps(entry) + "\\n")
if "__sq_port" in argv[-1]:
    sys.exit(0)
os.execvp(argv[3], argv[3:])
"""

SERVICE = """
[[services]]
name = "redis"
image = "redis:7"
port = 6379
provides = { REDIS_URL = "redis://{host}:{port}/0" }
"""


@pytest.fixture
def config() -> dict:
    return copy.deepcopy(DEFAULT_CONFIG)


@pytest.fixture
def srt_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "srt-bin"
    bin_dir.mkdir()
    source = tmp_path / "fake_srt.py"
    source.write_text(FAKE_SRT)
    log = tmp_path / "fake_srt.log"
    wrapper = bin_dir / "srt"
    wrapper.write_text(
        f"#!/bin/sh\nFAKE_SRT_LOG={shlex.quote(str(log))}"
        f' exec {shlex.quote(sys.executable)} {shlex.quote(str(source))} "$@"\n'
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(ProcessIsolation, "check_available", lambda self: None)
    return log


def srt_calls(log: Path) -> list[dict]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def project_toml(project: Path, text: str) -> None:
    path = project / ".helmraiser" / "project.toml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def assert_cleaned_up(project: Path, data_dir: Path, payload_or_worktree: dict | Path) -> None:
    worktree = (
        Path(payload_or_worktree["worktree"])
        if isinstance(payload_or_worktree, dict)
        else payload_or_worktree
    )
    assert not worktree.exists()
    assert git(project, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert git(project, "branch", "--format=%(refname:short)") == "main"
    assert not (data_dir / "runs").exists() or list((data_dir / "runs").iterdir()) == []
    assert not (data_dir / "helmraiser.db").exists()


def masked_hint(name: str) -> str:
    return (
        f"srt masks {name} in writable roots (it reads as /dev/null there): "
        f"scope the command to the changed paths or have the tool ignore {name}; "
        "a tool that only warns about it and exits 0 did not fail because of it"
    )


class TestHints:
    @pytest.mark.parametrize(
        ("output", "hints"),
        [
            ("all 12 tests passed", []),
            (
                "Error: listen EPERM: operation not permitted /tmp/tsx-1000/2519.pipe",
                [SOCKET_HINT],
            ),
            ("connect EPERM /run/user/1000/bus.sock", [SOCKET_HINT]),
            (
                "Error: connect ECONNREFUSED 127.0.0.1:5432",
                [
                    "nothing listens on 127.0.0.1:5432 inside the sandbox: only the ports of "
                    "[[services]] in .helmraiser/project.toml are reachable; declare the service "
                    "and use the variable it provides"
                ],
            ),
            (
                "EACCES: permission denied, mkdir '/home/u/.cache/ms-playwright'",
                [DENIED_HINT],
            ),
            (
                ".mcp.json internalError/io  Permission denied (os error 13)",
                [masked_hint(".mcp.json")],
            ),
            (
                # Biome: the diagnostic header names the path, the message follows.
                "Checked 212 files in 180ms. No fixes applied.\n"
                "./.mcp.json internalError/fs \u2501\u2501\u2501\u2501\u2501\u2501\n"
                "\n"
                "  \u26a0 Permission denied (os error 13)\n",
                [masked_hint(".mcp.json")],
            ),
            (
                "error: failed to read config\n  --> /work/repo/.vscode/settings.json\n"
                "  = is not a regular file\n",
                [masked_hint(".vscode")],
            ),
            # A path line followed by an unrelated denial names the masked file; a
            # non-masked path keeps the generic hint, and "not a regular file" alone none.
            (
                "src/app.ts internalError/fs\n  Permission denied (os error 13)",
                [DENIED_HINT],
            ),
            ("src/app.ts is not a regular file", []),
            ("bwrap: Operation not permitted", [NOT_PERMITTED_HINT]),
            (
                "listen EPERM: operation not permitted x.sock\nlisten EPERM again y.sock",
                [SOCKET_HINT],
            ),
        ],
    )
    def test_known_signatures(self, output: str, hints: list[str]) -> None:
        assert sandbox_hints(output) == hints


class TestThrowawayWorktree:
    def test_detached_head_configured_location_and_cleanup(
        self, tmp_project: Path, tmp_path: Path
    ) -> None:
        tree_dir = tmp_path / "detached"
        project_toml(tmp_project, f'[defaults]\nworktree_dir = "{tree_dir}"\n')
        primary_head = git(tmp_project, "rev-parse", "HEAD")

        worktree, head = create_throwaway_worktree(tmp_project, "scout", "run-id")

        assert head == primary_head
        assert worktree.parent == tree_dir.resolve()
        assert git(worktree, "rev-parse", "HEAD") == primary_head
        assert (
            subprocess.run(
                ["git", "symbolic-ref", "-q", "HEAD"], cwd=worktree, check=False
            ).returncode
            != 0
        )
        assert not list(tree_dir.glob("*.json"))
        assert git(tmp_project, "branch", "--format=%(refname:short)") == "main"

        assert remove_throwaway_worktree(tmp_project, worktree) is None
        assert not worktree.exists()
        assert git(tmp_project, "worktree", "list", "--porcelain").count("worktree ") == 1


class TestRedOnBaseTaskFields:
    @pytest.mark.parametrize("kind", ["verify", "evidence"])
    @pytest.mark.parametrize("value", [None, "true", "false"])
    def test_marker_round_trip(self, tmp_path: Path, kind: str, value: str | None):
        marker = f"    red_on_base: {value}\n" if value is not None else ""
        content = f"---\nid: marker\n{kind}:\n  - name: check\n    run: false\n{marker}---\nGoal\n"
        spec = parse_task(content, tmp_path / "task.md", {})
        assert getattr(spec, kind)[0].red_on_base is (value == "true")
        rendered = render_task(spec)
        assert ("red_on_base:" in rendered) is (value == "true")
        loaded = parse_task(rendered, tmp_path / "task.md", {})
        assert getattr(loaded, kind)[0].red_on_base is (value == "true")

    @pytest.mark.parametrize("kind", ["verify", "evidence"])
    @pytest.mark.parametrize("name", ["check", None])
    @pytest.mark.parametrize("value", ['"true"', "0", "1", "null", "[]", "{}"])
    def test_invalid_marker(self, tmp_path: Path, kind: str, name: str | None, value: str):
        named = f"    name: {name}\n" if name else ""
        content = f"---\nid: marker\n{kind}:\n  - run: false\n{named}    red_on_base: {value}\n---\nGoal\n"
        with pytest.raises(
            TaskLoadError, match=f"{kind} step '{name or kind + '-1'}': red_on_base"
        ):
            parse_task(content, tmp_path / "task.md", {})

    @pytest.mark.parametrize("kind", ["verify", "evidence"])
    @pytest.mark.parametrize("value", [True, False, "true", 0, 1, None, [], {}])
    def test_constructed_marker_boolean(self, tmp_path: Path, kind: str, value: object):
        spec = parse_task(
            f"---\nid: marker\ntitle: Marker\nproject: {tmp_path}\n---\nGoal\n",
            tmp_path / "task.md",
            {},
        )
        base = (
            VerifyStep("check", "false")
            if kind == "verify"
            else EvidenceStep("check", "false", (), "")
        )
        step = replace(base, red_on_base=value)
        errors = validate_task(replace(spec, **{kind: (step,)}))
        if isinstance(value, bool):
            assert errors == []
        else:
            assert f"{kind} step 'check': red_on_base must be a boolean" in errors


class TestIntakeAcceptanceCheck:
    @pytest.mark.parametrize("kind", ["verify", "evidence"])
    @pytest.mark.parametrize(
        "code,hints,expected",
        [(1, [], "expected red"), (0, [], "fail"), (1, ["sandbox hint"], "sandbox")],
    )
    @pytest.mark.parametrize("tail", ["", "original output"])
    def test_declared_red(
        self, tmp_project, tmp_path, monkeypatch, kind, code, hints, expected, tail
    ):
        spec = self.spec(tmp_project)
        spec = replace(
            spec,
            **{kind: (replace(getattr(spec, kind)[0], red_on_base=True, red_output="regression"),)},
        )
        payload = {"commands": []}

        def run(repo, steps, **kwargs):
            marked = next(step for step in steps if step.red_on_base)
            payload["commands"] = [
                {
                    "name": marked.name,
                    "red_on_base": marked.red_on_base,
                    "red_output": marked.red_output,
                    "output": "regression",
                    "exit_code": code,
                    "hints": hints,
                    "tail": tail,
                }
            ]
            return payload

        monkeypatch.setattr(intake, "run_preflight_steps", run)
        result = intake.check_acceptance(spec, config={}, data_dir=tmp_path)
        step = result["steps"][0]
        assert step["class"] == expected
        assert payload["commands"][0]["tail"] == tail
        if code == 0:
            assert step["tail"].startswith(tail)
            assert "declared red on base but passed on the unchanged code" in step["tail"]
        else:
            assert step["tail"] == tail

    @pytest.mark.parametrize("kind", ["verify", "evidence"])
    @pytest.mark.parametrize(
        "shell,expected",
        [
            (ShellResult(None, 1, "partial output", timed_out=True), "fail"),
            (ShellResult(None, 0, "cannot launch", error="cannot launch"), "fail"),
            (ShellResult(1, 0, "regression"), "expected red"),
            (ShellResult(1, 0, "regression", error="the sandbox did not start"), "fail"),
            (ShellResult(0, 0, ""), "fail"),
            (ShellResult(1, 0, "bwrap: Operation not permitted"), "sandbox"),
            (
                ShellResult(None, 1, "bwrap: Operation not permitted", timed_out=True),
                "sandbox",
            ),
        ],
    )
    def test_marked_execution_status(
        self, tmp_project, tmp_path, config, srt_log, monkeypatch, kind, shell, expected
    ):
        spec = self.spec(tmp_project)
        marked = replace(
            getattr(spec, kind)[0],
            red_on_base=True,
            red_output="regression",
            sandbox=None if expected == "sandbox" else "host",
        )
        spec = replace(spec, **{"verify": (), "evidence": (), kind: (marked,)})
        monkeypatch.setattr(verify, "run_shell", lambda *args: shell)

        result = intake.check_acceptance(spec, config=config, data_dir=tmp_path / "data")

        assert result["summary"] == (
            f"{expected}(1)" if expected in ("fail", "sandbox") else expected
        )
        step = result["steps"][0]
        assert step["class"] == expected
        assert ("passed on the unchanged code" in step["tail"]) is (shell.exit_code == 0)
        assert shell.output in step["tail"]
        if shell.timed_out:
            assert "timed out after" in step["tail"]
        assert step["hint"] == (NOT_PERMITTED_HINT if expected == "sandbox" else None)

    @pytest.mark.usefixtures("srt_log")
    def test_stdout_still_proves_the_step_started_after_its_marker_is_removed(
        self, tmp_project, tmp_path, config
    ):
        sandbox_tmp = tmp_path / "sandbox"
        config.setdefault("isolation", {})["tmpdir"] = str(sandbox_tmp)
        command = (
            f"set -- {shlex.quote(str(sandbox_tmp))}/helmraiser-start-*.marker; "
            'test -f "$1" && rm -- "$1" || exit 99; echo real failure; exit 1'
        )
        spec = replace(
            self.spec(tmp_project),
            verify=(VerifyStep("check", command, red_on_base=True, red_output="real failure"),),
            evidence=(),
        )

        checked = intake.run_acceptance_check(spec, config=config, data_dir=tmp_path / "data")

        assert checked.payload is not None
        (result,) = checked.payload["commands"]
        assert result["exit_code"] == 1 and result["tail"] == "real failure"
        assert result["error"] is None
        assert checked.result["steps"][0]["class"] == "expected red"
        assert checked.failed == []

    def test_duplicate_names_keep_markers(self, tmp_project, tmp_path, config, srt_log):
        payload = preflight.run_preflight_steps(
            tmp_project,
            [VerifyStep("same", "true", red_on_base=True), VerifyStep("same", "true")],
            config=config,
            data_dir=tmp_path / "data",
        )
        first, second = payload["commands"]
        assert first["red_on_base"] is True
        assert "red_on_base" not in second
        assert payload["ok"] and first["passed"] and first["exit_code"] == 0
        result = preflight.normalize_scout_preflight(tmp_project, payload, ())
        assert [step["class"] for step in result["steps"]] == ["fail", "green"]

    @pytest.mark.parametrize(
        "marker,output,expected",
        [
            ("literal[x].*", "literal[x].*", "expected red"),
            ("literal[x].*", "literalxABC", "fail"),
            ("literal", "LITERAL", "fail"),
            (None, "ERR_MODULE_NOT_FOUND", "fail"),
            ("marker", "noise\n" * 10000 + "marker", "expected red"),
        ],
    )
    def test_marker_contract(self, tmp_project, marker, output, expected):
        command = {
            "red_on_base": True,
            "red_output": marker,
            "output": output,
            "tail": "short display",
            "exit_code": 1,
        }
        result = preflight.normalize_scout_preflight(tmp_project, {"commands": [command]}, ())
        step = result["steps"][0]
        assert step["class"] == expected
        if expected == "fail":
            assert (
                "has no red_output"
                if marker is None
                else "expected red_output text was not in the output"
            ) in step["tail"]
        assert command["tail"] == "short display"

    def spec(self, project, *, paths=(), body=""):
        return replace(
            parse_task(
                f"---\nid: check\ntitle: Check\nproject: {project}\n---\n{body}",
                project / "task.md",
                {},
            ),
            paths=paths,
            verify=(VerifyStep("verify", "echo verify", 7, "host"),),
            evidence=(EvidenceStep("evidence", "echo evidence", (), "works", 19, "host"),),
        )

    def test_order_timeouts_and_sandbox(self, tmp_project, tmp_path, monkeypatch):
        spec = self.spec(tmp_project)
        calls = []

        def run(repo, steps, **kwargs):
            calls.append((repo, steps, kwargs))
            return {"commands": []}

        monkeypatch.setattr(intake, "run_preflight_steps", run)
        assert intake.check_acceptance(spec, config={}, data_dir=tmp_path)["summary"] == "green"
        assert calls == [
            (
                tmp_project,
                [
                    VerifyStep("verify", "echo verify", 7, "host"),
                    VerifyStep("evidence", "echo evidence", 19, "host"),
                ],
                {
                    "config": {},
                    "data_dir": tmp_path,
                    "ref": "HEAD",
                    "task": "check",
                    "wait": True,
                    "on_wait": None,
                    "on_admitted": None,
                },
            )
        ]

    def test_runs_on_the_task_base_branch(self, tmp_project, tmp_path, config, srt_log):
        """A step reading a file only the task's base branch has is green there, not on HEAD."""
        main = git(tmp_project, "rev-parse", "--abbrev-ref", "HEAD")
        git(tmp_project, "checkout", "-b", "feature/programme")
        (tmp_project / "only-on-branch.txt").write_text("table\n")
        git(tmp_project, "add", "only-on-branch.txt")
        git(tmp_project, "commit", "-m", "branch-only file")
        git(tmp_project, "checkout", main)
        step = VerifyStep("table", "test -f only-on-branch.txt", 30, "host")
        spec = replace(self.spec(tmp_project), verify=(step,), evidence=())

        on_head = intake.check_acceptance(spec, config=config, data_dir=tmp_path / "data")
        on_base = intake.check_acceptance(
            replace(spec, base="feature/programme"), config=config, data_dir=tmp_path / "data"
        )

        assert on_head["steps"][0]["class"] == "fail"
        assert on_base["steps"][0]["class"] == "green"

    def test_missing_base_branch_is_an_error(self, tmp_project, tmp_path, config, srt_log):
        spec = replace(self.spec(tmp_project), base="feature/missing")
        result = intake.check_acceptance(spec, config=config, data_dir=tmp_path / "data")
        assert "refs/heads/feature/missing" in result["error"]

    @pytest.mark.parametrize(
        ("paths", "body", "target", "error", "classification"),
        [
            (("tests/new.py",), "", "tests/new.py", None, "expected red"),
            (("tests/new.py",), "", "tests/new.py", "the sandbox did not start", "fail"),
            ((), "Create `./tests/new.py:12`.", "tests/new.py", None, "expected red"),
            ((), "Create [tests/new.py::test_it](#test).", "tests/new.py", None, "expected red"),
            ((), "", "tests/new.py", None, "fail"),
            (("README.md",), "", "README.md", None, "fail"),
            (("tests/", "tests/*.py"), "", "tests/new.py", None, "fail"),
            (
                (),
                "Avoid /tests/new.py https://host/tests/new.py ../tests/new.py "
                "~/tests/new.py $ROOT/tests/new.py tests/*.py",
                "tests/new.py",
                None,
                "fail",
            ),
        ],
    )
    def test_classification_uses_full_output_and_only_task_mentions(
        self, tmp_project, tmp_path, monkeypatch, paths, body, target, error, classification
    ):
        spec = self.spec(tmp_project, paths=paths, body=body)
        # A command target alone is not a task promise to create that file.
        spec = replace(spec, verify=(VerifyStep("verify", f"pytest {target}"),))
        monkeypatch.setattr(
            intake,
            "run_preflight_steps",
            lambda *args, **kwargs: {
                "commands": [
                    {
                        "name": "verify",
                        "exit_code": 1,
                        "seconds": 0.2,
                        "output": f"ERROR: file or directory not found: {target}\nlater output",
                        "error": error,
                        "tail": "later output",
                        "hints": [],
                        "command": "private",
                    }
                ]
            },
        )
        result = intake.check_acceptance(spec, config={}, data_dir=tmp_path)
        assert result["steps"] == [
            {
                "name": "verify",
                "exit_code": 1,
                "seconds": 0.2,
                "class": classification,
                "hint": None,
                "tail": "later output",
            }
        ]

    @pytest.mark.parametrize(
        ("command", "output", "expected", "tracked"),
        [
            (None, _PYTEST_MISSING + "backend/tests/test_new.py", "expected red", False),
            (
                "pytest backend/tests/test_new.py::test_a",
                _PYTEST_MISSING + "backend/tests/test_new.py::test_a",
                "expected red",
                False,
            ),
            (
                'pytest "backend/tests/test_new.py::test_a"',
                _PYTEST_MISSING + '"backend/tests/test_new.py::test_a"',
                "expected red",
                False,
            ),
            (
                "pytest backend/tests/test_new.py.bak::test_a",
                _PYTEST_MISSING + "backend/tests/test_new.py.bak::test_a",
                "fail",
                False,
            ),
            (
                "node backend/tests/test_new.py::test_a",
                "Error: Cannot find module 'backend/tests/test_new.py::test_a'",
                "fail",
                False,
            ),
            (
                "cd backend && pytest tests/test_new.py",
                _PYTEST_MISSING + "tests/test_new.py",
                "expected red",
                False,
            ),
            (
                "set -e\ncd backend && pytest tests/test_new.py",
                _PYTEST_MISSING + "tests/test_new.py",
                "expected red",
                False,
            ),
            (
                "(cd backend && pytest tests/test_new.py)",
                _PYTEST_MISSING + "tests/test_new.py",
                "expected red",
                False,
            ),
            (
                'cd "backend" && pytest tests/test_new.py',
                _PYTEST_MISSING + "tests/test_new.py",
                "expected red",
                False,
            ),
            (
                "set -e; cd 'backend' && pytest tests/test_new.py",
                _PYTEST_MISSING + "tests/test_new.py",
                "expected red",
                False,
            ),
            (
                "true && cd backend && pytest tests/test_new.py",
                _PYTEST_MISSING + "tests/test_new.py",
                "expected red",
                False,
            ),
            (
                "# setup\ncd backend && pytest tests/test_new.py::test_a",
                _PYTEST_MISSING + "tests/test_new.py::test_a",
                "expected red",
                False,
            ),
            (
                "cd backend && pytest backend/tests/test_new.py",
                _PYTEST_MISSING + "backend/tests/test_new.py",
                "expected red",
                False,
            ),
            ("pytest tests/test_new.py", _PYTEST_MISSING + "tests/test_new.py", "fail", False),
            (
                'cd backend && pytest "tests/test_new.py backup"',
                _PYTEST_MISSING + "tests/test_new.py backup",
                "fail",
                False,
            ),
            *[
                (
                    f"cd backend && python {target}",
                    f"python: can't open file '{target}': [Errno 2] No such file or directory",
                    expected,
                    False,
                )
                for target, expected in (
                    ("tests/test_new.py", "expected red"),
                    ("old/tests/test_new.py", "fail"),
                    ("tests/test_new.py.bak", "fail"),
                )
            ],
            (
                "cd backend && python old/tests/test_new.py",
                "python: can't open file '/checkout/backend/old/tests/test_new.py': "
                "[Errno 2] No such file or directory",
                "fail",
                False,
            ),
            (
                "python backend/tests/test_new.py",
                "python: can't open file '/checkout/backend/tests/test_new.py': "
                "[Errno 2] No such file or directory",
                "expected red",
                False,
            ),
            *[
                (
                    f"cd backend && python -c \"open('{target}')\"",
                    f"FileNotFoundError: [Errno 2] No such file or directory: '{target}'",
                    expected,
                    False,
                )
                for target, expected in (
                    ("tests/test_new.py", "expected red"),
                    ("old/tests/test_new.py", "fail"),
                    ("tests/test_new.py.bak", "fail"),
                )
            ],
            (
                "cd backend && python -c \"import os; os.link('tests/test_new.py', 'copy.py')\"",
                "FileNotFoundError: [Errno 2] No such file or directory: "
                "'tests/test_new.py' -> 'copy.py'",
                "expected red",
                False,
            ),
            (
                "cd backend && python -c \"import os; os.link('copy.py', 'tests/test_new.py')\"",
                "FileNotFoundError: [Errno 2] No such file or directory: "
                "'copy.py' -> 'tests/test_new.py'",
                "fail",
                False,
            ),
            (42, _PYTEST_MISSING + "tests/test_new.py", "fail", False),
            *[
                (
                    f"cd {directory} && pytest tests/test_new.py",
                    _PYTEST_MISSING + "tests/test_new.py",
                    "fail",
                    False,
                )
                for directory in (
                    "other",
                    "../backend",
                    '"$DIR"',
                    "/backend",
                    "~/backend",
                    "back*",
                    'back"end"',
                )
            ],
            (
                "cd back && pytest end/tests/test_new.py",
                _PYTEST_MISSING + "end/tests/test_new.py",
                "fail",
                False,
            ),
            *[
                (command, _PYTEST_MISSING + "tests/test_new.py", "fail", False)
                for command in (
                    "echo 'setup; cd backend && true'; pytest tests/test_new.py",
                    r"echo \; cd backend && pytest tests/test_new.py",
                    "# setup; cd backend\npytest tests/test_new.py",
                    "echo setup | cd backend && pytest tests/test_new.py",
                )
            ],
            (
                "cd backend && pytest tests/test_new.py",
                "AssertionError: " + _PYTEST_MISSING + "tests/test_new.py",
                "fail",
                False,
            ),
            (
                "cd backend && pytest tests/test_new.py",
                _PYTEST_MISSING + "tests/test_new.py",
                "fail",
                True,
            ),
        ],
    )
    def test_missing_target(self, tmp_project, command, output, expected, tracked):
        candidate = "backend/tests/test_new.py"
        if tracked:
            path = tmp_project / candidate
            path.parent.mkdir(parents=True)
            path.write_text("")
            git(tmp_project, "add", candidate)
            git(tmp_project, "commit", "-m", "Add test at HEAD")
        result = {"exit_code": 4, "output": output}
        if command is not None:
            result["command"] = command
        assert preflight.classify_preflight_step(tmp_project, result, (candidate,)) == expected

    def test_preflight_error(self, tmp_project, tmp_path, monkeypatch):
        def unavailable(*args, **kwargs):
            raise PreflightError("no sandbox")

        monkeypatch.setattr(intake, "run_preflight_steps", unavailable)
        assert intake.check_acceptance(self.spec(tmp_project), config={}, data_dir=tmp_path) == {
            "summary": "fail(1)",
            "error": "no sandbox",
            "steps": [],
        }

    def test_run_acceptance_check_result_and_failed(self, tmp_project, tmp_path, monkeypatch):
        spec = replace(
            self.spec(tmp_project, body="Create `tests/new.py`."),
            verify=(VerifyStep("green", "true"), VerifyStep("missing", "pytest tests/new.py")),
            evidence=(
                EvidenceStep("failing", "echo broken", (), "works"),
                # The reported name differs so command pairing must use position, not name.
                EvidenceStep("blocked", "echo blocked", (), "works"),
            ),
        )
        tail = "x" * 2000
        payload = {
            "commands": [
                {"name": "green", "exit_code": 0},
                {
                    "name": "missing",
                    "exit_code": 4,
                    "output": "ERROR: file or directory not found: tests/new.py",
                },
                {"name": "failing", "exit_code": 1, "tail": "PREFIX" + tail},
                {"name": "sandboxed", "exit_code": 1, "tail": "denied", "hints": [DENIED_HINT]},
            ]
        }
        monkeypatch.setattr(intake, "run_preflight_steps", lambda *args, **kwargs: payload)

        checked = intake.run_acceptance_check(spec, config={}, data_dir=tmp_path)

        assert checked.result == intake.check_acceptance(spec, config={}, data_dir=tmp_path)
        assert checked.payload is payload
        assert [step["class"] for step in checked.result["steps"]] == [
            "green",
            "expected red",
            "fail",
            "sandbox",
        ]
        assert checked.failed == ["failing", "sandboxed"]
        assert checked.feedback() == (
            f"Step: failing\nCommand: echo broken\nOutput:\n{tail}\n\n"
            "Step: sandboxed\nCommand: echo blocked\nOutput:\ndenied"
        )

    def test_run_acceptance_check_feedback_redacts_secrets(
        self, tmp_project, tmp_path, monkeypatch
    ):
        project_toml(
            tmp_project,
            '[defaults.env]\nSERVICE_TOKEN = "token-secret"\n\n'
            '[[services]]\nname = "postgres"\nimage = "postgres:16"\nport = 5432\n'
            'provides = { DATABASE_URL = "postgresql://app:service-secret@{host}:{port}/app" }\n',
        )
        tail = (
            "SERVICE_TOKEN=token-secret\n"
            "DATABASE_URL=postgresql://app:service-secret@127.0.0.1:54321/app\n"
            "postgresql://admin:url-password@db.internal:5432/app"
        )
        monkeypatch.setattr(
            intake,
            "run_preflight_steps",
            lambda *args, **kwargs: {
                "commands": [{"name": "verify", "exit_code": 1, "tail": tail}],
                "services": [{"name": "postgres", "host_port": 54321}],
            },
        )
        environment_values = Mock(wraps=intake.step_environment_values)
        monkeypatch.setattr(intake, "step_environment_values", environment_values)
        spec = self.spec(tmp_project)
        checked = intake.run_acceptance_check(spec, config={}, data_dir=tmp_path)
        assert intake.check_acceptance(spec, config={}, data_dir=tmp_path) == checked.result
        environment_values.assert_not_called()

        feedback = checked.feedback()

        assert "SERVICE_TOKEN=<redacted:SERVICE_TOKEN>" in feedback
        assert "DATABASE_URL=<redacted:DATABASE_URL>" in feedback
        assert "postgresql://admin:<redacted>@db.internal:5432/app" in feedback
        for secret in ("token-secret", "service-secret", "url-password"):
            assert secret not in feedback
        assert checked.result["steps"][0]["tail"] == tail

    def test_remote_checks_scout_redacts_overlapping_env_and_service_values(
        self, tmp_project, tmp_path, monkeypatch
    ):
        project_toml(
            tmp_project,
            '[defaults.env]\nDSN = "host=127.0.0.1 password=project-secret"\n'
            'TOKEN = "service-secret"\n'
            '[[services]]\nname = "postgres"\nimage = "postgres:16"\nport = 5432\n'
            'provides = { PGHOST = "{host}", AUTH = "service-secret@{host}:{port}", '
            'MULTILINE = "start\\nprivate-{port}" }\n',
        )
        output = (
            "start\nprivate-54321\nhost=127.0.0.1 password=project-secret\n127.0.0.1\n"
            "service-secret@127.0.0.1:54321\nservice-secret@127.0.0.1:54322\n"
            "postgres://admin:url-password@db.internal/app"
        )
        tail = output.removeprefix("start\n")  # The display tail splits a service value.
        payload = {
            "host": {"name": "lab"},
            "services": [],
            "commands": [{"name": "verify", "exit_code": 1, "output": output, "tail": tail}],
        }
        monkeypatch.setattr(intake, "run_preflight_steps", lambda *args, **kwargs: payload)
        spec = replace(self.spec(tmp_project), verify=(VerifyStep("verify", "check"),), evidence=())

        checked = _acceptance_callback({}, tmp_path)(spec)

        assert checked.feedback() == (
            "Step: verify\nCommand: check\nOutput:\n<redacted:MULTILINE>\n"
            "<redacted:DSN>\n<redacted:PGHOST>\n<redacted:AUTH>\n<redacted:AUTH>\n"
            "postgres://admin:<redacted>@db.internal/app"
        )
        assert checked.result["steps"][0]["tail"] == tail

    @pytest.mark.parametrize(
        ("code", "marker", "diagnostic"),
        [
            (0, "expected", "passed on the unchanged code"),
            (1, None, "has no red_output"),
            (1, "expected", "expected red_output text was not in the output"),
        ],
    )
    def test_remote_checks_scout_keeps_red_on_base_diagnostics(
        self, tmp_project, tmp_path, monkeypatch, code, marker, diagnostic
    ):
        project_toml(tmp_project, SERVICE)
        tail = "redis://127.0.0.1:54321/0" if code else ""
        command = {
            "name": "verify",
            "exit_code": code,
            "red_on_base": True,
            "red_output": marker,
            "output": f"earlier lines\n{tail}\n" if code else "",
            "tail": tail,
        }
        payload = {"host": {"name": "lab"}, "services": [], "commands": [command]}
        monkeypatch.setattr(intake, "run_preflight_steps", lambda *args, **kwargs: payload)
        spec = replace(
            self.spec(tmp_project),
            verify=(VerifyStep("verify", "check", red_on_base=True, red_output=marker),),
            evidence=(),
        )

        checked = _acceptance_callback({}, tmp_path)(spec)

        assert checked.failed == ["verify"]
        normalized = checked.result["steps"][0]["tail"]
        assert diagnostic in normalized
        expected = normalized.replace(tail, "<redacted:REDIS_URL>") if tail else normalized
        assert checked.feedback() == f"Step: verify\nCommand: check\nOutput:\n{expected}"

    def test_run_acceptance_check_preflight_error(self, tmp_project, tmp_path, monkeypatch):
        def unavailable(*args, **kwargs):
            raise PreflightError("no sandbox")

        monkeypatch.setattr(intake, "run_preflight_steps", unavailable)

        checked = intake.run_acceptance_check(self.spec(tmp_project), config={}, data_dir=tmp_path)

        assert checked.result == {"summary": "fail(1)", "error": "no sandbox", "steps": []}
        assert checked.payload is None
        assert checked.failed == []
        assert checked.feedback() == ""

    def test_executes_in_throwaway_worktree(self, tmp_project, tmp_path, config, srt_log):
        spec = replace(
            self.spec(tmp_project),
            verify=(VerifyStep("verify", "echo verify"),),
            evidence=(EvidenceStep("evidence", "echo evidence", (), "works"),),
        )
        result = intake.check_acceptance(spec, config=config, data_dir=tmp_path / "data")
        assert result["summary"] == "green"
        assert [step["tail"] for step in result["steps"]] == ["verify", "evidence"]
        calls = srt_calls(srt_log)
        assert len(calls) == 2
        assert_cleaned_up(tmp_project, tmp_path / "data", Path(calls[0]["cwd"]))


@pytest.fixture
def remote_check_config(remote_host, config, tmp_path, monkeypatch):
    project = remote_host.batch.project
    config.update(
        hosts=remote_host.config["hosts"], remote_projects={str(project): {"verify": ["lab"]}}
    )
    config.setdefault("isolation", {})["tmpdir"] = str(tmp_path / "check-tmp")
    monkeypatch.setattr(ProcessIsolation, "check_available", lambda self: None)
    return config


def _no_local_worktree(*args, **kwargs):
    pytest.fail("preflight must not create a local worktree for a completed remote batch")


def _assert_remote_check_removed(remote, config, run_id):
    key = remote_steps.project_key(remote.batch.project)
    assert not (remote.host.root / "worktrees" / key / run_id).exists()
    assert not (remote.host.root / "runs" / run_id).exists()
    assert not remote_steps._run_lock_path(remote.host, remote.data_dir, run_id).exists()
    assert not (Path(config["isolation"]["tmpdir"]) / f"helmraiser-preflight-{run_id}").exists()
    assert remote.mirror.is_dir()


def test_remote_checks_verify_runs_without_local_worktree(
    remote_host, remote_check_config, monkeypatch
):
    remote = remote_host
    repo = remote.batch.project
    # Check the requested commit, not the newer HEAD, and use only project defaults.
    ref = "refs/heads/check-base"
    git(repo, "branch", "check-base", remote.batch.base)
    project_toml(
        repo,
        '[defaults]\nsetup = "touch setup.txt"\n[defaults.env]\nCHECK_TEXT = "prepared"\n',
    )
    monkeypatch.setattr(preflight, "create_throwaway_worktree", _no_local_worktree)
    steps = [
        VerifyStep("location", 'printf "%s\\n" "$HELMRAISER_WORKTREE"'),
        VerifyStep(
            "defaults",
            'test -f setup.txt && printf "%s:%s\\n" "$CHECK_TEXT" "$HELMRAISER_BASE_SHA"',
        ),
    ]

    payload = run_preflight_steps(
        repo, steps, config=remote_check_config, data_dir=remote.data_dir, ref=ref
    )

    worktree = remote.worktree.with_name(payload["run_id"])
    host = payload["host"]
    assert host["name"] == "lab" and host["seconds"] >= 0.0
    assert set(host["timings"]) == {"sync", "setup", "services", "steps"}
    commands = payload["commands"]
    assert payload == {
        "repo": str(repo),
        "head": remote.batch.base,
        "run_id": worktree.name,
        "worktree": str(worktree),
        "setup": None,
        "services": [],
        "host": host,
        "commands": commands,
        "warnings": [],
        "error": None,
        "ok": True,
        "wait": None,
    }
    assert len(commands) == len(steps)
    for command, step, output in zip(
        commands, steps, [str(worktree), f"prepared:{remote.batch.base}"], strict=True
    ):
        assert command == {
            "name": step.name,
            "command": step.run,
            "exit_code": 0,
            "passed": True,
            "timed_out": False,
            "error": None,
            "seconds": command["seconds"],
            "sandbox": "srt",
            "output": output,
            "tail": output,
            "hints": [],
        }
    _assert_remote_check_removed(remote, remote_check_config, worktree.name)
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert not (remote.data_dir / "runs").exists()
    assert not (remote.data_dir / "helmraiser.db").exists()


def test_remote_checks_private_tmp_with_fetched_logs(remote_host, remote_check_config, monkeypatch):
    remote = remote_host
    repo = remote.batch.project
    marker = "red marker only in the full log"
    red_command = f"printf '%s\\n' '{marker}' one two three four; exit 7"
    remote_check_config.update(verify_tail_lines=2, verify_excerpt_lines=2, verify_excerpt_chars=80)
    monkeypatch.setattr(preflight, "create_throwaway_worktree", _no_local_worktree)

    def check_excerpt(check_batch, *args):
        assert stat.S_IMODE(check_batch.logs_dir.stat().st_mode) == 0o700
        results = remote_steps.run_remote_batch(check_batch, *args)
        assert results is not None
        assert marker not in results[0].tail
        assert results[0].log
        log = Path(results[0].log)
        assert log.parent == check_batch.logs_dir and log.is_file()
        assert marker in log.read_text(encoding="utf-8")
        assert stat.S_IMODE(check_batch.logs_dir.stat().st_mode) == 0o700
        return results

    monkeypatch.setattr(preflight, "run_remote_batch", check_excerpt)
    previous = os.umask(0o022)
    try:
        payload = run_preflight_steps(
            repo,
            [
                VerifyStep("red", red_command, red_on_base=True, red_output=marker),
                VerifyStep("denied", "printf 'EACCES: permission denied\\n' >&2; exit 8"),
            ],
            config=remote_check_config,
            data_dir=remote.data_dir,
            tail=1,
        )
    finally:
        os.umask(previous)

    assert payload["host"]["name"] == "lab" and not payload["ok"]
    red, denied = payload["commands"]
    assert (red["exit_code"], denied["exit_code"]) == (7, 8)
    assert red["red_on_base"] is True and red["red_output"] == marker
    assert red["output"].splitlines() == [marker, "one", "two", "three", "four"]
    assert red["tail"] == "four"
    assert denied["hints"] == [DENIED_HINT]
    normalized = preflight.normalize_scout_preflight(repo, payload, ())
    assert [step["class"] for step in normalized["steps"]] == ["expected red", "sandbox"]
    _assert_remote_check_removed(remote, remote_check_config, payload["run_id"])


def test_remote_checks_scout_retry_redacts_service_values(remote_host, remote_check_config):
    remote = remote_host
    repo = remote.batch.project
    # Use the fake host's real service pipeline with fake Docker and no sockets or relays.
    sitecustomize = remote.host.root.parent / "sitecustomize.py"
    with sitecustomize.open("a") as stream:
        stream.write(
            'if sys.orig_argv[1:3] == ["-m", "helmraiser"]:\n'
            "    from helmraiser.loop import services\n"
            "    from helmraiser.isolation import process\n"
            "    services.port_ready = lambda port: True\n"
            "    services.free_port = lambda: 54321\n"
            "    process.relay_argv = lambda argv, ports: argv\n"
        )
    project_toml(
        repo,
        '[[services]]\nname = "redis"\nimage = "redis:7"\nport = 6379\n'
        'provides = { FIXED_TOKEN = "fixed-secret", '
        'DYNAMIC_TOKEN = "secret-{{redis}}-{host}-{port}-{port}" }\n',
    )
    command = 'printf "%s\\n" "diagnostic" "$FIXED_TOKEN" "$DYNAMIC_TOKEN"; exit 5'
    spec = replace(
        parse_task(f"---\nid: check\ntitle: Check\nproject: {repo}\n---\n", repo / "task.md", {}),
        verify=(VerifyStep("verify", command),),
    )
    checked = _acceptance_callback(remote_check_config, remote.data_dir)(spec)

    assert checked.payload is not None and checked.payload["host"]["name"] == "lab"
    assert checked.payload["services"] == []
    assert set(checked.result) == {"summary", "error", "steps"}
    assert checked.failed == ["verify"]
    assert checked.result["steps"][0]["tail"] == (
        "diagnostic\nfixed-secret\nsecret-{redis}-127.0.0.1-54321-54321"
    )
    assert checked.feedback() == (
        f"Step: verify\nCommand: {command}\n"
        "Output:\ndiagnostic\n<redacted:FIXED_TOKEN>\n<redacted:DYNAMIC_TOKEN>"
    )


def _check_location(remote, config, *, sandbox=None):
    return run_preflight_steps(
        remote.batch.project,
        [VerifyStep("location", 'printf "%s\\n" "$HELMRAISER_WORKTREE"', sandbox=sandbox)],
        config=config,
        data_dir=remote.data_dir,
    )


def test_private_tmp_refuses_existing_directory(remote_host, remote_check_config, monkeypatch):
    run_id = preflight.resolve_run_id(None)
    monkeypatch.setattr(preflight, "resolve_run_id", lambda _: run_id)
    root = Path(remote_check_config["isolation"]["tmpdir"])
    folder = root / f"helmraiser-preflight-{run_id}"
    folder.mkdir(parents=True)
    folder.chmod(0o755)
    sentinel = folder / "sentinel"
    sentinel.write_text("leave me alone", encoding="utf-8")

    payload = _check_location(remote_host, remote_check_config)

    assert payload["ok"] is False
    assert "could not create preflight temporary directory:" in payload["error"]
    assert str(folder) in payload["error"]
    assert payload["commands"] == []
    assert payload["host"] is None
    assert remote_host.ssh_log.read_text() == ""
    assert stat.S_IMODE(folder.stat().st_mode) == 0o755
    assert list(folder.iterdir()) == [sentinel]
    assert sentinel.read_text(encoding="utf-8") == "leave me alone"


def _drop_calls(remote):
    commands = [
        shlex.split(json.loads(line)[-1]) for line in remote.ssh_log.read_text().splitlines()
    ]
    return [args for args in commands if args[1:3] == ["host-exec", "drop"]]


@pytest.mark.parametrize("reason", ["unreachable", "ineligible", "setup", "configuration"])
def test_remote_checks_fallback_uses_local_worktree(
    remote_host, remote_check_config, srt_log, monkeypatch, reason
):
    remote = remote_host
    repo = remote.batch.project
    config = remote_check_config
    sandbox = None
    if reason == "unreachable":
        monkeypatch.setenv("FAKE_SSH_UNREACHABLE", "1")
    elif reason == "ineligible":
        sandbox = "host"
    elif reason == "configuration":
        config["remote_projects"] = "invalid"
    else:
        setup = (
            f'case "$HELMRAISER_WORKTREE" in {shlex.quote(str(remote.host.root))}/*) exit 47;; esac'
        )
        project_toml(repo, f"[defaults]\nsetup = {json.dumps(setup)}\n")

    payload = _check_location(remote, config, sandbox=sandbox)

    worktree = str(worktree_manager(repo).path_for("preflight", payload["run_id"]))
    assert payload["ok"] and payload["worktree"] == worktree
    assert payload["commands"][0]["output"] == worktree
    assert (
        len(srt_calls(srt_log))
        == {"unreachable": 1, "ineligible": 0, "setup": 2, "configuration": 1}[reason]
    )
    placement = payload["host"]
    if reason == "unreachable":
        fallback = placement["fallback"]
        assert "Connection refused" in fallback
        assert remote.ssh_log.read_text()
    elif reason == "ineligible":
        fallback = "ineligible: step uses sandbox: host"
        assert remote.ssh_log.read_text() == ""
    elif reason == "configuration":
        fallback = "remote_projects must be an object"
        assert remote.ssh_log.read_text() == ""
    else:
        fallback = "setup failed on the host"
        assert payload["setup"]["ok"]
        (drop,) = _drop_calls(remote)
        assert drop[4] == payload["run_id"]
        _assert_remote_check_removed(remote, config, payload["run_id"])
    assert placement == {"name": None, "fallback": fallback}
    assert_cleaned_up(repo, remote.data_dir, payload)


@pytest.mark.parametrize("evidence_only", [False, True])
def test_remote_checks_without_verify_opt_in(
    remote_host, remote_check_config, srt_log, evidence_only
):
    remote = remote_host
    repo = remote.batch.project
    remote_check_config["remote_projects"] = (
        {str(repo): {"evidence": ["lab"]}} if evidence_only else {}
    )

    payload = _check_location(remote, remote_check_config)

    assert payload["ok"] and payload["host"] is None
    (local_call,) = srt_calls(srt_log)
    assert payload["commands"][0]["output"] == local_call["cwd"] == payload["worktree"]
    assert remote.ssh_log.read_text() == ""
    assert_cleaned_up(repo, remote.data_dir, payload)


def test_remote_checks_failed_drop_warns_and_keeps_lock(
    remote_host, remote_check_config, monkeypatch
):
    remote = remote_host
    run_remote = hosts.run_remote

    def refuse_drop(host, command, **kwargs):
        if shlex.split(command)[1:3] == ["host-exec", "drop"]:
            return subprocess.CompletedProcess([], 1, "", "drop refused")
        return run_remote(host, command, **kwargs)

    monkeypatch.setattr(hosts, "run_remote", refuse_drop)
    payload = _check_location(remote, remote_check_config)

    run_id = payload["run_id"]
    assert payload["ok"] and payload["host"]["name"] == "lab"
    assert payload["commands"][0]["tail"] == payload["worktree"]
    assert payload["warnings"] == ["lab: preflight cleanup failed (drop refused)"]
    assert remote_steps._run_lock_path(remote.host, remote.data_dir, run_id).is_file()
    assert Path(payload["worktree"]).is_dir() and (remote.host.root / "runs" / run_id).is_dir()
    assert not (
        Path(remote_check_config["isolation"]["tmpdir"]) / f"helmraiser-preflight-{run_id}"
    ).exists()


@pytest.mark.parametrize("sigterm", [False, True], ids=["keyboard-interrupt", "sigterm"])
def test_preflight_cap_remote_checks_interruption_still_drops(
    remote_host, remote_check_config, monkeypatch, sigterm
):
    remote = remote_host
    interrupted = []

    def interrupt(check_batch, config, data_dir, on_event):
        assert remote_steps.run_remote_batch(check_batch, config, data_dir, lambda *_: None)
        (local_check,) = active_checks(data_dir)
        assert local_check["repo"] == str(remote.batch.project)
        assert remote_steps._run_lock_path(remote.host, data_dir, check_batch.run_id).is_file()
        assert check_batch.logs_dir.is_dir()
        interrupted.append(check_batch.run_id)
        if sigterm:
            installed = signal.getsignal(signal.SIGTERM)
            assert callable(installed) and installed is not original_handler
            installed(signal.SIGTERM, None)  # Simulate delivery without signalling the host.
        else:
            raise KeyboardInterrupt

    def original_handler(_signum, _frame):
        pytest.fail("the check did not install its own SIGTERM handler")

    monkeypatch.setattr(preflight, "run_remote_batch", interrupt)
    monkeypatch.setattr(preflight, "create_throwaway_worktree", _no_local_worktree)
    previous = signal.signal(signal.SIGTERM, original_handler)
    try:
        with pytest.raises(KeyboardInterrupt):
            _check_location(remote, remote_check_config)
        assert signal.getsignal(signal.SIGTERM) is original_handler
    finally:
        signal.signal(signal.SIGTERM, previous)

    assert active_check(remote.data_dir) is None
    assert not list(remote.data_dir.glob("preflight.active*.json"))
    assert not list(remote.data_dir.glob(".preflight.active*.tmp"))
    (run_id,) = interrupted
    (drop,) = _drop_calls(remote)
    assert drop[4] == run_id
    _assert_remote_check_removed(remote, remote_check_config, run_id)


class TestRunPreflight:
    @pytest.mark.parametrize("sandbox", ["host", None], ids=["host", "srt"])
    def test_permission_hints_respect_step_sandbox(
        self, tmp_project: Path, tmp_path: Path, config: dict, srt_log: Path, sandbox
    ):
        payload = run_preflight_steps(
            tmp_project,
            [
                VerifyStep(
                    "check", "printf 'EACCES: permission denied\\n' >&2; exit 1", sandbox=sandbox
                )
            ],
            config=config,
            data_dir=tmp_path / "data",
        )

        assert payload["ok"] is False and payload["error"] is None
        (result,) = payload["commands"]
        assert result["exit_code"] == 1 and result["passed"] is False
        assert result["sandbox"] == (sandbox or "srt")
        assert result["hints"] == ([] if sandbox == "host" else [DENIED_HINT])
        classification = "fail" if sandbox == "host" else "sandbox"
        assert preflight.classify_preflight_step(tmp_project, result, ()) == classification
        normalized = preflight.normalize_scout_preflight(tmp_project, payload, ())
        assert normalized["summary"] == f"{classification}(1)"
        assert len(srt_calls(srt_log)) == (0 if sandbox == "host" else 1)
        assert_cleaned_up(tmp_project, tmp_path / "data", payload)

    @pytest.mark.parametrize("configured", [False, True])
    def test_private_tmp_local(
        self, tmp_project, tmp_path, config, srt_log, monkeypatch, configured
    ):
        root = tmp_path / "temporary"
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(root))
        if configured:
            config.setdefault("isolation", {})["tmpdir"] = str(root)
        else:
            root.mkdir()
            config.setdefault("isolation", {}).pop("tmpdir", None)
        previous = os.umask(0o022)
        try:
            payload = run_preflight(
                tmp_project,
                [
                    'test -d "$HELMRAISER_EVIDENCE_DIR" && '
                    "stat -c '%a' -- \"${HELMRAISER_EVIDENCE_DIR%/*}\" && "
                    'echo "$HELMRAISER_EVIDENCE_DIR"'
                ],
                config=config,
                data_dir=tmp_path / "data",
            )
        finally:
            os.umask(previous)
        folder = root / f"helmraiser-preflight-{payload['run_id']}"
        assert payload["ok"]
        assert payload["commands"][0]["tail"].splitlines() == ["700", str(folder / "evidence")]
        assert Path(srt_calls(srt_log)[0]["argv"][1]).parent == folder
        assert not folder.exists()
        assert root.exists()
        assert not (tmp_path / "data" / "runs").exists()
        assert preflight.RunDir("ordinary", tmp_path).path == tmp_path / "runs" / "ordinary"

    def test_named_steps_preserve_names_timeouts_and_full_output(
        self,
        tmp_project: Path,
        tmp_path: Path,
        config: dict,
        srt_log: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        original = preflight.run_step
        seen: list[tuple[str, int]] = []

        def recording(step, *args, **kwargs):
            seen.append((step.name, step.timeout))
            return original(step, *args, **kwargs)

        monkeypatch.setattr(preflight, "run_step", recording)
        steps = (
            VerifyStep("quick", "printf 'first line\\ncomplete output'", 7),
            VerifyStep("slow", "printf 'earlier line\\nsecond output'", 19),
        )

        payload = run_preflight_steps(
            tmp_project, steps, config=config, data_dir=tmp_path / "data", tail=1
        )

        assert seen == [("quick", 7), ("slow", 19)]
        assert [item["name"] for item in payload["commands"]] == ["quick", "slow"]
        # tail=1 shows only the last line; the step payload keeps the whole output.
        assert [item["output"] for item in payload["commands"]] == [
            "first line\ncomplete output",
            "earlier line\nsecond output",
        ]

    @pytest.mark.parametrize(
        "shell",
        [
            ShellResult(None, 1, "partial output", timed_out=True),
            ShellResult(None, 0, "cannot launch", error="cannot launch"),
        ],
    )
    def test_execution_status_payload_and_serialization(
        self, tmp_project, tmp_path, config, srt_log, monkeypatch, shell
    ):
        monkeypatch.setattr(verify, "run_shell", lambda *args: shell)
        step = VerifyStep("marked", "mocked", red_on_base=True)
        payload = run_preflight_steps(
            tmp_project, [step], config=config, data_dir=tmp_path / "data"
        )
        command = payload["commands"][0]
        assert command["timed_out"] is shell.timed_out
        assert command["error"] == shell.error
        result = verify.run_step(step, tmp_project, "serialization", 40)
        assert result.timed_out is shell.timed_out
        assert result.error == shell.error
        assert verify.VerifyResult.from_dict(result.as_dict()) == result
        legacy = result.as_dict()
        del legacy["timed_out"], legacy["error"]
        assert verify.VerifyResult.from_dict(legacy) == replace(result, timed_out=False, error=None)

    def test_setup_env_and_commands_under_the_verify_sandbox_settings(
        self, tmp_project: Path, tmp_path: Path, config: dict, srt_log: Path
    ):
        project_toml(
            tmp_project,
            '[defaults]\nsetup = "echo made > setup.txt"\n\n[defaults.env]\nFOO = "bar"\n',
        )
        data_dir = tmp_path / "data"
        head = git(tmp_project, "rev-parse", "HEAD")

        payload = run_preflight(
            tmp_project,
            [
                'test -f setup.txt && echo "FOO=$FOO in $HELMRAISER_WORKTREE"',
                "echo 'Error: listen EPERM: operation not permitted /tmp/tsx-1/2.pipe' >&2; exit 1",
            ],
            config=config,
            data_dir=data_dir,
        )

        assert payload["ok"] is False and payload["error"] is None
        assert payload["head"] == head
        assert payload["setup"]["ok"] is True and payload["setup"]["exit_code"] == 0
        assert payload["setup"]["sandbox"] == "srt"
        first, second = payload["commands"]
        assert first["exit_code"] == 0 and first["sandbox"] == "srt"
        assert f"FOO=bar in {payload['worktree']}" in first["tail"]
        assert first["hints"] == []
        assert second["exit_code"] == 1 and second["hints"] == [SOCKET_HINT]
        calls = srt_calls(srt_log)
        assert [call["cwd"] for call in calls] == [payload["worktree"]] * 3
        assert [Path(call["argv"][1]).name for call in calls] == [
            "srt-settings-setup.json",
            "srt-settings-verify.json",
            "srt-settings-verify.json",
        ]
        assert calls[0]["FOO"] == "bar"
        assert [call["HELMRAISER_BASE_SHA"] for call in calls] == [head] * 3
        srt_settings = calls[0]["settings"]["filesystem"]
        assert srt_settings["allowWrite"][0] == payload["worktree"]
        assert (
            Path(payload["worktree"]).parent
            == worktree_manager(tmp_project).path_for("preflight", "unused").parent
        )
        assert_cleaned_up(tmp_project, data_dir, payload)

    def test_worktree_dir_is_honoured(
        self, tmp_project: Path, tmp_path: Path, config: dict, srt_log: Path
    ):
        project_toml(tmp_project, f'[defaults]\nworktree_dir = "{tmp_path / "trees"}"\n')

        payload = run_preflight(tmp_project, ["true"], config=config, data_dir=tmp_path / "data")

        assert payload["ok"] is True
        assert Path(payload["worktree"]).parent == (tmp_path / "trees").resolve()
        assert_cleaned_up(tmp_project, tmp_path / "data", payload)

    def test_services_start_as_for_a_run_and_are_removed(
        self,
        tmp_project: Path,
        tmp_path: Path,
        config: dict,
        srt_log: Path,
        fake_docker: FakeDocker,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setattr(services, "port_ready", lambda port: True)
        project_toml(tmp_project, SERVICE)

        payload = run_preflight(
            tmp_project, ["redis-cli -u $REDIS_URL ping"], config=config, data_dir=tmp_path / "d"
        )

        assert payload["ok"] is True, payload
        (service,) = payload["services"]
        assert service["name"] == "redis" and service["provides"] == ["REDIS_URL"]
        (call,) = srt_calls(srt_log)
        port = service["host_port"]
        assert call["REDIS_URL"] == f"redis://127.0.0.1:{port}/0"
        assert f"127.0.0.1:{port}" in call["settings"]["network"]["allowedDomains"]
        assert f"for __sq_port in {port}; do" in call["argv"][-1]
        assert fake_docker.containers() == {}
        assert_cleaned_up(tmp_project, tmp_path / "d", payload)

    @pytest.mark.parametrize("sandbox", ["host", None], ids=["host", "srt"])
    def test_a_refused_port_gets_the_hint_unless_a_service_provides_it(
        self,
        tmp_project: Path,
        tmp_path: Path,
        config: dict,
        srt_log: Path,
        fake_docker: FakeDocker,
        monkeypatch: pytest.MonkeyPatch,
        sandbox,
    ):
        # The fake srt does not run relayed commands: feed the hints the refusals directly.
        monkeypatch.setattr(services, "port_ready", lambda port: True)
        refused = (
            "Error: connect ECONNREFUSED 127.0.0.1:56379\n"
            "Error: connect ECONNREFUSED 127.0.0.1:56380\n"
        )
        monkeypatch.setattr(
            preflight,
            "sandbox_hints",
            lambda _output, ports, *, sandboxed: sandbox_hints(refused, ports, sandboxed=sandboxed),
        )
        project_toml(tmp_project, SERVICE + "host_port = 56379\n")

        payload = run_preflight_steps(
            tmp_project,
            [VerifyStep("check", "true", sandbox=sandbox)],
            config=config,
            data_dir=tmp_path / "d",
        )

        (command,) = payload["commands"]
        assert command["sandbox"] == (sandbox or "srt")
        assert command["hints"] == [loopback_hint("127.0.0.1:56380", sandboxed=sandbox != "host")]
        assert fake_docker.containers() == {}
        assert_cleaned_up(tmp_project, tmp_path / "d", payload)

    def test_failed_setup_stops_before_the_commands(
        self, tmp_project: Path, tmp_path: Path, config: dict, srt_log: Path
    ):
        project_toml(tmp_project, '[defaults]\nsetup = "echo no registry; exit 3"\n')

        payload = run_preflight(tmp_project, ["true"], config=config, data_dir=tmp_path / "d")

        assert payload["ok"] is False
        assert payload["error"] == "setup: exit 3"
        assert payload["setup"]["exit_code"] == 3 and "no registry" in payload["setup"]["tail"]
        assert payload["commands"] == []
        settings = Path(srt_calls(srt_log)[0]["argv"][1])
        assert settings.name == "srt-settings-setup.json"
        assert not settings.parent.exists()
        assert_cleaned_up(tmp_project, tmp_path / "d", payload)

    def test_host_setup_is_marked_and_verify_stays_in_srt(
        self, tmp_project: Path, tmp_path: Path, config: dict, srt_log: Path
    ):
        project_toml(
            tmp_project,
            '[defaults]\nsetup = "echo host > setup.txt"\nrequire_approval = true\n'
            '[setup]\nsandbox = "host"\n',
        )

        payload = run_preflight(
            tmp_project, ["test -f setup.txt"], config=config, data_dir=tmp_path / "d"
        )

        assert payload["ok"] is True and payload["setup"]["sandbox"] == "host"
        calls = srt_calls(srt_log)
        assert len(calls) == 1
        assert Path(calls[0]["argv"][1]).name == "srt-settings-verify.json"

    def test_a_service_that_fails_to_start_is_removed(
        self,
        tmp_project: Path,
        tmp_path: Path,
        config: dict,
        srt_log: Path,
        fake_docker: FakeDocker,
    ):
        project_toml(tmp_project, SERVICE)
        fake_docker.write_script({"run_fail": {"redis": "pull access denied"}})

        payload = run_preflight(tmp_project, ["true"], config=config, data_dir=tmp_path / "d")

        assert payload["ok"] is False
        assert payload["error"] == "services: redis: docker run failed: pull access denied"
        assert payload["commands"] == []
        assert fake_docker.containers() == {}
        assert_cleaned_up(tmp_project, tmp_path / "d", payload)

    def test_an_interrupt_still_cleans_up(
        self,
        tmp_project: Path,
        tmp_path: Path,
        config: dict,
        srt_log: Path,
        fake_docker: FakeDocker,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setattr(services, "port_ready", lambda port: True)
        project_toml(tmp_project, SERVICE)
        seen: list[Path] = []

        def interrupted(step, cwd, *args, **kwargs):
            seen.append(cwd)
            assert len(fake_docker.containers()) == 1
            run_path = Path(args[2]["HELMRAISER_EVIDENCE_DIR"]).parent
            seen.append(run_path)
            assert run_path.exists()
            raise KeyboardInterrupt

        monkeypatch.setattr(preflight, "run_step", interrupted)

        with pytest.raises(KeyboardInterrupt):
            run_preflight(tmp_project, ["true"], config=config, data_dir=tmp_path / "d")

        assert fake_docker.containers() == {}
        assert_cleaned_up(tmp_project, tmp_path / "d", seen[0])
        assert not seen[1].exists()
        assert not list((tmp_path / "d").glob("preflight.active*.json"))
        assert not list((tmp_path / "d").glob(".preflight.active*.tmp"))

    def test_preflight_cap_one_waits_for_other_repo(
        self, tmp_project, tmp_path, config, srt_log, monkeypatch, git_init
    ):
        config["max_preflight_checks"] = 1
        monkeypatch.setattr(preflight_slot, "CHECK_POLL_SECONDS", 0.01)
        whole_second = int(time.time())
        monkeypatch.setattr(
            preflight_slot,
            "time",
            SimpleNamespace(time=lambda: whole_second, monotonic=time.monotonic, sleep=time.sleep),
        )
        other_repo = tmp_path / "other-project"
        other_repo.mkdir()
        git_init(other_repo)
        data_dir = tmp_path / "data"
        first_entered = Event()
        release_first = Event()
        second_waiting = Event()
        second_entered = Event()
        first_worktree: list[Path] = []
        notices: list[dict] = []

        def run_shell(command, worktree, *args):
            if command == "first":
                first_worktree.append(worktree)
                first_entered.set()
                assert release_first.wait(15), "first check was not released"
            else:
                second_entered.set()
                assert not first_worktree[0].exists()
            return ShellResult(0, 0, "")

        def on_wait(notice):
            notices.append(notice)
            second_waiting.set()

        monkeypatch.setattr(verify, "run_shell", run_shell)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(
                run_preflight, tmp_project, ["first"], config=config, data_dir=data_dir, task="one"
            )
            try:
                assert first_entered.wait(5)
                (record,) = active_checks(data_dir)
                second = pool.submit(
                    run_preflight,
                    other_repo,
                    ["second"],
                    config=config,
                    data_dir=data_dir,
                    on_wait=on_wait,
                )
                assert second_waiting.wait(5)
                iso = (
                    datetime.fromtimestamp(record["started_at"], UTC)
                    .isoformat()
                    .replace("+00:00", "Z")
                )
                holder = {
                    "pid": os.getpid(),
                    "project": str(tmp_project),
                    "task": "one",
                    "started_at": iso,
                }
                expected = [
                    {
                        "reason": "machine",
                        "holder": holder,
                        "message": (
                            f"waiting for another preflight check: project {tmp_project}, task one, "
                            f"started {iso} (0m ago); 1 running, cap 1"
                        ),
                    }
                ]
                assert notices == expected
                assert not second_entered.is_set()
            finally:
                release_first.set()
            first_payload = first.result(timeout=5)
            second_payload = second.result(timeout=5)
            assert first_payload["ok"] and first_payload["wait"] is None
            assert second_payload["ok"]
            assert second_payload["wait"] == {
                "seconds": second_payload["wait"]["seconds"],
                "reason": "machine",
                "holder": holder,
            }
            assert second_payload["wait"]["seconds"] > 0
            assert notices == expected

    @pytest.mark.parametrize("lower_cap", [False, True], ids=["default", "lowered"])
    def test_preflight_cap_counts_parallel_projects(
        self, tmp_project, tmp_path, config, srt_log, monkeypatch, git_init, lower_cap
    ):
        config.pop("max_preflight_checks")  # Older/hand-built config dicts still default to two.
        next_config = dict(config, max_preflight_checks=1) if lower_cap else config
        monkeypatch.setattr(preflight_slot, "CHECK_POLL_SECONDS", 0.01)
        repos = [tmp_project, tmp_path / "second", tmp_path / "third"]
        for repo in repos[1:]:
            repo.mkdir()
            git_init(repo)
        data_dir = tmp_path / "data"
        entered = [Event() for _ in repos]
        releases = [Event() for _ in repos]
        waiting = Event()
        notices = []

        def run_shell(command, worktree, *args):
            i = int(command)
            entered[i].set()
            assert releases[i].wait(15), f"check {i} was not released"
            return ShellResult(0, 0, "")

        def on_wait(notice):
            notices.append(notice)
            waiting.set()

        monkeypatch.setattr(verify, "run_shell", run_shell)
        with ThreadPoolExecutor(max_workers=3) as pool:
            try:
                first = pool.submit(
                    run_preflight, repos[0], ["0"], config=config, data_dir=data_dir
                )
                assert entered[0].wait(5)
                second = pool.submit(
                    run_preflight, repos[1], ["1"], config=config, data_dir=data_dir
                )
                assert entered[1].wait(5)
                checks = active_checks(data_dir)
                assert [check["repo"] for check in checks] == [str(repo) for repo in repos[:2]]
                assert {check["pid"] for check in checks} == {os.getpid()}
                assert len(list(data_dir.glob("preflight.active.*.json"))) == 2
                third = pool.submit(
                    run_preflight,
                    repos[2],
                    ["2"],
                    config=next_config,
                    data_dir=data_dir,
                    on_wait=on_wait,
                )
                assert waiting.wait(5)
                assert not entered[2].is_set()
                releases[0].set()
                assert first.result(timeout=5)["ok"]
                if lower_cap:
                    with pytest.raises(PreflightBusy) as caught:
                        with preflight_slot._check_slot(
                            data_dir, repos[0], max_checks=1, wait=False
                        ):
                            pytest.fail("the remaining check still fills the lowered cap")
                    assert caught.value.notice["reason"] == "machine"
                    assert "1 running, cap 1" in str(caught.value)
                    assert not entered[2].is_set()
                    releases[1].set()
                    assert second.result(timeout=5)["ok"]
                assert entered[2].wait(5)
                assert second.done() is lower_cap
            finally:
                for release in releases:
                    release.set()
            assert second.result(timeout=5)["ok"]
            result = third.result(timeout=5)
        assert result["ok"] and result["wait"]["reason"] == "machine"
        assert len(notices) == 1
        assert not list(data_dir.glob("preflight.active*.json"))

    def test_preflight_cap_one_at_a_time_per_project(
        self, tmp_project, tmp_path, config, srt_log, monkeypatch
    ):
        config["max_preflight_checks"] = 4
        data_dir = tmp_path / "data"
        waiting = Event()
        notices = []
        shell = Mock(return_value=ShellResult(0, 0, ""))
        monkeypatch.setattr(verify, "run_shell", shell)
        monkeypatch.setattr(preflight_slot, "CHECK_POLL_SECONDS", 0.01)

        def on_wait(notice):
            notices.append(notice)
            waiting.set()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with preflight_slot._check_slot(data_dir, tmp_project, max_checks=4, task="holder"):
                (record,) = active_checks(data_dir)
                future = pool.submit(
                    run_preflight,
                    tmp_project,
                    ["waiter"],
                    config=config,
                    data_dir=data_dir,
                    on_wait=on_wait,
                )
                assert waiting.wait(5)
                assert not future.done()
                shell.assert_not_called()
                iso = (
                    datetime.fromtimestamp(record["started_at"], UTC)
                    .isoformat()
                    .replace("+00:00", "Z")
                )
                expected = {
                    "reason": "project",
                    "holder": {
                        "pid": os.getpid(),
                        "project": str(tmp_project),
                        "task": "holder",
                        "started_at": iso,
                    },
                    "message": (
                        f"waiting for another preflight check: project {tmp_project}, task holder, "
                        f"started {iso} (0m ago); another check is running for this project"
                    ),
                }
                assert notices == [expected]
                no_wait_callback = Mock()
                with pytest.raises(PreflightBusy) as busy:
                    run_preflight(
                        tmp_project,
                        ["must not run"],
                        config=config,
                        data_dir=data_dir,
                        wait=False,
                        on_wait=no_wait_callback,
                    )
                assert busy.value.notice == expected and str(busy.value) == expected["message"]
                no_wait_callback.assert_not_called()
                shell.assert_not_called()
                assert active_checks(data_dir) == [record]
            result = future.result(timeout=5)
        shell.assert_called_once()
        assert notices == [expected]
        assert result["ok"] and result["wait"]["reason"] == "project"
        assert result["wait"]["holder"] == expected["holder"]
        assert result["wait"]["seconds"] > 0

    def test_preflight_cap_busy_and_interrupted_admission(
        self, tmp_project, tmp_path, config, srt_log, monkeypatch
    ):
        config["max_preflight_checks"] = 1
        data_dir = tmp_path / "data"
        other = tmp_path / "holder"
        rejected = tmp_path / "rejected"
        waiting = Event()
        interrupt_wait = Event()
        notices = []
        shell = Mock(return_value=ShellResult(0, 0, ""))
        monkeypatch.setattr(verify, "run_shell", shell)
        monkeypatch.setattr(preflight_slot, "CHECK_POLL_SECONDS", 0.01)

        def on_wait(notice):
            notices.append(notice)
            waiting.set()
            assert interrupt_wait.wait(10)
            raise KeyboardInterrupt

        def assert_project_lock_free(repo):
            with (data_dir / f"preflight-{remote_steps.project_key(repo)}.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with preflight_slot._check_slot(data_dir, other, max_checks=1, task="blocker"):
                (record_path,) = data_dir.glob("preflight.active*.json")
                future = pool.submit(
                    run_preflight,
                    tmp_project,
                    ["must not run"],
                    config=config,
                    data_dir=data_dir,
                    on_wait=on_wait,
                )
                try:
                    assert waiting.wait(5)
                    with pytest.raises(PreflightBusy) as sibling:
                        run_preflight(
                            tmp_project,
                            ["must not run"],
                            config=config,
                            data_dir=data_dir,
                            wait=False,
                        )
                    assert sibling.value.notice == {
                        "reason": "project",
                        "holder": None,
                        "message": (
                            "waiting for another preflight check: "
                            "the other check for this project is still waiting for a slot"
                        ),
                    }
                    no_wait_callback = Mock()
                    with pytest.raises(PreflightBusy) as busy:
                        with preflight_slot._check_slot(
                            data_dir, rejected, max_checks=1, wait=False, on_wait=no_wait_callback
                        ):
                            pytest.fail("an extra check was admitted")
                    assert busy.value.notice == notices[0]
                    assert busy.value.notice["reason"] == "machine"
                    no_wait_callback.assert_not_called()
                    assert_project_lock_free(rejected)
                finally:
                    interrupt_wait.set()
                with pytest.raises(KeyboardInterrupt):
                    future.result(timeout=5)
                shell.assert_not_called()
                assert_project_lock_free(tmp_project)
                assert list(data_dir.glob("preflight.active*.json")) == [record_path]
                assert not list(data_dir.glob(".preflight.active*.tmp"))
            assert run_preflight(
                tmp_project, ["retry"], config=config, data_dir=data_dir, wait=False
            )["ok"]
        shell.assert_called_once()

    def test_preflight_cap_reports_older_check_holding_admission_lock(
        self, tmp_project, tmp_path, config, srt_log, monkeypatch
    ):
        waiting = Event()
        notices = []
        legacy = tmp_path / "preflight.active.json"
        record = {
            "pid": os.getpid(),
            "process_start_token": process_start_token(os.getpid()),
            "repo": str(tmp_path / "legacy"),
            "started_at": time.time(),
        }
        monkeypatch.setattr(preflight_slot, "CHECK_POLL_SECONDS", 0.01)

        def on_wait(notice):
            notices.append(notice)
            waiting.set()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with (tmp_path / "preflight.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                legacy.write_text(json.dumps(record))
                future = pool.submit(
                    run_preflight,
                    tmp_project,
                    ["true"],
                    config=config,
                    data_dir=tmp_path,
                    on_wait=on_wait,
                )
                try:
                    assert waiting.wait(5), "legacy holder must not cause a silent, blocking flock"
                    assert not future.done()
                    (notice,) = notices
                    assert notice["reason"] == "machine"
                    iso = (
                        datetime.fromtimestamp(record["started_at"], UTC)
                        .isoformat()
                        .replace("+00:00", "Z")
                    )
                    assert notice["holder"] == {
                        "pid": record["pid"],
                        "project": record["repo"],
                        "task": None,
                        "started_at": iso,
                    }
                    assert "machine admission lock is held (1 running, cap 2)" in notice["message"]
                finally:
                    legacy.unlink()
            assert future.result(timeout=5)["ok"]
        assert notices == [notice]
        assert not list(tmp_path.glob("preflight.active*.json"))

    @pytest.mark.parametrize(
        "raises, exit_code", [(False, 0), (False, 1), (True, 0)], ids=["pass", "fail", "raise"]
    )
    def test_check_slot_active_record_is_cleaned_up(
        self, tmp_project, tmp_path, config, srt_log, monkeypatch, raises, exit_code
    ):
        data_dir = tmp_path / "data"
        started = time.time()
        seen: list[Path] = []
        records: list[Path] = []
        error = RuntimeError("step raised")

        def run_shell(command, worktree, *args):
            seen.append(worktree)
            (record_path,) = data_dir.glob(f"preflight.active.{os.getpid()}-*.json")
            records.append(record_path)
            record = json.loads(record_path.read_text())
            assert record == {
                "pid": os.getpid(),
                "process_start_token": process_start_token(os.getpid()),
                "repo": str(tmp_project),
                "started_at": record["started_at"],
                "task": None,
            }
            assert started <= record["started_at"] <= time.time()
            assert active_check(data_dir) == record
            if raises:
                raise error
            return ShellResult(exit_code, 0, "")

        monkeypatch.setattr(verify, "run_shell", run_shell)
        if raises:
            with pytest.raises(RuntimeError) as caught:
                run_preflight(tmp_project, ["mocked"], config=config, data_dir=data_dir)
            assert caught.value is error
        else:
            payload = run_preflight(tmp_project, ["mocked"], config=config, data_dir=data_dir)
            assert payload["ok"] is (exit_code == 0)
            assert payload["commands"][0]["exit_code"] == exit_code
            assert payload["wait"] is None
        assert not records[0].exists()
        assert active_check(data_dir) is None
        assert not list(data_dir.glob(".preflight.active*.tmp"))
        assert_cleaned_up(tmp_project, data_dir, seen[0])

    def test_check_slot_cleans_up_if_interrupted_during_publication(
        self, tmp_project, tmp_path, config, srt_log, monkeypatch
    ):
        data_dir = tmp_path / "data"
        replaced = []
        replace_path = Path.replace

        def interrupt_after_replace(path, target):
            result = replace_path(path, target)
            if target.parent == data_dir and target.name.startswith("preflight.active."):
                replaced.append(target)
                assert active_check(data_dir) is not None
                raise KeyboardInterrupt
            return result

        run_shell = Mock()
        monkeypatch.setattr(verify, "run_shell", run_shell)
        monkeypatch.setattr(Path, "replace", interrupt_after_replace)

        with pytest.raises(KeyboardInterrupt):
            run_preflight(tmp_project, ["mocked"], config=config, data_dir=data_dir)

        run_shell.assert_not_called()
        assert len(replaced) == 1 and not replaced[0].exists()
        assert active_check(data_dir) is None
        assert not list(data_dir.glob(".preflight.active*.tmp"))

    def test_check_slot_publication_error_is_not_masked(
        self, tmp_project, tmp_path, config, srt_log, monkeypatch
    ):
        data_dir = tmp_path / "data"
        replace_path = Path.replace
        targets = []

        def replace_onto_directory(path, target):
            if target.parent == data_dir and target.name.startswith("preflight.active."):
                targets.append(target)
                target.mkdir()
            return replace_path(path, target)

        monkeypatch.setattr(Path, "replace", replace_onto_directory)
        with pytest.raises(PreflightError, match="cannot publish preflight check"):
            run_preflight(tmp_project, ["mocked"], config=config, data_dir=data_dir)

        assert len(targets) == 1 and targets[0].is_dir()
        assert not list(data_dir.glob(".preflight.active*.tmp"))

    @pytest.mark.parametrize("publish", [False, True], ids=["read", "publish"])
    def test_check_slot_handles_non_utf8_process_name(
        self, tmp_project, tmp_path, config, srt_log, monkeypatch, publish
    ):
        pid = os.getpid()
        proc_stat = Path("/proc") / str(pid) / "stat"
        read_text = Path.read_text

        def read_non_utf8_stat(path, *args, **kwargs):
            if path == proc_stat:
                return b"123 (non-UTF-8\xff) R".decode("utf-8")
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_non_utf8_stat)
        active = tmp_path / "preflight.active.json"
        if publish:
            run_shell = Mock()
            monkeypatch.setattr(verify, "run_shell", run_shell)
            with pytest.raises(PreflightError, match="cannot publish preflight check") as caught:
                run_preflight(tmp_project, ["mocked"], config=config, data_dir=tmp_path)
            assert isinstance(caught.value.__cause__, UnicodeDecodeError)
            run_shell.assert_not_called()
            assert not list(tmp_path.glob("preflight.active*.json"))
            assert not list(tmp_path.glob(".preflight.active*.tmp"))
        else:
            record = json.dumps(
                {
                    "pid": pid,
                    "process_start_token": "stale-token",
                    "repo": str(tmp_project),
                    "started_at": time.time(),
                }
            )
            active.write_text(record)
            assert active_check(tmp_path) is None
            assert active.read_text() == record

    def test_preflight_cap_active_checks(self, tmp_project, tmp_path):
        older = {
            "pid": os.getpid(),
            "process_start_token": process_start_token(os.getpid()),
            "repo": str(tmp_project),
            "started_at": 100,
        }
        newer = dict(older, repo=str(tmp_path / "other"), started_at=200, task="another")
        files = {
            "preflight.active.1.json": json.dumps(newer),
            "preflight.active.json": json.dumps(older),
            "preflight.active.2.json": json.dumps(dict(older, process_start_token="stale")),
            "preflight.active.3.json": "{",
        }
        for name, content in files.items():
            (tmp_path / name).write_text(content)

        assert active_checks(tmp_path) == [older, newer]
        assert active_check(tmp_path) == older
        assert {p.name: p.read_text() for p in tmp_path.glob("preflight*")} == files

    def test_check_slot_rejects_stale_record(self, tmp_project, tmp_path):
        # Reap a real, short-lived process; never signal it.
        with subprocess.Popen(["true"]) as child:
            pid = child.pid
            token = process_start_token(pid)
            assert child.wait(timeout=5) == 0
        record_path = tmp_path / "preflight.active.json"
        for stale_pid, stale_token in [(pid, token), (os.getpid(), "not-the-current-token")]:
            record = json.dumps(
                {
                    "pid": stale_pid,
                    "process_start_token": stale_token,
                    "repo": str(tmp_project),
                    "started_at": time.time(),
                }
            )
            record_path.write_text(record)
            assert active_check(tmp_path) is None
            assert record_path.read_text() == record

    def test_check_slot_rejects_zombie_record(self, tmp_project, tmp_path):
        active = tmp_path / "preflight.active.json"
        with subprocess.Popen(["true"]) as child:
            # Wait for the exit without reaping the process, so its PID and token still exist.
            exited = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
            assert exited is not None and exited.si_status == 0
            record = json.dumps(
                {
                    "pid": child.pid,
                    "process_start_token": process_start_token(child.pid),
                    "repo": str(tmp_project),
                    "started_at": time.time(),
                }
            )
            active.write_text(record)
            assert active_check(tmp_path) is None
            assert active_checks(tmp_path) == []
            assert active.read_text() == record

    def test_unavailable_sandbox_is_refused_before_a_worktree_exists(
        self, tmp_project: Path, tmp_path: Path, config: dict, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(ProcessIsolation, "check_available", lambda self: "srt not found")

        with pytest.raises(PreflightError, match="process isolation is unavailable: srt not"):
            run_preflight(tmp_project, ["true"], config=config, data_dir=tmp_path / "d")

        assert not (tmp_project / ".helmraiser" / "worktrees").exists()

    def test_not_a_git_repository(self, tmp_path: Path, config: dict, srt_log: Path):
        with pytest.raises(PreflightError, match="not a git repository"):
            run_preflight(tmp_path, ["true"], config=config, data_dir=tmp_path / "d")


@needs_real_srt
def test_real_srt_runs_the_commands_and_flags_a_blocked_socket(
    tmp_project: Path, tmp_path: Path, config: dict, monkeypatch: pytest.MonkeyPatch
):
    """The real srt: a command sees the sandbox, a Unix socket is refused with a hint,
    and the worktree is gone afterwards. ``~`` is a temp dir."""
    assert REAL_SRT is not None
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", f"{Path(REAL_SRT).parent}{os.pathsep}{os.environ['PATH']}")
    python = shlex.quote(sys.executable)
    socket_step = (
        f"{python} -c 'import socket; socket.socket(socket.AF_UNIX).bind(\"/tmp/sq.sock\")'"
    )

    payload = run_preflight(
        tmp_project,
        ['test "$SANDBOX_RUNTIME" = 1 && echo inside', socket_step],
        config=config,
        data_dir=tmp_path / "data",
    )

    inside, socket_result = payload["commands"]
    assert inside["exit_code"] == 0 and inside["tail"] == "inside", inside
    assert socket_result["exit_code"] != 0
    assert "Operation not permitted" in socket_result["tail"]
    assert socket_result["hints"] == [NOT_PERMITTED_HINT]
    assert_cleaned_up(tmp_project, tmp_path / "data", payload)


@pytest.mark.parametrize("configured,host", [(False, False), (True, False), (False, True)])
def test_preflight_persistent_setup_cache(
    tmp_project, config, tmp_path, srt_log, monkeypatch, configured, host
):
    monkeypatch.delenv("npm_config_cache", raising=False)
    monkeypatch.delenv("PIP_CACHE_DIR", raising=False)
    data = tmp_path / "real-data"
    data.mkdir()
    (data / "ledger.db").touch()
    project_toml(
        tmp_project,
        "[defaults]\nsetup = 'echo kept > \"$npm_config_cache/kept\"'\nrequire_approval = true\n"
        '[defaults.env]\nPIP_CACHE_DIR = "/project/pip"\n[setup]\nwrite = ["$PIP_CACHE_DIR"]\nallowed_domains = []\n'
        + ('sandbox = "host"\n' if host else ""),
    )
    if host:
        project_toml(
            tmp_project,
            '[defaults]\nsetup = "true"\nrequire_approval = true\n[setup]\nsandbox = "host"\n',
        )
    if configured:
        config.setdefault("isolation", {})["tmpdir"] = str(tmp_path / "temporary")
    payload = run_preflight_steps(
        tmp_project, [VerifyStep("ok", "true")], config=config, data_dir=data
    )
    assert payload["ok"]
    cache = data / "setup-cache" / project_slug(tmp_project)
    assert cache.exists() == (not host)
    calls = srt_calls(srt_log)
    if not host:
        setup, verify = calls
        assert setup["npm_config_cache"] == str(cache / "npm")
        assert setup["PIP_CACHE_DIR"] == "/project/pip"
        assert setup["settings"]["filesystem"]["allowWrite"] == [
            payload["worktree"],
            "/tmp",
            "/project/pip",
            str(cache),
            *([str(tmp_path / "temporary")] if configured else []),
        ]
        denied = setup["settings"]["filesystem"]["denyRead"]
        assert not any(cache.is_relative_to(Path(p)) for p in denied)
        assert any((data / "ledger.db").is_relative_to(Path(p)) for p in denied)
        assert setup["settings"]["network"]["allowedDomains"] == []
        assert (cache / "npm" / "kept").read_text() == "kept\n"
        assert verify["npm_config_cache"] is None
        assert verify["PIP_CACHE_DIR"] == "/project/pip"
        for denied in (cache, data / "ledger.db"):
            assert any(
                denied.is_relative_to(Path(p)) for p in verify["settings"]["filesystem"]["denyRead"]
            )
    assert not (data / "helmraiser.db").exists()
    assert not Path(payload["worktree"]).exists()
