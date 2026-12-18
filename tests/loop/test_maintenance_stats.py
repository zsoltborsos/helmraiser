"""Idle maintenance stats over temporary ledgers and a fixed clock."""

from datetime import UTC, datetime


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
