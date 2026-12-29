"""Probe uses real detached Git worktrees and the preflight execution path."""

from pathlib import Path

import pytest

from helmraiser.isolation.process import ProcessIsolation
from helmraiser.loop import preflight, probe
from helmraiser.loop.verify import VerifyResult
from tests.loop.test_preflight import config as config
from tests.loop.test_preflight import git, project_toml


def commit(repo, **files):
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(repo, "add", ".")
    git(repo, "commit", "-m", "test revision")
    return git(repo, "rev-parse", "HEAD")


def run_row(repo, base, head):
    return {
        "project": str(repo),
        "run_id": "recorded-run",
        "task_id": "recorded-task",
        "base_commit": base,
        "head_commit": head,
    }


@pytest.fixture
def revisions(tmp_project, monkeypatch):
    base = commit(tmp_project, marker="base")
    head = commit(tmp_project, marker="head")
    commit(tmp_project, marker="newer")
    monkeypatch.setattr(ProcessIsolation, "check_available", lambda self: None)
    return run_row(tmp_project, base, head)


def test_compares_numbered_commands(tmp_project, tmp_path, revisions, config, monkeypatch):
    commands = ["check", "regressed", "repaired", "broken", "slow", "launch", "lost", "check"]
    base_codes = [0, 0, 3, 5, 0, 0, None, 2]
    head_codes = [0, 1, 0, 6, None, -1, 0, 0]
    seen = []

    def run_step(step, cwd, run_id, tail, env, wrap):
        side = (cwd / "marker").read_text()
        index = int(step.name.removeprefix("command-")) - 1
        code = (base_codes if side == "base" else head_codes)[index]
        seen.append((side, git(cwd, "rev-parse", "HEAD"), step.name))
        assert step.run == commands[index]
        assert step.timeout == 17
        return VerifyResult(
            step.name,
            code == 0,
            code,
            0.25,
            f"hidden line\n{side} last line",
            timed_out=side == "head" and index == 4,
            error="could not start" if code == -1 else None,
        )

    monkeypatch.setattr(preflight, "run_step", run_step)
    payload = probe.run_probe(
        tmp_project, revisions, commands, config=config, data_dir=tmp_path, timeout=17, tail=1
    )

    assert seen == [
        (side, revisions[f"{side}_commit"], f"command-{n}")
        for side in ("base", "head")
        for n in range(1, len(commands) + 1)
    ]
    assert payload["ok"] is False
    assert [row["command"] for row in payload["commands"]] == commands
    assert [row["result"] for row in payload["commands"]] == [
        "passes",
        "regression",
        "fixed",
        "fails_on_both",
        "unknown",
        "unknown",
        "unknown",
        "fixed",
    ]
    assert payload["commands"][0]["base"] == {
        "command": "check",
        "exit_code": 0,
        "passed": True,
        "timed_out": False,
        "error": None,
        "seconds": 0.25,
        "sandbox": "none",
        "tail": "base last line",
        "hints": [],
    }
    assert payload["commands"][4]["head"]["timed_out"] is True
    assert payload["commands"][5]["head"]["error"] == "could not start"


@pytest.mark.parametrize("raised", [False, True])
def test_head_runs_after_base_setup_error(
    tmp_project, tmp_path, revisions, config, monkeypatch, raised
):
    if raised:
        run_preflight_steps = probe.run_preflight_steps

        def fail_base(repo, steps, *, ref, **kwargs):
            if ref == revisions["base_commit"]:
                raise preflight.PreflightError("isolation unavailable on base")
            return run_preflight_steps(repo, steps, ref=ref, **kwargs)

        monkeypatch.setattr(probe, "run_preflight_steps", fail_base)
    else:
        project_toml(
            tmp_project,
            "[defaults]\nrequire_approval = true\n"
            "setup = 'cat marker; test \"$(cat marker)\" = head'\n"
            "[setup]\nsandbox = 'host'\n",
        )

    def run_step(step, cwd: Path, *args):
        assert (cwd / "marker").read_text() == "head"
        return VerifyResult(step.name, True, 0, 1.0, "head passed")

    monkeypatch.setattr(preflight, "run_step", run_step)
    payload = probe.run_probe(tmp_project, revisions, ["check"], config=config, data_dir=tmp_path)

    assert payload["ok"] is False
    assert payload["base"]["error"] == (
        "isolation unavailable on base" if raised else "setup: exit 1"
    )
    if raised:
        assert payload["base"]["setup"] is None
    else:
        assert payload["base"]["setup"]["ok"] is False
        assert payload["base"]["setup"]["tail"] == "base"
        assert payload["head"]["setup"]["ok"] is True
    assert payload["head"]["error"] is None
    assert payload["commands"][0]["result"] == "unknown"
    assert payload["commands"][0]["base"] is None
    assert payload["commands"][0]["head"]["tail"] == "head passed"
