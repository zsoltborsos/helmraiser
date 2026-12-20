"""Settings, ledger and eligibility contracts for idle-time scouts."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from helmraiser.ledger.db import Ledger
from helmraiser.loop import scout_state
from helmraiser.loop.scout_idle import (
    IdleSettings,
    idle_hours_for,
    idle_settings,
    pick_idle_lens,
    project_idle,
)
from helmraiser.loop.scout_state import ScoutError, head_commit, scout_gate
from tests.cli.test_scout_requests import (
    available_headroom,  # noqa: F401
    config_for,
    introduce_claim_blocker,
)
from tests.ledger.test_db import make_spec

NOW = 200000.0


def test_scout_idle_gate_settings_defaults() -> None:
    assert idle_settings({}) == IdleSettings(
        False, 6.0, 6, ("docs", "tests", "cleanup", "housekeeping"), {}
    )
    assert idle_settings({"routing": {"scout": {"idle": {"max_per_day": 4}}}}) == IdleSettings(
        False, 6.0, 4, ("docs", "tests", "cleanup", "housekeeping"), {}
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


@pytest.fixture
def idle_config(tmp_project: Path, request: pytest.FixtureRequest) -> dict[str, Any]:
    request.getfixturevalue("available_headroom")
    config = config_for(tmp_project)
    config["routing"]["scout"]["idle"] = {"enabled": True}
    return config


@pytest.fixture
def observed_head(ledger: Ledger, tmp_project: Path) -> str:
    head = head_commit(tmp_project)
    ledger.observe_head(str(tmp_project), head, 170000.0)
    return head


def record_scout(
    ledger: Ledger,
    repo: Path,
    scout_id: str,
    lens: str,
    head: str,
    started: float,
    ended: float,
    outcome: str = "succeeded",
) -> None:
    ledger.create_scout(
        {
            "id": scout_id,
            "project": str(repo),
            "lens": lens,
            "head_commit": head,
            "started_at": started,
            "ended_at": ended,
            "outcome": outcome,
            "model": "p/m",
            "report_path": str(repo.parent / f"{scout_id}.md"),
        }
    )


def forbid_git(*args: object) -> str:
    pytest.fail("unexpected Git HEAD read")


def test_scout_idle_gate_independent_switches(
    tmp_project: Path, ledger: Ledger, idle_config: dict[str, Any], observed_head: str
) -> None:
    scout = idle_config["routing"]["scout"]
    scout.update(enabled=True, lenses={"docs": {"auto": True}}, idle={"enabled": False})
    with pytest.raises(ScoutError, match=r"^routing\.scout\.idle\.enabled is false$"):
        scout_gate(tmp_project, ledger, idle_config, NOW, lens="docs", idle=True, automatic=True)
    scout.update(enabled=False, lenses={"docs": {"auto": False}}, idle={"enabled": True})
    assert (
        scout_gate(tmp_project, ledger, idle_config, NOW, lens="docs", idle=True, automatic=True)
        == "openai-codex/gpt-6.1-sol:high"
    )


def test_scout_idle_gate_ordinary_scout_unaffected(
    tmp_project: Path, ledger: Ledger, idle_config: dict[str, Any]
) -> None:
    scout = idle_config["routing"]["scout"]
    scout.update(enabled=True, idle="invalid")
    assert (
        scout_gate(tmp_project, ledger, idle_config, NOW, lens="docs")
        == "openai-codex/gpt-6.1-sol:high"
    )
    scout.update(enabled=False, idle={"enabled": True})
    with pytest.raises(ScoutError, match=r"^routing\.scout\.enabled is false$"):
        scout_gate(tmp_project, ledger, idle_config, NOW, lens="docs")


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        (
            {"idle": {"enabled": True, "lenses": ["tests"]}},
            "lens is not in routing.scout.idle.lenses: docs",
        ),
        (
            {"idle": {"enabled": True, "projects": {"/elsewhere": {}}}},
            "project is not in routing.scout.idle.projects:",
        ),
        ({"focus_projects": []}, "project is not in routing.scout.focus_projects:"),
    ],
)
def test_scout_idle_gate_filters(
    tmp_project: Path,
    ledger: Ledger,
    idle_config: dict[str, Any],
    changes: dict[str, Any],
    message: str,
) -> None:
    idle_config["routing"]["scout"].update(changes)
    with pytest.raises(ScoutError, match=message):
        scout_gate(tmp_project, ledger, idle_config, NOW, lens="docs", idle=True)


def test_scout_idle_gate_project_paused(
    tmp_project: Path, ledger: Ledger, idle_config: dict[str, Any]
) -> None:
    idle_config["routing"]["scout"]["paused_projects"] = [str(tmp_project)]
    with pytest.raises(ScoutError, match="project is paused for scouting:"):
        scout_gate(tmp_project, ledger, idle_config, NOW, lens="docs", idle=True)


@pytest.mark.parametrize(
    ("observation", "message"),
    [("missing", "wait 6 hours"), ("stale", "wait 6 hours"), ("young", "wait 4 more hours")],
)
def test_scout_idle_gate_waits_for_head_age(
    tmp_project: Path, ledger: Ledger, idle_config: dict[str, Any], observation: str, message: str
) -> None:
    if observation == "stale":
        ledger.observe_head(str(tmp_project), "stale-head", 170000.0)
    elif observation == "young":
        ledger.observe_head(str(tmp_project), head_commit(tmp_project), 192800.0)
    with pytest.raises(ScoutError, match=message) as caught:
        scout_gate(tmp_project, ledger, idle_config, NOW, lens="docs", idle=True)
    assert caught.value.wait_reason == "not idle"


def test_scout_idle_gate_project_hours_override(
    tmp_project: Path, ledger: Ledger, idle_config: dict[str, Any]
) -> None:
    idle_config["routing"]["scout"]["idle"]["projects"] = {str(tmp_project): {"idle_hours": 2}}
    ledger.observe_head(str(tmp_project), head_commit(tmp_project), 192800.0)
    assert (
        scout_gate(tmp_project, ledger, idle_config, NOW, lens="docs", idle=True)
        == "openai-codex/gpt-6.1-sol:high"
    )


@pytest.mark.parametrize(
    ("blocker", "reason", "message"),
    [
        ("pause", "queue paused", "queue is paused"),
        ("queued", "project busy", "project has queued work"),
        ("running", "project busy", "project has a non-terminal run: running"),
        ("awaiting_approval", "project busy", "project has a non-terminal run: awaiting_approval"),
    ],
)
def test_scout_idle_gate_project_busy(
    tmp_project: Path,
    ledger: Ledger,
    idle_config: dict[str, Any],
    observed_head: str,
    blocker: str,
    reason: str,
    message: str,
) -> None:
    introduce_claim_blocker(ledger, tmp_project, blocker)
    with pytest.raises(ScoutError, match=message) as caught:
        scout_gate(tmp_project, ledger, idle_config, NOW, lens="docs", idle=True)
    assert caught.value.wait_reason == reason


def test_scout_idle_gate_draft_cap(
    tmp_project: Path, ledger: Ledger, idle_config: dict[str, Any], observed_head: str
) -> None:
    for task_id in ("first", "second", "third"):
        ledger.upsert_task(make_spec(tmp_project, task_id, status="draft"), "draft")
    with pytest.raises(ScoutError, match=r"3 pending drafts \(maximum 3\)") as caught:
        scout_gate(tmp_project, ledger, idle_config, NOW, lens="docs", idle=True)
    assert caught.value.wait_reason == "draft cap"


def test_scout_idle_gate_no_headroom(
    tmp_project: Path,
    ledger: Ledger,
    idle_config: dict[str, Any],
    observed_head: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scout_state, "calculate_headroom", lambda *args: {})
    with pytest.raises(ScoutError) as caught:
        scout_gate(tmp_project, ledger, idle_config, NOW, lens="docs", idle=True)
    assert caught.value.wait_reason == "no headroom"


def test_scout_max_used_allows_idle_gate(
    tmp_project: Path,
    ledger: Ledger,
    observed_head: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = config_for(tmp_project)
    scout = config["routing"]["scout"]
    scout.update(idle={"enabled": True}, max_used=0.85)
    monkeypatch.setattr(
        scout_state.spend,
        "live_for",
        lambda ledger, config, now, *, refresh: {
            "openai-codex": {
                "week": {"fraction": 0.60, "resets_at": now + scout_state.spend.WEEK_SECONDS / 2}
            }
        },
    )

    model = scout_gate(
        tmp_project,
        ledger,
        config,
        NOW,
        lens="docs",
        idle=True,
        refresh=False,
        current_head=observed_head,
    )

    assert model == scout["model"]


def test_scout_idle_gate_keeps_cooldown(
    tmp_project: Path, ledger: Ledger, idle_config: dict[str, Any], observed_head: str
) -> None:
    record_scout(ledger, tmp_project, "recent", "docs", observed_head, 199000.0, 199100.0)
    with pytest.raises(
        ScoutError, match="repository HEAD is unchanged and scout cooldown has not elapsed"
    ):
        scout_gate(
            tmp_project,
            ledger,
            idle_config,
            NOW,
            lens="docs",
            idle=True,
            ignore_enabled_and_cooldown=True,
        )


def test_scout_idle_gate_supplied_head(
    tmp_project: Path,
    ledger: Ledger,
    idle_config: dict[str, Any],
    observed_head: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record_scout(ledger, tmp_project, "old", "docs", observed_head, 100000.0, 100100.0)
    assert (
        scout_gate(tmp_project, ledger, idle_config, NOW, lens="docs", idle=True)
        == "openai-codex/gpt-6.1-sol:high"
    )
    monkeypatch.setattr(scout_state, "head_commit", forbid_git)
    assert (
        scout_gate(
            tmp_project,
            ledger,
            idle_config,
            NOW,
            lens="docs",
            idle=True,
            current_head=observed_head,
        )
        == "openai-codex/gpt-6.1-sol:high"
    )


def test_scout_idle_gate_window(
    tmp_project: Path, ledger: Ledger, idle_config: dict[str, Any], observed_head: str
) -> None:
    record_scout(ledger, tmp_project, "failed", "docs", observed_head, 1000.0, 1001.0, "failed")
    ledger.mark_idle_scout("failed", str(tmp_project), observed_head, 1000.0)
    with pytest.raises(ScoutError) as caught:
        scout_gate(tmp_project, ledger, idle_config, NOW, lens="docs", idle=True)
    assert caught.value.wait_reason == "window used"

    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "advance HEAD"],
        cwd=tmp_project,
        check=True,
        capture_output=True,
    )
    ledger.observe_head(str(tmp_project), head_commit(tmp_project), NOW)
    assert (
        scout_gate(tmp_project, ledger, idle_config, 221600.0, lens="docs", idle=True)
        == "openai-codex/gpt-6.1-sol:high"
    )


@pytest.mark.parametrize(
    ("started_at", "reason"), [(113601.0, "daily cap"), (113600.0, None), (113599.0, None)]
)
def test_scout_idle_gate_daily_cap(
    tmp_project: Path,
    ledger: Ledger,
    idle_config: dict[str, Any],
    observed_head: str,
    started_at: float,
    reason: str | None,
) -> None:
    idle_config["routing"]["scout"]["idle"]["max_per_day"] = 1
    ledger.mark_idle_scout("in-flight", "/another-project", "different-head", started_at)
    if reason is None:
        assert (
            scout_gate(tmp_project, ledger, idle_config, NOW, lens="docs", idle=True)
            == "openai-codex/gpt-6.1-sol:high"
        )
    else:
        with pytest.raises(ScoutError) as caught:
            scout_gate(tmp_project, ledger, idle_config, NOW, lens="docs", idle=True)
        assert caught.value.wait_reason == reason


def test_scout_idle_gate_own_marker(
    tmp_project: Path, ledger: Ledger, idle_config: dict[str, Any], observed_head: str
) -> None:
    idle_config["routing"]["scout"]["idle"]["max_per_day"] = 1
    ledger.mark_idle_scout("child", str(tmp_project), observed_head, 199999.0)
    with pytest.raises(ScoutError) as caught:
        scout_gate(tmp_project, ledger, idle_config, NOW, lens="docs", idle=True)
    assert caught.value.wait_reason == "window used"
    assert (
        scout_gate(
            tmp_project, ledger, idle_config, NOW, lens="docs", idle=True, own_scout_id="child"
        )
        == "openai-codex/gpt-6.1-sol:high"
    )
    ledger.mark_idle_scout("other", "/another-project", "different-head", 199998.0)
    with pytest.raises(ScoutError) as caught:
        scout_gate(
            tmp_project, ledger, idle_config, NOW, lens="docs", idle=True, own_scout_id="child"
        )
    assert caught.value.wait_reason == "daily cap"


def test_scout_idle_gate_lens_rotation(
    tmp_project: Path, ledger: Ledger, idle_config: dict[str, Any], observed_head: str
) -> None:
    scout = idle_config["routing"]["scout"]
    settings = idle_settings(idle_config)
    assert pick_idle_lens(tmp_project, ledger, idle_config, NOW, settings) == "docs"
    record_scout(ledger, tmp_project, "docs-1", "docs", observed_head, 100000.0, 100100.0)
    record_scout(
        ledger, tmp_project, "failed", "tests", observed_head, 110000.0, 110100.0, "failed"
    )
    assert pick_idle_lens(tmp_project, ledger, idle_config, NOW, settings) == "tests"

    record_scout(ledger, tmp_project, "tests-1", "tests", observed_head, 90000.0, 109000.0)
    assert pick_idle_lens(tmp_project, ledger, idle_config, NOW, settings) == "cleanup"
    record_scout(ledger, tmp_project, "cleanup-1", "cleanup", observed_head, 198000.0, 198100.0)
    with pytest.raises(ScoutError, match="no idle scout lens is due"):
        pick_idle_lens(tmp_project, ledger, idle_config, NOW, settings)
    assert pick_idle_lens(tmp_project, ledger, idle_config, 201700.0, settings) == "housekeeping"
    record_scout(
        ledger, tmp_project, "housekeeping-1", "housekeeping", observed_head, 198200.0, 198300.0
    )
    due_at = 201900.0
    assert pick_idle_lens(tmp_project, ledger, idle_config, due_at, settings) == "docs"
    record_scout(ledger, tmp_project, "docs-2", "docs", observed_head, 103000.0, 109000.0)
    scout["idle"]["lenses"] = ["tests", "docs"]
    assert (
        pick_idle_lens(tmp_project, ledger, idle_config, due_at, idle_settings(idle_config))
        == "tests"
    )

    scout["lenses"] = {"docs": {"cooldown_hours": 48}}
    assert pick_idle_lens(tmp_project, ledger, idle_config, due_at, settings) == "tests"
    record_scout(ledger, tmp_project, "tests-2", "tests", observed_head, 198200.0, 198300.0)
    with pytest.raises(ScoutError) as caught:
        pick_idle_lens(tmp_project, ledger, idle_config, due_at, settings)
    assert caught.value.wait_reason == "cooldown"


def test_scout_idle_picker_skips_capped_lenses(
    tmp_project: Path, ledger: Ledger, idle_config: dict[str, Any], observed_head: str
) -> None:
    scout = idle_config["routing"]["scout"]
    scout["max_pending_per_lens"] = 1
    scout["idle"]["lenses"] = ["docs", "tests"]
    settings = idle_settings(idle_config)
    for lens in settings.lenses:
        record_scout(ledger, tmp_project, lens, lens, observed_head, NOW - 60, NOW - 1, "failed")
    assert pick_idle_lens(tmp_project, ledger, idle_config, NOW, settings) == "docs"

    docs = ledger.upsert_task(make_spec(tmp_project, "docs-draft", status="draft"), "")
    ledger.create_scout_draft(docs, "docs", {})
    with pytest.raises(ScoutError, match=r"lens 'docs'.*maximum 1") as gate:
        scout_gate(tmp_project, ledger, idle_config, NOW, lens="docs", idle=True)
    assert gate.value.wait_reason == "draft cap"
    assert pick_idle_lens(tmp_project, ledger, idle_config, NOW, settings) == "tests"

    tests = ledger.upsert_task(make_spec(tmp_project, "tests-draft", status="draft"), "")
    ledger.create_scout_draft(tests, "tests", {})
    with pytest.raises(ScoutError, match=r"lens 'docs'.*maximum 1") as picker:
        pick_idle_lens(tmp_project, ledger, idle_config, NOW, settings)
    assert picker.value.wait_reason == "draft cap"


def test_scout_idle_gate_lens_supplied_head(
    tmp_project: Path,
    ledger: Ledger,
    idle_config: dict[str, Any],
    observed_head: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record_scout(ledger, tmp_project, "recent", "docs", observed_head, 196300.0, NOW - 3600)
    settings = idle_settings(idle_config)
    assert pick_idle_lens(tmp_project, ledger, idle_config, NOW, settings) == "tests"
    monkeypatch.setattr(scout_state, "head_commit", forbid_git)
    assert pick_idle_lens(tmp_project, ledger, idle_config, NOW, settings, observed_head) == "tests"


def test_scout_idle_gate_project_idle(
    tmp_project: Path, ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scout_state, "head_commit", forbid_git)
    settings = IdleSettings(False, 6.0, 1, ("docs",), {tmp_project: 2.0})
    assert project_idle(ledger, tmp_project, NOW, settings) is False
    ledger.observe_head(str(tmp_project), "recorded-head", 192800.0)
    assert project_idle(ledger, tmp_project, 199999.0, settings) is False
    for task_id in ("first", "second", "third"):
        ledger.upsert_task(make_spec(tmp_project, task_id, status="draft"), "draft")
    ledger.mark_idle_scout("capped", str(tmp_project), "recorded-head", 199999.0)
    assert project_idle(ledger, tmp_project, NOW, settings) is True
    ledger.pause_queue("maintenance")
    assert project_idle(ledger, tmp_project, NOW, settings) is False
    ledger.resume_queue()
    introduce_claim_blocker(ledger, tmp_project, "queued")
    assert project_idle(ledger, tmp_project, NOW, settings) is False
