"""Status projects the ledger's idle scout state without reading Git."""

import json
import re
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from helmraiser.cli import app, monitor
from helmraiser.config import save_config
from helmraiser.ledger.db import Ledger
from helmraiser.loop import scout_state
from helmraiser.loop.status import build_scout_status
from tests.cli.test_scout_requests import config_for
from tests.ledger.test_db import make_spec, run_row

NOW = 200000.0


@pytest.fixture(autouse=True)
def cached_usage(monkeypatch):
    def live_for(ledger, config, now, *, refresh):
        assert refresh is False
        return {}

    monkeypatch.setattr(scout_state.spend, "live_for", live_for)
    monkeypatch.setattr(scout_state.spend, "usage", lambda *args, **kwargs: {})
    monkeypatch.setattr(
        scout_state, "calculate_headroom", lambda *args: {"openai-codex": {"has_headroom": True}}
    )
    monkeypatch.setattr(scout_state, "head_commit", lambda repo: pytest.fail("status read Git"))


def idle_config(*projects):
    config = config_for(*projects)
    config["routing"]["scout"]["idle"].update(
        enabled=True, idle_hours=1, max_per_day=5, lenses=["docs", "tests"]
    )
    return config


def create_scout(ledger, project, scout_id, *, lens="docs", outcome="running", started_at=199900.0):
    ledger.create_scout(
        {
            "id": scout_id,
            "project": str(project),
            "lens": lens,
            "model": "p/m",
            "report_path": str(project / "report.md"),
            "head_commit": "head-1",
            "started_at": started_at,
            "ended_at": None if outcome == "running" else started_at + 1,
            "outcome": outcome,
        }
    )


def scout_child(project, scout_id="child"):
    return {
        "kind": "scout",
        "project": str(project),
        "lens": "tests",
        "scout_id": scout_id,
        "started_at": 199950.0,
    }


def test_scout_idle_worker_status_disabled_and_invalid(tmp_path):
    ledger = Ledger(tmp_path / "helmraiser.db")
    config = config_for(tmp_path)
    assert build_scout_status(ledger, config, NOW, {"children": None})["idle"] == {"enabled": False}
    config["routing"]["scout"]["idle"] = True
    assert build_scout_status(ledger, config, NOW, {})["idle"] == {
        "enabled": False,
        "error": "routing.scout.idle must be an object",
    }


def test_scout_idle_worker_status_enabled_order_filter_and_stability(tmp_path):
    ledger = Ledger(tmp_path / "helmraiser.db")
    first, second, paused, excluded, non_focus = (
        tmp_path / name for name in ("a", "b", "paused", "excluded", "non-focus")
    )
    config = idle_config(second, excluded, paused, first)
    config["routing"]["scout"]["paused_projects"] = [str(paused)]
    config["routing"]["scout"]["idle"].update(
        lenses=["tests", "docs"],
        projects={
            str(second): {},
            str(paused): {},
            str(first): {"idle_hours": 2},
            str(non_focus): {},
        },
    )
    ledger.observe_head(str(first), "head-1", 172800.0)
    ledger.mark_idle_scout("cutoff", str(excluded), "head-1", 113600.0)
    ledger.mark_idle_scout("inside", str(non_focus), "head-1", 114000.0)

    payload = build_scout_status(ledger, config, NOW, {})
    assert payload["idle"] == {
        "enabled": True,
        "idle_hours": 1.0,
        "max_per_day": 5,
        "started_24h": 1,
        "lenses": ["tests", "docs"],
        "projects": [
            {
                "project": str(first),
                "idle_hours": 2.0,
                "idle": True,
                "idle_since": "1970-01-03T00:00:00+00:00",
                "next_lens": "tests",
                "wait_reason": None,
            },
            {
                "project": str(second),
                "idle_hours": 1.0,
                "idle": False,
                "idle_since": None,
                "next_lens": None,
                "wait_reason": "not idle",
            },
        ],
    }
    assert payload == build_scout_status(ledger, config, NOW + 3, {})


@pytest.mark.parametrize(
    "case,reason,lens,idle",
    [
        ("ready", None, "docs", True),
        ("unobserved", "not idle", None, False),
        ("young", "not idle", "docs", False),
        ("window", "window used", "docs", True),
        ("daily", "daily cap", "docs", True),
        ("draft", "draft cap", "docs", True),
        ("lens-cap", "draft cap", None, True),
        ("cooldown", "cooldown", None, True),
        ("project-gap", "cooldown", None, True),
        ("headroom", "no headroom", "docs", True),
        ("pause", "queue paused", "docs", False),
        ("unobserved-pause", "queue paused", None, False),
        ("queued", "project busy", "docs", False),
        ("nonterminal", "project busy", "docs", False),
        ("scout-child", "project busy", "docs", True),
        ("scout-row", "project busy", "docs", True),
        ("slots", "slots busy", "docs", True),
        ("bad-setting", "blocked", "docs", True),
    ],
)
def test_scout_idle_worker_status_wait_reasons(tmp_path, monkeypatch, case, reason, lens, idle):
    repo, other = tmp_path / "project", tmp_path / "other"
    project = str(repo)
    ledger = Ledger(tmp_path / "helmraiser.db")
    config = idle_config(repo)
    scout = config["routing"]["scout"]
    worker = {}
    if not case.startswith("unobserved"):
        ledger.observe_head(project, "head-1", 199000.0 if case == "young" else 172800.0)
    # Eligible docs, but recent success on unchanged HEAD for tests. The picker
    # must pass recorded HEAD even if it could choose docs without this history.
    gap_start = NOW - 3600 - 1
    create_scout(
        ledger,
        repo,
        "history",
        lens="tests",
        outcome="succeeded",
        started_at=199900.0 if case == "project-gap" else gap_start,
    )
    if case == "window":
        ledger.mark_idle_scout("used", project, "head-1", 199950.0)
    elif case == "daily":
        scout["idle"]["max_per_day"] = 1
        ledger.mark_idle_scout("elsewhere", str(other), "head-1", 199950.0)
    elif case == "draft":
        scout["max_pending_drafts"] = 1
        ledger.upsert_task(make_spec(repo, status="draft"), "")
    elif case == "lens-cap":
        scout["max_pending_per_lens"] = 1
        create_scout(ledger, repo, "docs-failed", outcome="failed")
        task_id = ledger.upsert_task(make_spec(repo, status="draft"), "")
        ledger.create_scout_draft(task_id, "docs-failed", {})
    elif case == "cooldown":
        create_scout(ledger, repo, "docs-history", outcome="succeeded", started_at=gap_start)
    elif case == "headroom":
        monkeypatch.setattr(scout_state, "calculate_headroom", lambda *args: {})
    elif case in ("pause", "unobserved-pause"):
        ledger.pause_queue("paused for tests")
    elif case == "queued":
        ledger.upsert_task(make_spec(repo), "")
    elif case == "nonterminal":
        task_id = ledger.upsert_task(make_spec(repo, status="awaiting_approval"), "")
        ledger.create_run(run_row("pending", task_id, project, status="awaiting_approval"))
    elif case == "scout-child":
        worker = {"state": "running", "max_parallel_runs": 1, "children": [scout_child(repo)]}
    elif case == "scout-row":
        create_scout(ledger, repo, "running")
    elif case == "slots":
        worker = {"state": "running", "max_parallel_runs": 1, "children": [scout_child(other)]}
    elif case == "bad-setting":
        scout["max_pending_drafts"] = "invalid"

    [row] = build_scout_status(ledger, config, NOW, worker)["idle"]["projects"]
    assert (row["wait_reason"], row["next_lens"], row["idle"]) == (reason, lens, idle)


def test_scout_idle_worker_status_marks_running_and_recent_even_disabled(tmp_path):
    ledger = Ledger(tmp_path / "helmraiser.db")
    for scout_id, outcome, started_at in (
        ("ordinary-running", "running", 199900.0),
        ("idle-running", "running", 199930.0),
        ("idle-recent", "failed", 199800.0),
        ("ordinary-recent", "succeeded", 199700.0),
    ):
        create_scout(ledger, tmp_path, scout_id, outcome=outcome, started_at=started_at)
    for scout_id, started_at in (
        ("idle-running", 199930.0),
        ("idle-recent", 199800.0),
        ("child", 199950.0),
    ):
        ledger.mark_idle_scout(scout_id, str(tmp_path), "head-1", started_at)
    worker = {"children": [scout_child(tmp_path, "idle-running"), scout_child(tmp_path)]}
    payload = build_scout_status(ledger, config_for(), NOW, worker)
    assert payload["idle"] == {"enabled": False}
    assert [(row["scout_id"], row["idle"]) for row in payload["running"]] == [
        ("ordinary-running", False),
        ("idle-running", True),
        ("child", True),
    ]
    assert [(row["scout_id"], row["idle"]) for row in payload["recent"]] == [
        ("idle-recent", True),
        ("ordinary-recent", False),
    ]


def test_scout_idle_worker_human_status(tmp_path, monkeypatch):
    ready, waiting = tmp_path / "a-ready", tmp_path / "b-waiting"
    data_dir = tmp_path / "data"
    ledger = Ledger(data_dir / "helmraiser.db")
    ledger.observe_head(str(ready), "head-1", 172800.0)
    config = idle_config(waiting, ready)
    save_config(config)
    monkeypatch.setenv("COLUMNS", "120")
    monkeypatch.setattr(monitor, "time", SimpleNamespace(time=lambda: NOW))
    runner = CliRunner()
    args = ["status", "--data-dir", str(data_dir)]

    def idle_lines():
        result = runner.invoke(app, args, catch_exceptions=False)
        assert result.exit_code == 0, result.output
        output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
        return [line for line in output.splitlines() if line.startswith("Idle scout:")]

    assert idle_lines() == [
        f"Idle scout: {ready} ready (next lens docs)",
        f"Idle scout: {waiting} waiting (not idle)",
    ]
    snapshot = json.loads((data_dir / "status.json").read_text())
    machine = runner.invoke(app, [*args, "--json"], catch_exceptions=False)
    assert machine.exit_code == 0, machine.output
    assert json.loads(machine.output)["scouts"] == snapshot["scouts"]

    config["routing"]["scout"]["idle"]["enabled"] = False
    save_config(config)
    assert idle_lines() == []
