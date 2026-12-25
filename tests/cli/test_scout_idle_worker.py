"""Idle scout dispatch and lifecycle through the watch supervisor, without a model."""

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from helmraiser.cli import supervisor
from helmraiser.config import save_config
from helmraiser.ledger.db import Ledger, ProjectScope
from helmraiser.loop import scout_state, status
from tests.cli.test_scout_requests import config_for
from tests.cli.test_supervisor import FakeChild, Harness, events, make_supervisor, supervise
from tests.ledger.test_db import busy_error, make_spec
from tests.loop.test_scout_recovery import make_scout_lock, seed_scout


@pytest.fixture
def harness(tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor, "_read_child_stat", lambda pid: ("S", str(pid)))
    harness = Harness(Ledger(tmp_path / "data" / "helmraiser.db"))
    harness.now = 100000.0
    return harness


@pytest.fixture
def heads(monkeypatch):
    heads = {}
    monkeypatch.setattr(supervisor, "head_commit", lambda repo: heads.get(repo, "head-1"))
    monkeypatch.setattr(scout_state, "head_commit", lambda repo: pytest.fail("extra Git read"))
    return heads


@pytest.fixture(autouse=True)
def cached_usage(monkeypatch):
    calls = []

    def live_for(ledger, config, now, *, refresh):
        calls.append(refresh)
        return {}

    monkeypatch.setattr(scout_state.spend, "live_for", live_for)
    monkeypatch.setattr(scout_state.spend, "usage", lambda *args, **kwargs: {})
    monkeypatch.setattr(
        scout_state,
        "calculate_headroom",
        lambda *args: {"openai-codex": {"has_headroom": True}},
    )
    return calls


def idle_config(*projects):
    config = config_for(*projects)
    config["routing"]["scout"]["idle"].update(
        enabled=True, idle_hours=1, max_per_day=10, lenses=["docs", "tests"]
    )
    return config


def worker_options(harness, config, **overrides):
    return {
        "watch": True,
        "scout_config": config,
        "spawn_scout": harness.spawn_scout,
        "wall_clock": harness.clock,
        **overrides,
    }


def idle_worker(harness, config, **overrides):
    worker, _ = make_supervisor(
        harness.ledger,
        harness.ledger.db_path.parent,
        harness,
        **worker_options(harness, config, **overrides),
    )
    return worker


def test_scout_idle_worker_observes_before_starting(tmp_path, harness, heads, cached_usage):
    project = str(tmp_path / "project")
    worker = idle_worker(harness, idle_config(Path(project)))

    assert worker._fill() == 0
    assert harness.scout_spawned == []
    assert harness.ledger.head_observation(project) == {"head": "head-1", "since": 100000.0}
    harness.now = 103601.0
    assert worker._fill() == 1
    assert [(s["lens"], s["idle"], s["request_id"]) for s in harness.scout_spawned] == [
        ("docs", True, None)
    ]
    assert harness.ledger.head_observation(project) == {"head": "head-1", "since": 100000.0}
    assert harness.ledger.idle_scout_marks() == [
        {
            "scout_id": harness.scout_spawned[0]["scout_id"],
            "project": project,
            "head": "head-1",
            "started_at": 103601.0,
        }
    ]
    assert cached_usage == [False]


def test_scout_idle_worker_marks_before_spawn_and_caps_the_pass(
    tmp_path, harness, heads, monkeypatch
):
    first, second = tmp_path / "a", tmp_path / "b"
    config = idle_config(second, first)
    config["routing"]["scout"]["idle"]["max_per_day"] = 1
    ledger = harness.ledger
    for project in (first, second):
        ledger.observe_head(str(project), "head-1", 96000.0)
    observed = []
    observe_head = ledger.observe_head

    def observe(project, head, now):
        observed.append((project, head, now))
        return observe_head(project, head, now)

    def spawn(project, output, scout_id, request_id, lens, *, idle):
        assert ledger.get_scout(scout_id) is None
        assert ledger.idle_scout_marks() == [
            {"scout_id": scout_id, "project": str(first), "head": "head-1", "started_at": 100000.0}
        ]
        return harness.spawn_scout(project, output, scout_id, request_id, lens, idle=idle)

    worker = idle_worker(harness, config, spawn_scout=spawn, max_parallel=2)
    monkeypatch.setattr(ledger, "observe_head", observe)
    assert worker._fill() == 1
    assert [s["project"] for s in harness.scout_spawned] == [str(first)]
    assert observed == [(str(first), "head-1", 100000.0), (str(second), "head-1", 100000.0)]


def test_scout_idle_worker_spawn_failure_releases_mark(tmp_path, harness, heads, capsys):
    repo = tmp_path / "project"
    project = str(repo)
    harness.ledger.observe_head(project, "head-1", 96000.0)

    def spawn(project, output, scout_id, request_id, lens, *, idle):
        raise RuntimeError("spawn failed")

    worker = idle_worker(harness, idle_config(repo), spawn_scout=spawn)
    assert worker._fill() == 0
    assert harness.ledger.idle_scout_marks() == []
    reports = harness.ledger.db_path.parent / "reports"
    assert events(capsys.readouterr().out) == [
        {
            "project": None,
            "progress_written": [
                str(reports / "overview-1970-01-01.html"),
                str(reports / "index.html"),
            ],
        },
        {
            "project_error": {
                "project": project,
                "stage": "scout",
                "error": "RuntimeError: spawn failed",
                "since": 100000.0,
                "retry_at": 100300.0,
            }
        },
    ]


@pytest.mark.parametrize(
    "blocker,observed",
    [
        ("disabled", False),
        ("allowlist", False),
        ("non-focus", False),
        ("scout-paused", False),
        ("outside-scope", False),
        ("draft cap", True),
        ("no headroom", True),
    ],
)
def test_scout_idle_worker_waits_or_filters(
    tmp_path, harness, heads, monkeypatch, blocker, observed
):
    repo, other = tmp_path / "project", tmp_path / "other"
    project = str(repo)
    config = idle_config(repo)
    scout = config["routing"]["scout"]
    scope = ProjectScope.of()
    if blocker == "disabled":
        scout["idle"]["enabled"] = False
    elif blocker == "allowlist":
        scout["idle"]["projects"] = {str(other): {}}
    elif blocker == "non-focus":
        scout["focus_projects"] = []
    elif blocker == "scout-paused":
        scout["paused_projects"] = [project]
    elif blocker == "outside-scope":
        scope = ProjectScope.of([other])
    elif blocker == "draft cap":
        scout["max_pending_drafts"] = 1
        task_id = harness.ledger.upsert_task(make_spec(repo), "")
        harness.ledger.set_task_status(task_id, "draft")
    else:
        monkeypatch.setattr(scout_state, "calculate_headroom", lambda *args: {})

    worker = idle_worker(harness, config, scope=scope)
    assert worker._fill() == 0
    assert harness.ledger.head_observation(project) == (
        {"head": "head-1", "since": 100000.0} if observed else None
    )
    if observed:
        harness.now = 104000.0
        assert worker._fill() == 0
    assert harness.scout_spawned == []


def test_scout_idle_worker_observation_error_is_project_local(
    tmp_path, harness, heads, monkeypatch
):
    first, second = tmp_path / "a", tmp_path / "b"
    harness.ledger.observe_head(str(second), "head-1", 96000.0)

    def read_head(repo):
        if repo == first:
            raise scout_state.ScoutError("HEAD missing")
        return "head-1"

    monkeypatch.setattr(supervisor, "head_commit", read_head)
    worker = idle_worker(harness, idle_config(first, second))
    assert worker._fill() == 1
    assert worker.errors[str(first)]["stage"] == "scout"
    assert worker.errors[str(first)]["error"] == "ScoutError: HEAD missing"
    assert harness.ledger.head_observation(str(first)) is None
    assert [s["project"] for s in harness.scout_spawned] == [str(second)]


def test_scout_idle_worker_observes_with_only_slot_taken_by_request(tmp_path, harness, heads):
    requested, idle = tmp_path / "requested", tmp_path / "idle"
    harness.ledger.request_scouts([str(requested)])
    harness.ledger.observe_head(str(idle), "head-1", 96000.0)
    worker = idle_worker(harness, idle_config(requested, idle), max_parallel=1)

    assert worker._fill() == 1
    assert harness.ledger.head_observation(str(requested)) == {"head": "head-1", "since": 100000.0}
    assert harness.ledger.head_observation(str(idle)) == {"head": "head-1", "since": 96000.0}
    assert [(s["project"], s["idle"]) for s in harness.scout_spawned] == [(str(requested), False)]
    assert harness.ledger.idle_scout_marks() == []
    heads[idle] = "head-2"
    assert worker._fill() == 0
    assert harness.ledger.head_observation(str(idle)) == {"head": "head-2", "since": 100000.0}


def test_scout_idle_worker_waits_for_a_direct_scout(tmp_path, harness, heads):
    repo = tmp_path / "project"
    project = str(repo)
    ledger = harness.ledger
    ledger.observe_head(project, "head-1", 96000.0)
    ledger.create_scout(
        {
            "id": "direct-scout",
            "project": project,
            "model": "p/m",
            "started_at": 99999.0,
            "report_path": "/report",
        }
    )
    worker = idle_worker(harness, idle_config(repo))

    assert worker._fill() == 0
    assert harness.scout_spawned == []
    assert ledger.idle_scout_marks() == []
    ledger.finish_scout(
        "direct-scout", outcome="failed", cost_usd=0, tokens_in=0, tokens_out=0, drafts_written=[]
    )
    assert worker._fill() == 1
    assert [(s["project"], s["lens"], s["idle"]) for s in harness.scout_spawned] == [
        (project, "docs", True)
    ]


def test_scout_idle_worker_starts_after_dead_direct_scout_is_closed(tmp_path, harness, heads):
    repo = tmp_path / "project"
    ledger = harness.ledger
    ledger.observe_head(str(repo), "head-1", 96000.0)
    dead, report = seed_scout(ledger, ledger.db_path.parent, repo, harness.now - 1)
    make_scout_lock(report)
    worker = idle_worker(harness, idle_config(repo))
    assert worker.children == []
    assert ledger.idle_scout_marks() == []

    assert worker._fill() == 1

    assert ledger.get_scout(dead)["outcome"] == "failed"
    (spawn,) = harness.scout_spawned
    assert spawn["scout_id"] != dead
    assert (spawn["project"], spawn["lens"], spawn["idle"], spawn["request_id"]) == (
        str(repo),
        "docs",
        True,
        None,
    )
    assert ledger.idle_scout_marks() == [
        {
            "scout_id": spawn["scout_id"],
            "project": str(repo),
            "head": "head-1",
            "started_at": harness.now,
        }
    ]


def test_scout_idle_worker_queue_pause_stops_observing(tmp_path, harness, heads):
    repo = tmp_path / "project"
    harness.ledger.pause_queue("paused for tests")
    worker = idle_worker(harness, idle_config(repo))

    assert worker._fill() == 0
    assert harness.ledger.head_observation(str(repo)) is None
    assert harness.scout_spawned == []


def test_scout_idle_worker_invalid_settings_report_once_and_serve_request(
    tmp_path, harness, capsys
):
    repo = tmp_path / "project"
    config = idle_config(repo)
    config["routing"]["scout"]["idle"] = True
    ledger = harness.ledger
    ledger.request_scouts([str(repo)])
    request_id = ledger.list_scout_requests()[0]["id"]
    data_dir = ledger.db_path.parent
    harness.hooks[12] = (data_dir / "worker.stop").touch

    result, _ = supervise(ledger, data_dir, harness, **worker_options(harness, config, poll_s=2.0))
    assert result.stopped
    assert [
        event["idle_scout_error"]
        for event in events(capsys.readouterr().out)
        if "idle_scout_error" in event
    ] == ["routing.scout.idle must be an object"]
    assert [(s["request_id"], s["idle"]) for s in harness.scout_spawned] == [(request_id, False)]
    assert ledger.get_scout(harness.scout_spawned[0]["scout_id"])["outcome"] == "succeeded"
    assert ledger.head_observation(str(repo)) is None


@pytest.mark.parametrize("recorded,retry_starts", [(False, 1), (True, 0)])
def test_scout_idle_worker_no_outcome_releases_only_unrecorded_window(
    tmp_path, harness, heads, recorded, retry_starts
):
    repo = tmp_path / "project"
    project = str(repo)
    ledger = harness.ledger
    ledger.observe_head(project, "head-1", 96000.0)
    alerts = []

    def spawn(project, output, scout_id, request_id, lens, *, idle):
        assert idle is True
        if recorded:
            ledger.create_scout(
                {
                    "id": scout_id,
                    "project": project,
                    "lens": lens,
                    "model": "p/m",
                    "started_at": harness.now,
                    "head_commit": "head-1",
                    "report_path": "/report",
                }
            )
        return FakeChild(harness, 1000, lambda: 1, project)

    worker = idle_worker(harness, idle_config(repo), spawn_scout=spawn, alert=alerts.append)
    assert worker._fill() == 1
    [mark] = ledger.idle_scout_marks()
    scout_id = mark["scout_id"]
    scout = ledger.get_scout(scout_id)
    assert (scout["outcome"] if scout else None) == ("running" if recorded else None)
    harness.now = 100005.0
    assert worker._reap() is True
    assert ledger.idle_scout_marks() == ([mark] if recorded else [])
    scout = ledger.get_scout(scout_id)
    assert (scout["outcome"], scout["error"]) == ("failed", "scout exited (1)")
    report = ledger.db_path.parent / "runs" / scout_id / "scout.md"
    assert "## Failure\n\nscout exited (1)\n" in report.read_text()
    assert worker.errors == {
        project: {
            "project": project,
            "stage": "scout",
            "error": "scout exited (1)",
            "since": 100005.0,
            "retry_at": 100305.0,
        }
    }
    assert alerts == ["project: scout exited (1)"]

    worker.spawn_scout = harness.spawn_scout
    assert worker._fill() == 0  # Still in project error backoff.
    harness.now = 100306.0
    assert worker._fill() == retry_starts
    assert [s["lens"] for s in harness.scout_spawned] == (["docs"] if retry_starts else [])


@pytest.mark.parametrize(
    "spawn_fails,expected_error",
    [(True, "RuntimeError: spawn failed"), (False, "scout exited (1)")],
)
def test_scout_idle_worker_retries_busy_marker_cleanup(
    tmp_path, harness, heads, monkeypatch, spawn_fails, expected_error
):
    repo = tmp_path / "project"
    ledger = harness.ledger
    ledger.observe_head(str(repo), "head-1", 96000.0)
    error = busy_error(tmp_path)
    assigned_ids = []
    clear_attempts = []
    alerts = []
    clear = ledger.clear_idle_scout

    def clear_when_unlocked(scout_id):
        clear_attempts.append((scout_id, harness.now))
        if len(clear_attempts) <= 2:
            raise error
        clear(scout_id)

    def spawn(project, output, scout_id, request_id, lens, *, idle):
        assigned_ids.append(scout_id)
        if spawn_fails:
            raise RuntimeError("spawn failed")
        return FakeChild(harness, 1000, lambda: 1, project)

    monkeypatch.setattr(ledger, "clear_idle_scout", clear_when_unlocked)
    data_dir = ledger.db_path.parent
    # The stop request coincides with the child exit in that case. The worker
    # must not drain while it still has a marker to clear.
    harness.hooks[5] = (data_dir / "worker.stop").touch
    result, _ = supervise(
        ledger,
        data_dir,
        harness,
        **worker_options(harness, idle_config(repo), spawn_scout=spawn, alert=alerts.append),
    )
    assert result.stopped
    assert ledger.idle_scout_marks() == []
    [scout_id] = assigned_ids
    expected_times = (
        [100000.0, 100001.0, 100002.0] if spawn_fails else [100005.0, 100006.0, 100007.0]
    )
    assert clear_attempts == [(scout_id, now) for now in expected_times]
    assert alerts == [f"project: {expected_error}"]
    scout = ledger.get_scout(scout_id)
    if spawn_fails:
        assert scout is None
    else:
        assert (scout["outcome"], scout["error"]) == ("failed", "scout exited (1)")


@pytest.mark.parametrize("failed,next_lens", [(False, "tests"), (True, "docs")])
def test_scout_idle_worker_window_and_rotation_after_reported_outcome(
    tmp_path, harness, heads, failed, next_lens
):
    repo = tmp_path / "project"
    project = str(repo)
    ledger = harness.ledger
    ledger.observe_head(project, "head-1", 96000.0)
    if failed:
        harness.scout_fail.add(project)
    alerts = []
    worker = idle_worker(harness, idle_config(repo), alert=alerts.append)

    assert worker._fill() == 1
    [mark] = ledger.idle_scout_marks()
    harness.now = 100005.0
    assert worker._reap() is True
    scout = ledger.get_scout(mark["scout_id"])
    assert (scout["outcome"], scout["ended_at"]) == ("failed" if failed else "succeeded", 100005.0)
    if failed:
        assert alerts == ["project: model failed"]
        assert worker.errors[project]["stage"] == "scout"
        assert worker.errors[project]["error"] == "model failed"

    harness.now = 100306.0
    assert worker._fill() == 0
    harness.now = 300000.0
    assert worker._fill() == 0  # The recorded window, not backoff, cooldown or the rolling cap.
    assert ledger.idle_scout_marks() == [mark]

    heads[repo] = "head-2"
    assert worker._fill() == 0
    assert ledger.head_observation(project) == {"head": "head-2", "since": 300000.0}
    harness.now = 303601.0
    assert worker._fill() == 1
    assert [s["lens"] for s in harness.scout_spawned] == ["docs", next_lens]
    if failed:
        harness.scout_fail.remove(project)
        harness.now += harness.duration
        assert worker._reap() is True
        assert alerts == [
            "project: model failed",
            "idle scout project (docs, 2 of first 3): 0 draft(s) — helmraiser drafts",
        ]


def test_scout_idle_worker_failed_first_scout_with_drafts_alerts_once(tmp_path, harness, heads):
    repo = tmp_path / "project"
    project = str(repo)
    harness.ledger.observe_head(project, "head-1", 96000.0)
    harness.scout_fail.add(project)
    harness.scout_drafts[project] = 1
    alerts = []
    worker = idle_worker(harness, idle_config(repo), alert=alerts.append)

    assert worker._fill() == 1
    harness.now += harness.duration
    assert worker._reap() is True
    [mark] = harness.ledger.idle_scout_marks()
    scout = harness.ledger.get_scout(mark["scout_id"])
    assert (scout["outcome"], scout["drafts_written"]) == ("failed", ["task-0"])
    assert alerts == ["project: model failed"]


def test_scout_idle_worker_notifications(tmp_path, harness):
    first, second = tmp_path / "first", tmp_path / "second"
    alerts = []
    worker = idle_worker(harness, idle_config(first, second), alert=alerts.append)
    for index, (repo, lens, drafts) in enumerate(
        [
            (first, "docs", 0),
            (second, "docs", 1),
            (first, "tests", 2),
            (first, "docs", 1),
            (first, "tests", 3),
        ]
    ):
        project = str(repo)
        harness.ledger.observe_head(project, f"head-{index}", harness.now - 4000)
        harness.scout_drafts[project] = drafts
        assert worker._start_scout(project, None, lens, idle=True) is True
        harness.now += harness.duration
        assert worker._reap() is True
        harness.now += 86400  # The notice counts all retained marks, not just today's.

    assert alerts == [
        "idle scout first (docs, 1 of first 3): 0 draft(s) — helmraiser drafts",
        "idle scout second (docs, 1 of first 3): 1 draft(s) — helmraiser drafts",
        "idle scout first (tests, 2 of first 3): 2 draft(s) — helmraiser drafts",
        "idle scout first (docs, 3 of first 3): 1 draft(s) — helmraiser drafts",
        "3 drafts for first — helmraiser drafts",
    ]


def test_scout_idle_worker_observation_only_publishes_status(tmp_path, harness, heads, monkeypatch):
    repo = tmp_path / "project"
    config = idle_config(repo)
    # An empty estimated 5h window reports the current time as its reset.
    config["subscriptions"]["estimated"] = {"default_monthly_limit_usd": 15}
    save_config(config)
    monkeypatch.setattr(status, "time", SimpleNamespace(time=harness.clock))
    monkeypatch.setattr(scout_state, "calculate_headroom", lambda *args: {})
    monkeypatch.setattr(supervisor, "read_record", lambda data_dir: pytest.fail("full publication"))
    worker = idle_worker(harness, config)
    path = harness.ledger.db_path.parent / "status.json"

    assert worker._fill() == 0
    assert harness.scout_spawned == []
    content = path.read_text()
    snapshot = json.loads(content)
    window = snapshot["usage"]["estimated"]["5h"]
    assert (window["source"], window["resets_at"]) == ("estimate", 100000.0)
    [row] = snapshot["scouts"]["idle"]["projects"]
    assert (row["idle_since"], row["wait_reason"]) == ("1970-01-02T03:46:40+00:00", "not idle")

    full_status = Mock(wraps=status.build_status)
    monkeypatch.setattr(status, "build_status", full_status)
    pinned = 100000_000_000_000
    os.utime(path, ns=(pinned, pinned))
    harness.now += 30
    assert worker._fill() == 0
    assert path.stat().st_mtime_ns == pinned
    assert path.read_text() == content
    full_status.assert_not_called()

    # Even with the same HEAD and no start, crossing the idle threshold is a change.
    harness.now = 103600.0
    assert worker._fill() == 0
    [row] = json.loads(path.read_text())["scouts"]["idle"]["projects"]
    assert (row["idle"], row["wait_reason"]) == (True, "no headroom")

    heads[repo] = "head-2"
    assert worker._fill() == 0
    [row] = json.loads(path.read_text())["scouts"]["idle"]["projects"]
    assert (row["idle_since"], row["wait_reason"]) == ("1970-01-02T04:46:40+00:00", "not idle")
