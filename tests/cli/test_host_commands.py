"""Remote host registry and readiness through the real CLI."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from helmraiser import config, hosts
from helmraiser.cli import app

runner = CliRunner()


@pytest.fixture
def isolated_config(tmp_path, monkeypatch):
    config_dir = tmp_path / "host-config"
    monkeypatch.setattr(config, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(config, "CONFIG_FILE", config_dir / "config.json")
    return config_dir / "config.json"


def invoke(*args, exit_code=0):
    result = runner.invoke(app, ["host", *map(str, args), "--json"])
    assert result.exit_code == exit_code, (result.output, result.exception)
    return json.loads(result.output)


def _git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


def test_host_registry_round_trip(isolated_config, tmp_project, tmp_path, git_init):
    lab = invoke("add", "lab", "--ssh", "dev@lab")["host"]
    assert lab == {
        "name": "lab",
        "ssh": "dev@lab",
        "port": 22,
        "slots": 1,
        "root": "/home/dev/helmraiser-host",
        "identity": None,
    }
    saved = json.loads(isolated_config.read_text())
    assert saved["hosts"]["lab"] == {key: value for key, value in lab.items() if key != "name"}
    assert invoke("list") == {"hosts": [{**lab, "projects": [], "stages": {}}]}

    project = str(tmp_project.resolve())
    linked = tmp_path / "linked 'worktree'"
    _git(tmp_project, "worktree", "add", "--detach", str(linked))
    subdir = linked / "nested"
    subdir.mkdir()
    enabled = {"name": "lab", "project": project, "enabled": True, "stages": ["verify", "evidence"]}
    assert invoke("enable", "lab", subdir) == enabled
    assert invoke("enable", "lab", tmp_project) == enabled
    assert invoke("list") == {
        "hosts": [{**lab, "projects": [project], "stages": {project: ["verify", "evidence"]}}]
    }
    assert json.loads(isolated_config.read_text())["remote_projects"] == {project: ["lab"]}
    assert invoke("disable", "lab", subdir) == {**enabled, "enabled": False}
    assert json.loads(isolated_config.read_text())["remote_projects"] == {}

    other = tmp_path / "other project"
    other.mkdir()
    git_init(other)
    invoke("add", "spare", "--ssh", "dev@spare")
    invoke("enable", "spare", tmp_project)
    invoke("enable", "lab", tmp_project)
    invoke("enable", "lab", other)
    assert invoke("remove", "lab") == {"name": "lab", "removed": True}
    saved = json.loads(isolated_config.read_text())
    assert list(saved["hosts"]) == ["spare"]
    assert saved["remote_projects"] == {project: ["spare"]}
    assert invoke("list")["hosts"][0]["projects"] == [project]


def test_host_add_validation_and_replace(isolated_config, tmp_project, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    invoke("add", "lab", "--ssh", "dev@lab")
    invoke("enable", "lab", tmp_project)
    original = isolated_config.read_text()
    assert "--replace" in invoke("add", "lab", "--ssh", "dev@new", exit_code=1)["error"]
    assert (
        "port"
        in invoke("add", "lab", "--ssh", "dev@lab", "--port", 0, "--replace", exit_code=1)["error"]
    )
    assert "ssh" in invoke("add", "other", "--ssh", "not-a-destination", exit_code=1)["error"]
    assert isolated_config.read_text() == original
    new = invoke(
        "add",
        "lab",
        "--replace",
        "--ssh",
        "dev@new",
        "--port",
        2222,
        "--slots",
        3,
        "--root",
        "/srv/remote cache",
        "--identity",
        "~/.ssh/new key",
    )["host"]
    assert new == {
        "name": "lab",
        "ssh": "dev@new",
        "port": 2222,
        "slots": 3,
        "root": "/srv/remote cache",
        "identity": str(tmp_path / ".ssh/new key"),
    }
    project = str(tmp_project.resolve())
    assert invoke("list") == {
        "hosts": [{**new, "projects": [project], "stages": {project: ["verify", "evidence"]}}]
    }


@pytest.mark.parametrize("bare_path", ["bare.git", "bare-project/.git"])
def test_host_project_errors(isolated_config, tmp_project, tmp_path, bare_path):
    outside = tmp_path / "not-a-checkout"
    outside.mkdir()
    invoke("add", "lab", "--ssh", "dev@lab")
    original = isolated_config.read_text()
    for command in ("enable", "disable"):
        assert "unknown host 'missing'" in invoke(command, "missing", outside, exit_code=1)["error"]
        error = invoke(command, "lab", outside, exit_code=1)["error"]
        assert str(outside) in error and "not a git repository" in error
    assert "unknown host 'missing'" in invoke("remove", "missing", exit_code=1)["error"]

    bare = tmp_path / bare_path
    linked = tmp_path / "linked"
    _git(tmp_path, "clone", "--bare", str(tmp_project), str(bare))
    assert "no primary checkout" in invoke("enable", "lab", bare, exit_code=1)["error"]
    _git(bare, "worktree", "add", "--detach", str(linked))
    assert "no primary checkout" in invoke("enable", "lab", linked, exit_code=1)["error"]
    assert isolated_config.read_text() == original


def test_host_project_with_separate_git_dir(isolated_config, tmp_project, tmp_path):
    metadata = tmp_project / "metadata"
    linked = tmp_path / "linked"
    _git(tmp_project, "init", "--separate-git-dir", str(metadata))
    _git(tmp_project, "worktree", "add", "--detach", str(linked))
    invoke("add", "lab", "--ssh", "dev@lab")
    project = str(tmp_project.resolve())
    assert invoke("enable", "lab", linked) == {
        "name": "lab",
        "project": project,
        "enabled": True,
        "stages": ["verify", "evidence"],
    }
    assert json.loads(isolated_config.read_text())["remote_projects"] == {project: ["lab"]}
    assert invoke("disable", "lab", tmp_project) == {
        "name": "lab",
        "project": project,
        "enabled": False,
        "stages": ["verify", "evidence"],
    }
    assert json.loads(isolated_config.read_text())["remote_projects"] == {}


def test_remote_stage_enable_disable_canonical(isolated_config, tmp_project):
    invoke("add", "lab", "--ssh", "dev@lab")
    project = str(tmp_project.resolve())
    enabled = {"name": "lab", "project": project, "enabled": True}
    assert invoke("enable", "lab", tmp_project, "--stage", "verify") == {
        **enabled,
        "stages": ["verify"],
    }
    assert json.loads(isolated_config.read_text())["remote_projects"] == {
        project: {"verify": ["lab"]}
    }
    assert invoke("enable", "lab", tmp_project, "--stage", "evidence") == {
        **enabled,
        "stages": ["evidence"],
    }
    assert json.loads(isolated_config.read_text())["remote_projects"] == {project: ["lab"]}
    assert invoke("disable", "lab", tmp_project, "--stage", "evidence") == {
        **enabled,
        "enabled": False,
        "stages": ["evidence"],
    }
    assert json.loads(isolated_config.read_text())["remote_projects"] == {
        project: {"verify": ["lab"]}
    }
    assert invoke("disable", "lab", tmp_project) == {
        **enabled,
        "enabled": False,
        "stages": ["verify", "evidence"],
    }
    assert json.loads(isolated_config.read_text())["remote_projects"] == {}


@pytest.mark.parametrize("command", ["enable", "disable"])
def test_remote_stage_invalid_option(isolated_config, tmp_project, command):
    invoke("add", "lab", "--ssh", "dev@lab")
    invoke("enable", "lab", tmp_project)
    original = isolated_config.read_bytes()
    assert invoke(command, "lab", tmp_project, "--stage", "deploy", exit_code=1) == {
        "error": "invalid --stage 'deploy': expected verify, evidence or both"
    }
    assert isolated_config.read_bytes() == original


def test_remote_stage_list(isolated_config, tmp_project, tmp_path, git_init):
    other = tmp_path / "other project"
    other.mkdir()
    git_init(other)
    project, both = str(tmp_project.resolve()), str(other.resolve())
    lab = invoke("add", "lab", "--ssh", "dev@lab")["host"]
    spare = invoke("add", "spare", "--ssh", "dev@spare")["host"]
    invoke("enable", "lab", tmp_project, "--stage", "verify")
    invoke("enable", "spare", tmp_project, "--stage", "evidence")
    invoke("enable", "lab", other)

    assert invoke("list") == {
        "hosts": [
            {
                **lab,
                "projects": [project, both],
                "stages": {project: ["verify"], both: ["verify", "evidence"]},
            },
            {**spare, "projects": [project], "stages": {project: ["evidence"]}},
        ]
    }
    result = runner.invoke(app, ["host", "list"])
    assert result.exit_code == 0, result.output
    assert [line for line in result.output.splitlines() if line.startswith("  projects:")] == [
        f"  projects: {project} (verify), {both}",
        f"  projects: {project} (evidence)",
    ]


def test_remote_stage_remove(isolated_config, tmp_project):
    invoke("add", "lab", "--ssh", "dev@lab")
    invoke("add", "spare", "--ssh", "dev@spare")
    invoke("enable", "lab", tmp_project)
    invoke("enable", "spare", tmp_project, "--stage", "evidence")

    assert invoke("remove", "lab") == {"name": "lab", "removed": True}
    saved = json.loads(isolated_config.read_text())
    assert list(saved["hosts"]) == ["spare"]
    assert saved["remote_projects"] == {str(tmp_project.resolve()): {"evidence": ["spare"]}}


def test_host_list_invalid_config(isolated_config):
    isolated_config.parent.mkdir()
    isolated_config.write_text('{"hosts": []}')
    assert invoke("list", exit_code=1) == {"error": "hosts must be an object"}


@pytest.fixture
def fake_ssh(tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[1] / "mocks" / "fake_ssh.py"
    log = tmp_path / "ssh.jsonl"
    monkeypatch.setenv("HELMRAISER_SSH", str(script))
    monkeypatch.setenv("FAKE_SSH_LOG", str(log))
    monkeypatch.delenv("FAKE_SSH_UNREACHABLE", raising=False)
    return log


@pytest.fixture
def check_target(isolated_config, tmp_path, tmp_project, monkeypatch, fake_ssh):
    root = tmp_path / "host cache"
    invoke("add", "lab", "--ssh", "dev@lab", "--port", "2222", "--root", root)
    commit = _git(tmp_project, "rev-parse", "HEAD")
    monkeypatch.setattr(hosts, "code_commit", lambda: (commit, tmp_project))
    monkeypatch.setattr(
        hosts,
        "BUILD_VENV",
        "mkdir -p {dest}/.venv/bin\ntouch {dest}/.venv/bin/helmraiser\n"
        "chmod +x {dest}/.venv/bin/helmraiser\n",
    )
    return commit, root / "code" / commit / ".venv/bin/helmraiser"


@pytest.fixture
def probe_path(tmp_path, monkeypatch):
    bin_dir = tmp_path / "probe-bin"
    bin_dir.mkdir()
    for command in (
        "awk",
        "chmod",
        "flock",
        "git",
        "git-receive-pack",
        "mkdir",
        "mktemp",
        "nproc",
        "rm",
        "sh",
        "tar",
        "touch",
        "uname",
    ):
        binary = shutil.which(command)
        assert binary is not None, f"missing test dependency: {command}"
        (bin_dir / command).symlink_to(binary)
    (bin_dir / "python3").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(bin_dir))
    return bin_dir


def test_host_check_missing_tools(check_target, probe_path):
    docker = probe_path / "docker"
    docker.write_text("#!/bin/sh\necho 28.0.0\nexit 1\n")  # Failed output is not a version.
    docker.chmod(0o755)
    commit, entrypoint = check_target
    report = invoke("check", "lab", exit_code=1)
    assert report["name"] == "lab"
    assert report["reachable"] is True
    assert report["ok"] is False
    assert report["arch"]
    assert report["cores"] > 0
    assert report["memory_bytes"] > 0
    assert report["git"].startswith("git version ")
    assert report["docker"] is None
    assert report["tools"] == {
        "srt": None,
        "bwrap": None,
        "socat": None,
        "rg": None,
        "python3": str(probe_path / "python3"),
    }
    assert report["problems"] == [
        "Docker server version unavailable",
        "missing tool: srt",
        "missing tool: bwrap",
        "missing tool: socat",
        "missing tool: rg",
    ]
    assert report["code_commit"] == commit
    assert report["helmraiser"] == str(entrypoint)
    assert entrypoint.is_file()


def test_host_check_unreachable(check_target, fake_ssh, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_UNREACHABLE", "1")
    report = invoke("check", "lab", exit_code=1)
    assert report["reachable"] is False
    assert report["ok"] is False
    assert report["helmraiser"] is None
    assert report["problems"] == [
        "SSH probe failed: ssh: connect to host lab port 2222: Connection refused"
    ]
    calls = [json.loads(line) for line in fake_ssh.read_text().splitlines()]
    assert len(calls) == 1 and calls[0][-1].startswith("sh -c ")


def test_host_check_human_success(check_target, probe_path):
    docker = probe_path / "docker"
    docker.write_text("#!/bin/sh\necho 28.0.0\n")
    docker.chmod(0o755)
    for tool in ("srt", "bwrap", "socat", "rg"):
        (probe_path / tool).symlink_to("sh")  # The probe only looks up these tools.
    commit, entrypoint = check_target
    result = runner.invoke(app, ["host", "check", "lab"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert "reachable: True" in result.output
    assert "docker: 28.0.0" in result.output
    assert f"  srt: {probe_path / 'srt'}" in result.output
    assert f"code_commit: {commit}" in result.output
    assert f"helmraiser: {entrypoint}" in result.output
    assert "problems: (none)" in result.output
