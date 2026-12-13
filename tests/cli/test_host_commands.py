"""Remote host registry and readiness through the real CLI."""

import json
import subprocess

import pytest
from typer.testing import CliRunner

from helmraiser import config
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
    assert invoke("list") == {"hosts": [{**lab, "projects": []}]}

    project = str(tmp_project.resolve())
    linked = tmp_path / "linked 'worktree'"
    _git(tmp_project, "worktree", "add", "--detach", str(linked))
    subdir = linked / "nested"
    subdir.mkdir()
    enabled = {"name": "lab", "project": project, "enabled": True}
    assert invoke("enable", "lab", subdir) == enabled
    assert invoke("enable", "lab", tmp_project) == enabled
    assert invoke("list") == {"hosts": [{**lab, "projects": [project]}]}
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
    assert invoke("list") == {"hosts": [{**new, "projects": [str(tmp_project.resolve())]}]}


def test_host_project_errors(isolated_config, tmp_project, tmp_path):
    outside = tmp_path / "not-a-checkout"
    outside.mkdir()
    invoke("add", "lab", "--ssh", "dev@lab")
    original = isolated_config.read_text()
    for command in ("enable", "disable"):
        assert "unknown host 'missing'" in invoke(command, "missing", outside, exit_code=1)["error"]
        error = invoke(command, "lab", outside, exit_code=1)["error"]
        assert str(outside) in error and "not a git repository" in error
    assert "unknown host 'missing'" in invoke("remove", "missing", exit_code=1)["error"]

    bare = tmp_path / "bare.git"
    linked = tmp_path / "linked"
    _git(tmp_path, "clone", "--bare", str(tmp_project), str(bare))
    _git(bare, "worktree", "add", "--detach", str(linked))
    assert "no primary checkout" in invoke("enable", "lab", linked, exit_code=1)["error"]
    assert isolated_config.read_text() == original


def test_host_list_invalid_config(isolated_config):
    isolated_config.parent.mkdir()
    isolated_config.write_text('{"hosts": []}')
    assert invoke("list", exit_code=1) == {"error": "hosts must be an object"}
