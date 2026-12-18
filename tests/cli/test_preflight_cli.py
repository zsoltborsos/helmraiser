"""``helmraiser preflight`` from the CLI, with the fake srt (tests/loop/test_preflight.py)."""

from __future__ import annotations

import copy
import json
import subprocess
from contextlib import ExitStack
from pathlib import Path

import pytest
from typer.testing import CliRunner

from helmraiser.cli import app, preflight_commands
from helmraiser.config import DEFAULT_CONFIG
from helmraiser.loop import preflight_slot
from helmraiser.loop.hints import SETUP_READONLY_HINT, SOCKET_HINT
from tests.loop.test_preflight import project_toml, srt_calls
from tests.loop.test_preflight import srt_log as srt_log

runner = CliRunner()
pytestmark = pytest.mark.usefixtures("srt_log")


@pytest.fixture(autouse=True)
def cli_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(preflight_commands, "load_config", lambda: copy.deepcopy(DEFAULT_CONFIG))


def preflight(*args: str, data_dir: Path):
    return runner.invoke(app, ["preflight", "--data-dir", str(data_dir), *args])


def test_preflight_cap_json_reports_each_command_and_touches_no_ledger(
    tmp_project: Path, tmp_path: Path
):
    data_dir = tmp_path / "data"

    result = preflight(
        str(tmp_project),
        "--json",
        "--run",
        "echo first",
        "--",
        "sh",
        "-c",
        "echo 'listen EPERM: operation not permitted /tmp/tsx/1.pipe'; exit 4",
        data_dir=data_dir,
    )

    assert result.exit_code == 1, result.output
    payload = json.loads(result.output)
    assert payload["wait"] is None
    assert [c["command"] for c in payload["commands"]] == [
        "echo first",
        "sh -c 'echo '\"'\"'listen EPERM: operation not permitted /tmp/tsx/1.pipe'\"'\"'; exit 4'",
    ]
    first, second = payload["commands"]
    assert first["exit_code"] == 0 and first["tail"] == "first"
    assert second["exit_code"] == 4 and second["hints"] == [SOCKET_HINT]
    assert not Path(payload["worktree"]).exists()
    assert not (data_dir / "helmraiser.db").exists()


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
def test_preflight_cap_wait_goes_to_stderr(tmp_project, tmp_path, monkeypatch, machine):
    data_dir = tmp_path / "data"
    monkeypatch.setattr(preflight_slot, "CHECK_POLL_SECONDS", 0.01)
    run = preflight_commands.run_preflight
    notices = []

    with ExitStack() as holder:
        holder.enter_context(
            preflight_slot._check_slot(data_dir, tmp_project, max_checks=2, task="holding")
        )

        def run_and_release(*args, on_wait, **kwargs):
            def report(notice):
                notices.append(notice)
                on_wait(notice)
                holder.close()

            return run(*args, on_wait=report, **kwargs)

        monkeypatch.setattr(preflight_commands, "run_preflight", run_and_release)
        result = preflight(
            str(tmp_project), *(["--json"] if machine else []), "--run", "true", data_dir=data_dir
        )

    assert result.exit_code == 0, result.output
    (notice,) = notices
    assert result.stderr == notice["message"] + "\n"
    assert notice["reason"] == "project"
    assert f"project {tmp_project}, task holding, started " in result.stderr
    if machine:
        payload = json.loads(result.stdout)
        waited = payload["wait"]
        assert waited["reason"] == "project" and waited["holder"] == notice["holder"]
        assert waited["seconds"] > 0
    else:
        assert "1 of 1 commands passed; worktree removed" in result.stdout


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
def test_preflight_cap_no_wait_exits_busy(tmp_project, tmp_path, srt_log, machine):  # noqa: F811
    data_dir = tmp_path / "data"
    with preflight_slot._check_slot(data_dir, tmp_project, max_checks=2, task="holding"):
        (active,) = preflight_slot.active_checks(data_dir)
        result = preflight(
            str(tmp_project),
            *(["--json"] if machine else []),
            "--no-wait",
            "--run",
            "true",
            data_dir=data_dir,
        )
        assert preflight_slot.active_checks(data_dir) == [active]
        assert len(list(data_dir.glob("preflight.active*.json"))) == 1
        assert not list(data_dir.glob(".preflight.active*.tmp"))

    assert result.exit_code == 4, result.output
    (message,) = result.stderr.splitlines()
    assert message.startswith(f"waiting for another preflight check: project {tmp_project}")
    if machine:
        payload = json.loads(result.stdout)
        notice = payload["busy"]
        assert payload == {"error": message, "busy": notice}
        assert notice == {"reason": "project", "message": message, "holder": notice["holder"]}
        assert notice["holder"]["pid"] == active["pid"]
        assert notice["holder"]["project"] == str(tmp_project)
        assert notice["holder"]["task"] == "holding"
        assert notice["holder"]["started_at"].endswith("Z")
    else:
        assert result.stdout == f"Error: {message}\n"
    assert srt_calls(srt_log) == []
    assert not (tmp_project / ".helmraiser" / "worktrees").exists()


def test_a_single_trailing_argument_is_a_shell_command(tmp_project: Path, tmp_path: Path):
    result = preflight(
        str(tmp_project), "--json", "--", "echo a && echo b", data_dir=tmp_path / "d"
    )

    assert result.exit_code == 0, result.output
    (command,) = json.loads(result.output)["commands"]
    assert command["command"] == "echo a && echo b" and command["tail"] == "a\nb"


def test_human_output(tmp_project: Path, tmp_path: Path):
    result = preflight(
        str(tmp_project),
        "--",
        "echo 'listen EPERM /tmp/x.pipe'; exit 1",
        data_dir=tmp_path / "d",
    )

    assert result.exit_code == 1, result.output
    lines = result.output.splitlines()
    assert lines[0].startswith(f"preflight {tmp_project} at ")
    assert "$ echo 'listen EPERM /tmp/x.pipe'; exit 1" in lines
    assert any(line.startswith("  exit 1 in ") and line.endswith("s (srt)") for line in lines)
    assert "  | listen EPERM /tmp/x.pipe" in lines
    assert f"  hint: {SOCKET_HINT}" in lines
    assert lines[-1] == "1 of 1 commands failed; worktree removed"


@pytest.mark.parametrize(
    ("host", "line", "summary"),
    [
        (
            {
                "name": "lab",
                "seconds": 2.5,
                "timings": {"steps": 1.2, "sync": 0.3, "setup": 0.4, "services": 0.5},
            },
            "ran on lab in 2.5s (sync 0.3s, setup 0.4s, services 0.5s, steps 1.2s)",
            "1 of 1 commands passed",
        ),
        (
            {"name": None, "fallback": "no free slot"},
            "ran locally: no free slot",
            "1 of 1 commands passed; worktree removed",
        ),
        (None, None, "1 of 1 commands passed; worktree removed"),
    ],
    ids=["remote", "fallback", "local"],
)
def test_remote_checks_reports_placement(tmp_project, tmp_path, monkeypatch, host, line, summary):
    run_preflight = preflight_commands.run_preflight

    def with_placement(*args, **kwargs):
        payload = run_preflight(*args, **kwargs)
        if host and host["name"]:
            payload["warnings"].append("lab: preflight cleanup failed (drop refused)")
        return {**payload, "host": host}

    monkeypatch.setattr(preflight_commands, "run_preflight", with_placement)
    data_dir = tmp_path / "data"
    result = preflight(str(tmp_project), "--json", "--run", "true", data_dir=data_dir)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["host"] == host

    result = preflight(str(tmp_project), "--run", "true", data_dir=data_dir)
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert [entry for entry in lines if entry.startswith(("ran on ", "ran locally:"))] == (
        [line] if line else []
    )
    if line:
        assert lines[1] == line
    if host and host["name"]:
        assert "[warn] lab: preflight cleanup failed (drop refused)" in lines
    assert lines[-1] == summary


def test_without_a_command_exits_2(tmp_project: Path, tmp_path: Path):
    result = preflight(str(tmp_project), "--json", data_dir=tmp_path / "d")

    assert result.exit_code == 2
    assert "no command" in json.loads(result.output)["error"]


def test_not_a_repository_exits_1(tmp_path: Path):
    result = preflight(str(tmp_path), "--json", "--", "true", data_dir=tmp_path / "d")

    assert result.exit_code == 1
    assert "not a git repository" in json.loads(result.output)["error"]


def _linked_worktree(project: Path, tmp_path: Path) -> Path:
    linked = tmp_path / "run-worktree"
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(linked), "HEAD"],
        cwd=project,
        capture_output=True,
        check=True,
    )
    return linked


def test_a_linked_worktree_is_refused_naming_the_primary_checkout(
    tmp_project: Path, tmp_path: Path
):
    linked = _linked_worktree(tmp_project, tmp_path)
    data_dir = tmp_path / "data"

    result = preflight(str(linked), "--", "true", data_dir=data_dir)

    assert result.exit_code == 1, result.output
    assert result.output.startswith("Error: ")
    message = result.output.removeprefix("Error: ")
    assert str(linked) in message and "linked worktree" in message
    assert "primary checkout's HEAD" in message
    assert f"helmraiser preflight {tmp_project.resolve()} " in message
    assert not data_dir.exists()


def test_a_linked_worktree_is_refused_in_json_and_from_a_subdirectory(
    tmp_project: Path, tmp_path: Path
):
    linked = _linked_worktree(tmp_project, tmp_path)
    (linked / "sub").mkdir()

    for target in (linked, linked / "sub"):
        result = preflight(str(target), "--json", "--", "true", data_dir=tmp_path / "data")

        assert result.exit_code == 1, result.output
        error = json.loads(result.output)["error"]
        assert "linked worktree" in error
        assert f"helmraiser preflight {tmp_project.resolve()} " in error


def test_the_main_checkout_still_runs_while_a_linked_worktree_exists(
    tmp_project: Path, tmp_path: Path
):
    _linked_worktree(tmp_project, tmp_path)

    for target in (tmp_project, tmp_project / ".git" / ".."):
        result = preflight(str(target), "--json", "--", "echo hi", data_dir=tmp_path / "data")

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["ok"] and payload["commands"][0]["tail"] == "hi"


def test_an_interrupt_exits_130_after_cleaning_up(
    tmp_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from helmraiser.loop import preflight as module

    seen: list[Path] = []

    def interrupted(step, cwd, *args, **kwargs):
        seen.append(cwd)
        raise KeyboardInterrupt

    monkeypatch.setattr(module, "run_step", interrupted)

    result = preflight(str(tmp_project), "--", "true", data_dir=tmp_path / "d")

    assert result.exit_code == 130
    assert "interrupted" in result.output
    assert seen and not seen[0].exists()


@pytest.mark.parametrize("signature", ["EROFS", "Read-only file system"])
@pytest.mark.parametrize("machine", [False, True])
def test_setup_readonly_hint_with_hidden_signature(tmp_project, tmp_path, signature, machine):
    project_toml(tmp_project, f'[defaults]\nsetup = "echo {signature}; echo final; exit 3"\n')
    result = preflight(
        str(tmp_project),
        *(["--json"] if machine else []),
        "--tail",
        "1",
        "--",
        "echo should-not-run",
        data_dir=tmp_path / "data",
    )
    assert result.exit_code == 1
    if machine:
        payload = json.loads(result.output)
        assert payload["setup"]["hints"] == [SETUP_READONLY_HINT]
        assert payload["setup"]["tail"] == "final"
        assert payload["commands"] == []
    else:
        assert f"  hint: {SETUP_READONLY_HINT}" in result.output
        assert "  | final" in result.output
        assert f"  | {signature}" not in result.output
        assert "$ echo should-not-run" not in result.output


@pytest.mark.parametrize("case", ["host", "timeout", "unrelated"])
@pytest.mark.parametrize("machine", [False, True])
def test_setup_failure_without_hint(tmp_project, tmp_path, monkeypatch, case, machine):
    from helmraiser.loop import preflight as module
    from helmraiser.loop.shell import ShellResult

    project_toml(
        tmp_project,
        '[defaults]\nsetup = "echo EROFS; exit 3"\nrequire_approval = true\n'
        + ('[setup]\nsandbox = "host"\n' if case == "host" else ""),
    )
    if case != "host":
        result = (
            ShellResult(None, 0, "EROFS", timed_out=True)
            if case == "timeout"
            else ShellResult(3, 0, "unrelated")
        )
        monkeypatch.setattr(module, "run_shell", lambda *args: result)
    result = preflight(
        str(tmp_project), *(["--json"] if machine else []), "--", "true", data_dir=tmp_path / "data"
    )
    assert result.exit_code == 1
    if machine:
        assert "hints" not in json.loads(result.output)["setup"]
    else:
        assert "hint:" not in result.output
