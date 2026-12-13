"""Remote host registry, transport, and readiness tests."""

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from helmraiser import hosts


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
