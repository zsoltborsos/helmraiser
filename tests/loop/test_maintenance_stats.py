"""Idle maintenance stats over temporary ledgers and a fixed clock."""

from datetime import UTC, datetime

from tests.ledger.test_db import make_spec, run_row
from tests.loop.test_stats import _review_verdict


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
