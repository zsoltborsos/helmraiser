"""Remote host registry, transport, and readiness tests."""

import json
import shlex
import subprocess
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from helmraiser import code_snapshot, hosts


def test_load_hosts(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    loaded = hosts.load_hosts(
        {
            "hosts": {
                "Linux-1.dev": {
                    "ssh": "dev@lab",
                    "root": "/srv/helmraiser",
                    "identity": "~/.ssh/lab key",
                    "port": 2222,
                    "slots": 2,
                },
                "other": {"ssh": "dev@other", "root": "/home/dev/cache"},
            }
        }
    )
    host = loaded["Linux-1.dev"]
    assert host.as_dict() == {
        "name": "Linux-1.dev",
        "ssh": "dev@lab",
        "root": "/srv/helmraiser",
        "identity": str(tmp_path / ".ssh/lab key"),
        "port": 2222,
        "slots": 2,
    }
    with pytest.raises(FrozenInstanceError):
        host.slots = 3
    assert loaded["other"] == hosts.Host("other", "dev@other", 22, 1, Path("/home/dev/cache"), None)
    assert hosts.load_hosts({}) == {}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", "-lab"),
        ("name", "lab\n"),
        ("ssh", None),
        ("ssh", "lab"),
        ("ssh", "@lab"),
        ("ssh", "dev@"),
        ("ssh", "dev@@lab"),
        ("ssh", "dev@my lab"),
        ("ssh", "dev@la\0b"),
        ("ssh", "-dev@lab"),
        ("port", 0),
        ("port", 65536),
        ("port", "22"),
        ("port", True),
        ("slots", 0),
        ("slots", 1.5),
        ("slots", True),
        ("root", "~/cache"),
        ("root", "/srv/\0cache"),
        ("root", None),
        ("identity", "local-key"),
        ("identity", "/home/dev/key\0"),
        ("identity", "~helmraiser-test-no-such-user/key"),
    ],
)
def test_invalid_host_field(field, value):
    name = value if field == "name" else "lab"
    entry = {"ssh": "dev@lab", "root": "/srv/cache", field: value}
    with pytest.raises(ValueError) as exc:
        hosts.load_hosts({"hosts": {name: entry}})
    assert repr(name) in str(exc.value)
    assert f": {field}" in str(exc.value) or f"invalid {field}" in str(exc.value)


def test_invalid_registry():
    with pytest.raises(ValueError, match="hosts must be an object"):
        hosts.load_hosts({"hosts": []})
    with pytest.raises(ValueError, match="'lab': hosts entry must be an object"):
        hosts.load_hosts({"hosts": {"lab": []}})


def test_hosts_for_project(tmp_path):
    project = tmp_path / "checkout"
    project.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(project, target_is_directory=True)
    config = {
        "hosts": {
            "first": {"ssh": "dev@first", "root": "/srv/cache"},
            "second": {"ssh": "dev@second", "root": "/srv/cache"},
        },
        "remote_projects": {str(project.resolve()): ["second", "stale", "first"]},
    }
    assert [host.name for host in hosts.hosts_for_project(config, alias)] == ["second", "first"]
    assert hosts.hosts_for_project(config, tmp_path) == []
    copy = hosts.load_remote_projects(config)
    copy[str(project.resolve())].clear()
    assert config["remote_projects"][str(project.resolve())] == ["second", "stale", "first"]


@pytest.mark.parametrize("projects", [[], {1: []}, {"/project": "lab"}, {"/project": [False]}])
def test_invalid_remote_projects(projects):
    with pytest.raises(ValueError, match="remote_projects"):
        hosts.load_remote_projects({"remote_projects": projects})


@pytest.fixture
def lab(tmp_path):
    return hosts.Host("lab", "dev@lab", 2222, 1, tmp_path / "host", None)


@pytest.fixture
def fake_ssh(monkeypatch, tmp_path):
    script = Path(__file__).resolve().parent / "mocks" / "fake_ssh.py"
    log = tmp_path / "ssh.jsonl"
    monkeypatch.setenv("HELMRAISER_SSH", str(script))
    monkeypatch.setenv("FAKE_SSH_LOG", str(log))
    monkeypatch.delenv("FAKE_SSH_UNREACHABLE", raising=False)
    return log


@pytest.mark.parametrize("with_key", [False, True])
def test_ssh_argv(monkeypatch, tmp_path, with_key):
    binary = str(tmp_path / "my ssh")
    identity = tmp_path / "a 'key'" if with_key else None
    host = hosts.Host("lab", "dev@lab", 2222, 2, Path("/srv/cache"), identity)
    monkeypatch.delenv("HELMRAISER_SSH", raising=False)
    assert hosts.ssh_bin() == "ssh"
    monkeypatch.setenv("HELMRAISER_SSH", binary)
    expected = [binary, "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-p", "2222"]
    if identity:
        expected.extend(["-i", str(identity), "-o", "IdentitiesOnly=yes"])
    command = "printf '%s\\n' 'a b'"
    assert hosts.ssh_argv(host, command) == [*expected, "dev@lab", command]
    assert shlex.split(hosts.git_ssh_command(host)) == expected


@pytest.mark.parametrize("input", [None, "", "message\n"])
def test_run_remote(lab, fake_ssh, input):
    command = "cat; echo problem >&2; exit 7"
    result = hosts.run_remote(lab, command, input=input, timeout=5)
    assert result.returncode == 7
    assert result.stdout == (input or "")
    assert result.stderr == "problem\n"
    assert json.loads(fake_ssh.read_text()) == hosts.ssh_argv(lab, command)[1:]


def test_run_remote_timeout(lab, monkeypatch):
    def timed_out(argv, **kwargs):
        assert kwargs["timeout"] == 0.5
        assert kwargs["stdin"] == subprocess.DEVNULL
        raise subprocess.TimeoutExpired(argv, 0.5, output=b"partial", stderr=b"warning: \xff")

    monkeypatch.setattr(hosts.subprocess, "run", timed_out)
    result = hosts.run_remote(lab, "true", timeout=0.5)
    assert result.returncode == 124
    assert result.stdout == "partial"
    assert "warning:" in result.stderr
    assert "timed out after 0.5 seconds" in result.stderr


def test_run_remote_missing_binary(lab, monkeypatch, tmp_path):
    monkeypatch.setenv("HELMRAISER_SSH", str(tmp_path / "no-ssh"))
    result = hosts.run_remote(lab, "true", timeout=5)
    assert result.returncode != 0
    assert "no-ssh" in result.stderr


def _git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


def test_code_commit_from_checkout(tmp_project, tmp_path, monkeypatch):
    package = tmp_project / "src/helmraiser"
    package.mkdir(parents=True)
    monkeypatch.setattr(code_snapshot, "package_dir", lambda: package.resolve())
    monkeypatch.setenv(code_snapshot.SOURCE_REPO_ENV, str(tmp_path / "not-the-repo"))
    assert hosts.code_commit() == (_git(tmp_project, "rev-parse", "HEAD"), tmp_project.resolve())


def test_code_commit_from_snapshot(tmp_project, tmp_path, monkeypatch):
    commit = _git(tmp_project, "rev-parse", "HEAD")
    _git(tmp_project, "commit", "--allow-empty", "-m", "HEAD has moved")
    assert commit != _git(tmp_project, "rev-parse", "HEAD")
    monkeypatch.setattr(code_snapshot, "package_dir", lambda: tmp_path / "exported/src/helmraiser")
    monkeypatch.setenv(code_snapshot.SNAPSHOT_ENV, commit)
    monkeypatch.setenv(code_snapshot.SOURCE_REPO_ENV, str(tmp_project))
    assert hosts.code_commit() == (commit, tmp_project.resolve())


def test_code_commit_unresolved(tmp_project, tmp_path, monkeypatch):
    monkeypatch.setattr(code_snapshot, "package_dir", lambda: tmp_path)
    with pytest.raises(RuntimeError, match="cannot find the source repository"):
        hosts.code_commit()
    monkeypatch.setenv(code_snapshot.SOURCE_REPO_ENV, str(tmp_project))
    monkeypatch.setenv(code_snapshot.SNAPSHOT_ENV, "0" * 40)
    with pytest.raises(RuntimeError, match="cannot resolve Helmraiser code commit"):
        hosts.code_commit()
    monkeypatch.setenv(code_snapshot.SNAPSHOT_ENV, "HEAD")
    with pytest.raises(RuntimeError, match="invalid Helmraiser code snapshot commit"):
        hosts.code_commit()
