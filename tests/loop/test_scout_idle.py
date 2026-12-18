"""Settings, ledger and eligibility contracts for idle-time scouts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from helmraiser.ledger.db import Ledger
from helmraiser.loop.scout_idle import IdleSettings, idle_hours_for, idle_settings
from helmraiser.loop.scout_state import ScoutError


def test_scout_idle_gate_settings_defaults() -> None:
    assert idle_settings({}) == IdleSettings(False, 6.0, 6, ("docs", "tests"), {})
    assert idle_settings({"routing": {"scout": {"idle": {"max_per_day": 4}}}}) == IdleSettings(
        False, 6.0, 4, ("docs", "tests"), {}
    )


@pytest.mark.parametrize(
    ("config", "key"),
    [
        ({"routing": None}, "routing must be an object"),
        ({"routing": {"scout": []}}, "routing.scout must be an object"),
        ({"routing": {"scout": {"idle": False}}}, "routing.scout.idle must be an object"),
    ],
)
def test_scout_idle_gate_settings_invalid_blocks(config: dict[str, Any], key: str) -> None:
    with pytest.raises(ScoutError) as caught:
        idle_settings(config)
    assert key in str(caught.value)


@pytest.mark.parametrize(
    ("key", "value", "detail"),
    [
        ("enabled", 1, "boolean"),
        ("idle_hours", True, "positive number"),
        ("idle_hours", 0, "positive number"),
        ("idle_hours", -1, "positive number"),
        ("idle_hours", float("inf"), "finite"),
        ("idle_hours", float("nan"), "finite"),
        ("idle_hours", 10**400, "finite"),
        ("idle_hours", "2", "positive number"),
        ("max_per_day", True, "positive integer"),
        ("max_per_day", 0, "positive integer"),
        ("max_per_day", -1, "positive integer"),
        ("max_per_day", 2.0, "positive integer"),
        ("max_per_day", float("inf"), "positive integer"),
        ("max_per_day", "2", "positive integer"),
        ("lenses", "docs", "non-empty list"),
        ("lenses", [], "non-empty list"),
        ("lenses", ["docs", "docs"], "duplicate lens: 'docs'"),
        ("lenses", ["docz"], "unknown lens: 'docz'"),
        ("lenses", [[]], "unknown lens"),
        ("projects", [], "must be an object"),
        ("projects", {"": {}}, "non-empty string path"),
        ("projects", {1: {}}, "non-empty string path"),
        ("projects", {"\x00": {}}, "cannot be resolved"),
        ("projects", {"/a": None}, "['/a'] must be an object"),
        ("projects", {"/a": {"hours": 1}}, "unknown key: 'hours'"),
        ("projects", {"/a": {"idle_hours": False}}, "['/a'].idle_hours must be"),
    ],
)
def test_scout_idle_gate_settings_invalid(key: str, value: object, detail: str) -> None:
    with pytest.raises(ScoutError) as caught:
        idle_settings({"routing": {"scout": {"idle": {key: value}}}})
    assert f"routing.scout.idle.{key}" in str(caught.value)
    assert detail in str(caught.value)


def test_scout_idle_gate_settings_project_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    config = {
        "routing": {
            "scout": {
                "idle": {
                    "enabled": True,
                    "idle_hours": 5,
                    "lenses": ["tests", "docs"],
                    "projects": {"~/first": {"idle_hours": 1.5}, "~/second": {}},
                }
            }
        }
    }
    settings = idle_settings(config)
    assert settings == IdleSettings(
        True, 5.0, 6, ("tests", "docs"), {tmp_path / "first": 1.5, tmp_path / "second": None}
    )
    assert idle_hours_for(settings, Path("~/first")) == 1.5
    assert idle_hours_for(settings, tmp_path / "second") == 5.0
    assert idle_hours_for(settings, tmp_path / "unlisted") == 5.0


def test_scout_idle_gate_head_observation(ledger: Ledger) -> None:
    assert ledger.head_observation("/project") is None
    assert ledger.observe_head("/project", "first-head", 100.0) == 100.0
    assert ledger.observe_head("/project", "first-head", 200.0) == 100.0
    assert ledger.observe_head("/project", "new-head", 300.0) == 300.0
    with Ledger(ledger.db_path) as reader:
        assert reader.head_observation("/project") == {"head": "new-head", "since": 300.0}


def test_scout_idle_gate_marker_round_trip(ledger: Ledger) -> None:
    ledger.mark_idle_scout("later", "/a", "aa", 30.0)
    ledger.mark_idle_scout("second", "/b", "bb", 10.0)
    ledger.mark_idle_scout("first", "/a", "ac", 10.0)
    with Ledger(ledger.db_path) as reader:
        assert reader.idle_scout_marks() == [
            {"scout_id": "first", "project": "/a", "head": "ac", "started_at": 10.0},
            {"scout_id": "second", "project": "/b", "head": "bb", "started_at": 10.0},
            {"scout_id": "later", "project": "/a", "head": "aa", "started_at": 30.0},
        ]
        assert reader.idle_scout_marks("/a") == [
            {"scout_id": "first", "project": "/a", "head": "ac", "started_at": 10.0},
            {"scout_id": "later", "project": "/a", "head": "aa", "started_at": 30.0},
        ]
        ledger.clear_idle_scout("first")
        ledger.clear_idle_scout("first")
        assert reader.idle_scout_marks("/a") == [
            {"scout_id": "later", "project": "/a", "head": "aa", "started_at": 30.0}
        ]
