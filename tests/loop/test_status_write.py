import copy
import json
import os
from pathlib import Path

import pytest

from helmraiser.loop import status


@pytest.fixture
def payload():
    return {
        "updated_at": "before",
        "paused": None,
        "elapsed": 0.4,
        "routing": {
            "headroom": {
                "codex": {
                    "has_headroom": True,
                    "weekly": {"elapsed": 0.4, "headroom": 0.2, "used": 0.2, "target": 1},
                    "daily": {"elapsed": 0.4, "headroom": 0.3, "used": 0.1, "target": 1},
                },
                "claude": {
                    "has_headroom": False,
                    "weekly": {"elapsed": 0.4, "headroom": -0.1, "used": 0.5, "target": 1},
                },
            },
        },
    }


def test_ignores_timestamp_and_paced_headroom(tmp_path, payload, monkeypatch):
    path = status.write_status_atomic(payload, tmp_path / "status.json")
    os.utime(path, (1, 1))
    previous = (path.read_bytes(), path.stat().st_mtime_ns)
    payload["updated_at"] = "after"
    for provider in payload["routing"]["headroom"].values():
        for window in provider.values():
            if isinstance(window, dict):
                window["elapsed"] += 0.01
                window["headroom"] += 0.01
    candidate = copy.deepcopy(payload)

    def unexpected_tempfile(*args, **kwargs):
        pytest.fail("Equivalent snapshots must not create a temp file")

    monkeypatch.setattr(status.tempfile, "mkstemp", unexpected_tempfile)
    assert status.write_status_atomic(payload, path) == path
    assert (path.read_bytes(), path.stat().st_mtime_ns) == previous
    assert payload == candidate


@pytest.mark.parametrize(
    ("keys", "value"),
    [
        (("paused",), {"reason": "maintenance"}),
        (("routing", "headroom", "codex", "has_headroom"), False),
        (("routing", "headroom", "codex", "weekly", "used"), 0.25),
        (("routing", "headroom", "codex", "weekly", "target"), 0.9),
        (("elapsed",), 0.5),
    ],
)
def test_rewrites_meaningful_changes(tmp_path, payload, keys, value):
    path = status.write_status_atomic(payload, tmp_path / "status.json")
    os.utime(path, (1, 1))
    mtime = path.stat().st_mtime_ns
    changed = payload
    for key in keys[:-1]:
        changed = changed[key]
    changed[keys[-1]] = value
    payload["updated_at"] = "after"

    assert status.write_status_atomic(payload, path) == path
    assert path.stat().st_mtime_ns != mtime
    assert json.loads(path.read_bytes()) == payload


def test_replaces_numeric_boolean(tmp_path, payload):
    path = tmp_path / "status.json"
    existing = copy.deepcopy(payload)
    existing["routing"]["headroom"]["codex"]["has_headroom"] = 1
    path.write_text(json.dumps(existing), encoding="utf-8")

    assert status.write_status_atomic(payload, path) == path
    written = json.loads(path.read_bytes())
    assert written["routing"]["headroom"]["codex"]["has_headroom"] is True


@pytest.mark.parametrize("number", [float("nan"), float("inf"), float("-inf")])
def test_replaces_invalid_constant_in_ignored_field(tmp_path, payload, number):
    path = tmp_path / "status.json"
    existing = copy.deepcopy(payload)
    existing["routing"]["headroom"]["codex"]["weekly"]["elapsed"] = number
    path.write_text(json.dumps(existing), encoding="utf-8")

    assert status.write_status_atomic(payload, path) == path
    assert json.loads(path.read_bytes()) == payload


@pytest.mark.parametrize("invalid", [b"{broken", b"[]", b"\xff", b"[" * 2000])
def test_replaces_invalid_snapshot(tmp_path, payload, invalid):
    path = tmp_path / "status.json"
    path.write_bytes(invalid)
    assert status.write_status_atomic(payload, path) == path
    assert json.loads(path.read_bytes()) == payload


def test_replaces_unreadable_snapshot(tmp_path, payload, monkeypatch):
    path = status.write_status_atomic(payload, tmp_path / "status.json")
    payload["updated_at"] = "after"
    read_text = Path.read_text

    def deny_snapshot_read(self, *args, **kwargs):
        if self == path:
            raise PermissionError("unreadable snapshot")
        return read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny_snapshot_read)
    assert status.write_status_atomic(payload, path) == path
    assert json.loads(path.read_bytes()) == payload
