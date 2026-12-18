"""Idle maintenance stats over temporary ledgers and a fixed clock."""

from datetime import UTC, datetime

from helmraiser.loop import stats
from tests.ledger.test_db import make_spec, run_row
from tests.loop.test_stats import NOW, _review_verdict, build


def test_maintenance_stats_idle_buckets(ledger):
    hour = datetime(2026, 1, 5, 10, tzinfo=UTC).timestamp()
    now = hour + 5400
    project = "/focus/repo:with:colons"
    ledger.add_idle_seconds(project, hour + 5, 12.5)
    ledger.add_idle_seconds(project, hour + 10, 7.5)
    ledger.add_idle_seconds(project, hour + 3600, 30)
    ledger.add_idle_seconds("/other", hour + 20, 40)
    ledger.add_idle_seconds(project, hour + 7200, 100)
    with ledger._write() as conn:
        ledger._set_state(conn, "idleXseconds:20260105T10:/other", "100")

    assert ledger.idle_seconds(None, now=now) == {project: 50.0, "/other": 40.0}
    assert ledger.idle_seconds(hour + 1800, project, now=now) == {project: 50.0}
    assert ledger.idle_seconds(hour + 3600, project, now=now) == {project: 30.0}
    assert ledger.idle_seconds(None, "/unknown", now=now) == {}


def test_maintenance_stats_first_reviews(ledger, tmp_path):
    first, other = tmp_path / "first", tmp_path / "other"
    task = ledger.upsert_task(make_spec(first), "")
    ledger.create_run(run_row("reviewed", task, str(first)))
    ledger.create_run(run_row("not-reviewed", task, str(first)))
    ledger.append_event("reviewed", "pi", "message_end", {"verdict": "pass"}, stage="review")
    _review_verdict(ledger, "reviewed", "first-session", "concerns")
    _review_verdict(ledger, "reviewed", "second-session", "pass")
    with ledger._write() as conn:
        conn.execute("UPDATE run_events SET ts = 1 WHERE session_id = 'second-session'")
    task = ledger.upsert_task(make_spec(other), "")
    ledger.create_run(run_row("other-project", task, str(other)))
    _review_verdict(ledger, "other-project", "other-session", "uncertain")

    assert sorted(ledger.stats_first_reviews(), key=lambda row: row["run_id"]) == [
        {"run_id": "other-project", "verdict": "uncertain"},
        {"run_id": "reviewed", "verdict": "concerns"},
    ]
    assert ledger.stats_first_reviews(str(first)) == [{"run_id": "reviewed", "verdict": "concerns"}]


def _scout(ledger, sid, project, lens, started_at, *, idle=True, outcome="succeeded", cost=0.0):
    ledger.create_scout(
        {
            "id": sid,
            "project": str(project),
            "model": "fake",
            "lens": lens,
            "head_commit": "head",
            "started_at": started_at,
            "ended_at": None if outcome == "running" else started_at + 1,
            "outcome": outcome,
            "report_path": "unused",
            "drafts_written": [],
            "cost_usd": cost,
        }
    )
    if idle:
        ledger.mark_idle_scout(sid, str(project), "head", started_at)


def test_maintenance_stats_idle_funnel(ledger, tmp_path, monkeypatch):
    monkeypatch.setattr(stats, "head_commit", lambda p: "head")
    project = tmp_path / "repo"
    _scout(ledger, "idle-ok", project, "docs", NOW - 200, cost=2)
    _scout(ledger, "idle-failed", project, "docs", NOW - 100, outcome="failed", cost=1)
    _scout(ledger, "manual", project, "docs", NOW - 50, idle=False, cost=8)
    _scout(ledger, "idle-running", project, "tests", NOW - 10, outcome="running", cost=0.5)

    def draft(name, status="draft", drop_class=None, scout="idle-ok"):
        snapshot = f"---\nid: {name}\n"
        if drop_class is not None:
            snapshot += f"drop_class: {drop_class}\n"
        task = ledger.upsert_task(make_spec(project, name, status=status), snapshot + "---\nBody")
        ledger.create_scout_draft(task, scout, {})
        return task

    def run(rid, task, status, cost, started_at):
        ledger.create_run(
            {**run_row(rid, task, str(project), status), "cost_usd": cost, "started_at": started_at}
        )

    landed = draft("landed", "dropped", "wrong")
    # Both runs predate the window and have the same start; run ID breaks the tie.
    run("b-landed-retry", landed, "landed", 5, NOW - 90000)
    run("a-landed-first", landed, "failed", 3, NOW - 90000)
    _review_verdict(ledger, "a-landed-first", "first", "concerns")
    _review_verdict(ledger, "a-landed-first", "final", "pass")
    _review_verdict(ledger, "b-landed-retry", "retry", "pass")
    for classification in ("wrong", "unwanted", "duplicate", "unusable", None):
        draft(classification or "unclassified", "dropped", classification)
    draft("pending")
    draft("queued", "queued", scout="idle-failed")
    failed = draft("failed", "failed")
    run("no-verdict", failed, "failed", 2, NOW - 150)
    run("later-verdict", failed, "failed", 1, NOW - 100)
    _review_verdict(ledger, "later-verdict", "later", "pass")
    awaiting = draft("awaiting", "awaiting_approval")
    run("awaiting", awaiting, "awaiting_approval", 1, NOW - 140)
    _review_verdict(ledger, "awaiting", "review", "pass")
    draft("manual-queued", "queued", scout="manual")

    data = build(ledger, since="24h", project=str(project))
    assert data["maintenance"]["projects"] == [
        {
            "project": str(project),
            "idle_hours_available": 0.0,
            "idle_scouts": 3,
            "succeeded": 1,
            "failed": 1,
            "running": 1,
            "drafts_written": 10,
            "scout_cost_usd": 3.5,
        }
    ]
    docs, tests = data["maintenance"]["lenses"]
    assert docs == {
        "project": str(project),
        "lens": "docs",
        "idle_scouts": 2,
        "succeeded": 1,
        "failed": 1,
        "running": 0,
        "drafts_written": 10,
        "queued_ever": 4,
        "pending": 1,
        "queued": 2,
        "landed": 1,
        "dropped": 5,
        "failed_drafts": 1,
        "dropped_by_class": {
            "wrong": 1,
            "unwanted": 1,
            "duplicate": 1,
            "unusable": 1,
            "unclassified": 1,
        },
        "first_review": {"reviewed": 2, "passed": 1, "rate": 0.5},
        "scout_cost_usd": 3.0,
        "run_cost_usd": 12.0,
        "cost_per_landed_usd": 15.0,
    }
    assert tests["lens"] == "tests" and tests["running"] == 1
    assert tests["first_review"] == {"reviewed": 0, "passed": 0, "rate": None}
    assert tests["cost_per_landed_usd"] is None
    grid = next(row for row in data["scouts"] if row["lens"] == "docs")
    assert grid["scouts"] == 3
    assert grid["drafts_written"] == 11
    assert grid["queued"] == 3
    assert grid["cost_usd"] == 11.0
    assert grid["queued_unknown"] == 5
    assert "queued_ever" not in grid


def test_maintenance_stats_window_and_project(ledger, tmp_path, monkeypatch):
    monkeypatch.setattr(stats, "head_commit", lambda p: "head")
    focus, repo, seconds_only = (str(tmp_path / name) for name in ("focus", "repo", "seconds"))
    config = {"routing": {"scout": {"focus_projects": [focus]}}}
    now = NOW + 1800
    cutoff = now - 86400
    ledger.add_idle_seconds(repo, cutoff - 3600, 3600)
    ledger.add_idle_seconds(repo, cutoff - 60, 1800)  # Same UTC hour as the cutoff.
    ledger.add_idle_seconds(seconds_only, cutoff + 60, 1234)
    _scout(ledger, "old", repo, "docs", cutoff - 60)
    _scout(ledger, "new", repo, "tests", cutoff + 60)
    _scout(ledger, "manual", tmp_path / "manual", "tests", cutoff + 60, idle=False)
    ledger.mark_idle_scout("no-scout-row", str(tmp_path / "marked"), "head", cutoff + 60)

    def maintenance(since, project=None):
        return stats.build_stats(ledger, since, project, config=config, now=now)["maintenance"]

    day = maintenance("24h")
    assert [
        (p["project"], p["idle_hours_available"], p["idle_scouts"]) for p in day["projects"]
    ] == [
        (focus, 0.0, 0),
        (repo, 0.5, 1),
        (seconds_only, 0.34, 0),
    ]
    assert [(r["project"], r["lens"], r["idle_scouts"]) for r in day["lenses"]] == [
        (repo, "tests", 1)
    ]
    all_time = maintenance("all")
    assert [
        (p["project"], p["idle_hours_available"], p["idle_scouts"]) for p in all_time["projects"]
    ] == [
        (focus, 0.0, 0),
        (repo, 1.5, 2),
        (seconds_only, 0.34, 0),
    ]
    assert [(r["project"], r["lens"], r["idle_scouts"]) for r in all_time["lenses"]] == [
        (repo, "docs", 1),
        (repo, "tests", 1),
    ]
    assert maintenance("24h", repo) == {"projects": [day["projects"][1]], "lenses": day["lenses"]}
    assert maintenance("24h", seconds_only) == {"projects": [day["projects"][2]], "lenses": []}
    assert maintenance("all", str(tmp_path / "unknown")) == {"projects": [], "lenses": []}
