"""Dashboard contract over temporary ledgers; no agents or run files."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from helmraiser.cli import app
from helmraiser.ledger.db import Ledger
from helmraiser.loop import stats
from helmraiser.loop.prompts import REBASE_NOTE
from helmraiser.loop.reworks import coordinator_reworks, is_rebase_only
from helmraiser.loop.scout import (
    close_stale_reported,
    draft_acceptance_scope_hash,
    drop_draft,
    report_draft,
)
from helmraiser.loop.scout_lenses import LENSES
from helmraiser.loop.severe import approvals_over_severe
from helmraiser.task.loader import render_task
from tests.cli.test_status_report_log import seed_run
from tests.ledger.test_db import make_v11_ledger
from tests.loop.test_scout_triage import seed_draft, seed_scout
from tests.loop.test_scout_triage import verdict as triage_verdict

NOW = datetime(2026, 1, 5, 12, tzinfo=UTC).timestamp()


def build(ledger, **kwargs):
    return stats.build_stats(ledger, config={}, now=NOW, **kwargs)


@pytest.fixture
def experiment(ledger):
    return ledger.start_experiment("stats", {"A": {}, "B": {}}, quota_brake=0.8)


def _pick_pair(ledger, experiment, task_id, run_x, run_y, pick="X", decided_by="judged"):
    pair_id = ledger.create_pair(experiment, task_id, "A", "B")
    with ledger._write() as conn:
        conn.execute("UPDATE pairs SET run_x=?, run_y=? WHERE id=?", (run_x, run_y, pair_id))
    ledger.set_pair_pick(pair_id, pick, decided_by=decided_by)


def _iteration(ledger, run_id, cost):
    ledger.start_iteration(run_id, 1, "impl-session", "prov/impl")
    ledger.finish_iteration(
        run_id,
        1,
        agent_ok=True,
        commit_sha=None,
        verify_passed=True,
        verify_results=[],
        cost_usd=cost,
    )


def _review_message(ledger, run_id, session_id, cost, *, stage="review", event_type="message_end"):
    ledger.append_event(
        run_id,
        "pi",
        event_type,
        {"message": {"usage": {"cost": {"total": cost}}}},
        stage=stage,
        session_id=session_id,
    )


def _review_verdict(ledger, run_id, session_id, verdict="pass"):
    ledger.append_event(
        run_id,
        "helmraiser",
        "review_verdict",
        {"verdict": verdict},
        stage="review",
        session_id=session_id,
    )


def test_severe_note_history_uses_review_at_approval():
    def review(event_id, ts, findings):
        return {"id": event_id, "ts": ts, "payload": {"findings": findings}}

    def approval(approval_id, at, note=None, *, kind="merge", decision="approved"):
        return {
            "id": approval_id,
            "decided_at": at,
            "note": note,
            "kind": kind,
            "decision": decision,
        }

    reviews = [
        review(3, 30, []),
        review(2, 20, [{"severity": "severe"}, {"severity": "minor"}, "not a finding"]),
        review(1, 20, []),
    ]
    note = "  context\nreason  "
    approvals = [
        approval(4, 30),
        approval(3, 21, note),
        approval(2, 20, " \n\t"),
        approval(1, 19),
        approval(5, 25, kind="plan"),
        approval(6, 25, decision="rejected"),
    ]
    assert approvals_over_severe(approvals, reviews) == [
        {"approval_id": 2, "decided_at": 20, "severe": 1, "note": None},
        {"approval_id": 3, "decided_at": 21, "severe": 1, "note": note},
    ]


def test_empty(ledger):
    data = build(ledger)
    assert set(data) == {
        "window",
        "runs",
        "quality",
        "review",
        "severe_approvals",
        "reworks",
        "scope_requests",
        "remote_hosts",
        "failures",
        "cost",
        "estimates",
        "latency",
        "scouts",
        "triage",
        "maintenance",
        "weekly",
    }
    assert data["quality"]["first_time_right"] == {"count": 0, "rate": None}
    assert data["quality"]["rework_rate"] is None
    assert data["quality"]["scope_request_rate"] is None
    assert data["cost"]["per_landed_usd"] is None
    assert data["estimates"] == {
        "overall": {
            "runs": 0,
            "estimated_usd": 0.0,
            "cost_usd": 0.0,
            "cost_to_estimate": {"median": None, "p90": None},
            "over_estimate": 0,
        },
        "by_size": {},
        "by_source": {},
        "not_recorded": 0,
    }
    assert data["latency"]["active_minutes"] == {"median": None, "p90": None}
    assert data["triage"] == []
    assert len(data["weekly"]) == 2


def test_outcomes_cost_failures(ledger, make_task):
    task = make_task()
    for i, (status, reason) in enumerate(
        [
            ("landed", None),
            ("failed", "budget:iterations"),
            ("aborted", "rejected"),
            ("failed", "plain reason"),
            ("failed", ""),
            ("running", None),
            ("awaiting_approval", None),
        ]
    ):
        seed_run(
            ledger,
            task.task_id,
            str(i),
            status,
            started_at=NOW - 100 + i,
            failure_reason=reason,
            verdict="pass" if i == 0 else None,
        )
    ledger.start_iteration("0", 1, "session", "model")
    ledger.update_run("0", plan_cost_usd=9)
    ledger.record_approval("0", "merge", "rework")
    ledger.record_approval("1", "scope", "pending")
    data = build(ledger)
    assert data["runs"]["overall"] == {
        "landed": 1,
        "failed": 3,
        "aborted": 1,
        "active": 1,
        "awaiting_approval": 1,
        "pair_rejected": 0,
    }
    assert data["quality"] == {
        "first_time_right": {"count": 0, "rate": 0.0},
        "rework_rate": 1.0,
        "scope_request_rate": 0.143,
        "retried_tasks": 1,
        "review_verdicts": {"pass": 1, "concerns": 0, "uncertain": 0, "none": 6},
    }
    assert set(data["failures"]) == {"budget", "rejected", "plain reason", "unknown"}
    assert data["failures"]["budget"] == {"count": 1, "run_ids": ["1"]}
    assert data["cost"] == {
        "total_usd": 3.5,
        "plan_usd": 9,
        "implement_usd": 0,
        "review_usd": 0.0,
        "other_usd": 0,
        "per_landed_usd": 3.5,
        "pair_rejected_usd": 0.0,
    }
    assert build(ledger, project="/elsewhere")["runs"]["overall"]["landed"] == 0


@pytest.mark.parametrize(("pick", "decided_by"), [("X", "judged"), ("tie", "tie")])
def test_stats_breakdown_pair_rejections(
    ledger, make_task, experiment, monkeypatch, pick, decided_by
):
    task = make_task(task_id="picked").task_id
    seed_run(ledger, task, "winner", "landed", started_at=NOW - 100, verdict="pass")
    seed_run(
        ledger,
        task,
        "loser",
        "failed",
        started_at=NOW - 2 * 86400,
        failure_reason="rejected",
        cost=8,
        verdict="concerns",
    )
    _pick_pair(ledger, experiment, task, "winner", "loser", pick, decided_by)
    _iteration(ledger, "winner", 0.25)
    _iteration(ledger, "loser", 3)
    ledger.update_run("loser", plan_cost_usd=2)
    monkeypatch.setattr("helmraiser.ledger.db.time.time", lambda: NOW - 60)
    ledger.append_event("loser", "helmraiser", "scope_requested", {})
    ledger.append_event("loser", "helmraiser", "run_end", {"status": "awaiting_approval"})
    monkeypatch.setattr("helmraiser.ledger.db.time.time", lambda: NOW)
    ledger.record_approval("loser", "merge", "rework")
    ledger.record_approval("winner", "merge", "approve")

    failed_task = make_task(task_id="failure-pick").task_id
    seed_run(ledger, failed_task, "survivor", "awaiting_approval", started_at=NOW - 90)
    seed_run(
        ledger,
        failed_task,
        "budget",
        "failed",
        started_at=NOW - 120,
        failure_reason="budget:iterations",
    )
    _pick_pair(ledger, experiment, failed_task, "budget", "survivor", "Y", "failure")
    plain = make_task(task_id="unpaired").task_id
    seed_run(ledger, plain, "plain", "failed", started_at=NOW - 60, failure_reason="rejected")
    ledger.update_run("plain", project="/elsewhere")
    ledger.append_event("plain", "helmraiser", "scope_requested", {})

    data = build(ledger)
    counts = {
        "landed": 1,
        "failed": 2,
        "aborted": 0,
        "awaiting_approval": 1,
        "active": 0,
        "pair_rejected": 1,
    }
    assert data["runs"] == {
        "overall": counts,
        "by_project": [
            {
                "project": "/elsewhere",
                "landed": 0,
                "failed": 1,
                "aborted": 0,
                "awaiting_approval": 0,
                "active": 0,
                "pair_rejected": 0,
            },
            {"project": "/repo", **counts, "failed": 1},
        ],
    }
    assert data["failures"] == {
        "budget": {"count": 1, "run_ids": ["budget"]},
        "rejected": {"count": 1, "run_ids": ["plain"]},
    }
    assert data["quality"] == {
        "first_time_right": {"count": 1, "rate": 1.0},
        "rework_rate": 0.0,
        "scope_request_rate": 0.25,
        "retried_tasks": 1,
        "review_verdicts": {"pass": 1, "concerns": 0, "uncertain": 0, "none": 3},
    }
    assert data["latency"]["approval_wait_minutes"]["merge"] == {"median": None, "p90": None}
    assert data["cost"]["total_usd"] == 10
    assert data["cost"]["pair_rejected_usd"] == 8
    assert data["cost"]["plan_usd"] == 2
    assert data["cost"]["implement_usd"] == 3.25
    assert build(ledger, since="24h")["quality"]["first_time_right"] == {"count": 1, "rate": 1.0}
    assert [(w["failed"], w["pair_rejected"]) for w in data["weekly"]] == [(0, 1), (2, 0)]


def test_stats_breakdown_pair_draft_outcomes(ledger, make_task, experiment, tmp_project):
    project = str(tmp_project)
    ledger.create_scout(
        {
            "id": "scout",
            "project": project,
            "model": "fake",
            "started_at": NOW - 100,
            "report_path": "unused",
            "drafts_written": [],
        }
    )
    for status, winner_start, loser_start in [
        ("landed", NOW - 40, NOW - 50),
        ("awaiting_approval", NOW - 30, NOW - 20),
    ]:
        task = make_task(task_id=status).task_id
        ledger.create_scout_draft(task, "scout", {})
        winner = seed_run(ledger, task, f"won-{status}", status, started_at=winner_start)
        loser = seed_run(
            ledger,
            task,
            f"lost-{status}",
            "failed",
            started_at=loser_start,
            failure_reason="rejected",
        )
        for run_id in (winner, loser):
            ledger.update_run(run_id, project=project)
        _pick_pair(ledger, experiment, task, winner, loser)
    data = build(ledger, project=project)
    row = next(r for r in data["scouts"] if r["lens"] == "state")
    assert row["landed"] == row["queued"] == 1
    assert row["failed_drafts"] == 0
    assert data["runs"]["overall"]["pair_rejected"] == 2


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"note": "Fix the findings"}, False),
        ({"rebase": True, "mechanical": True}, True),
        ({"rebase": True, "note": "Fix the findings"}, False),
        ({"rebase": True, "note": REBASE_NOTE}, True),
        ({"note": REBASE_NOTE}, False),
        ({"mechanical": True}, False),
    ],
)
def test_stats_breakdown_is_rebase_only(payload, expected):
    assert is_rebase_only(payload) is expected


def test_stats_sections_reworks(ledger, make_task, experiment):
    task = make_task().task_id
    rebase = {"rebase": True, "mechanical": True}
    feedback = {"note": "Fix the findings"}
    for count, payloads in enumerate(
        [
            [rebase, {"rebase": True, "note": REBASE_NOTE}],
            [{"rebase": True, **feedback}],
            [feedback] * 2,
            [feedback] * 3,
            [feedback] * 4,
        ]
    ):
        run = seed_run(ledger, task, str(count), "landed", started_at=NOW - 100, cost=count + 1)
        for payload in payloads:
            ledger.append_event(run, "helmraiser", "rework_requested", payload)
        assert coordinator_reworks(iter(payloads)) == count

    rejected = seed_run(
        ledger,
        task,
        "rejected",
        "failed",
        started_at=NOW - 100,
        cost=100,
        failure_reason="rejected",
    )
    _pick_pair(ledger, experiment, task, "0", rejected)
    for payload in (rebase, feedback):
        ledger.append_event(rejected, "helmraiser", "rework_requested", payload)

    assert build(ledger)["reworks"] == {
        "by_count": {
            "0": {"runs": 1, "cost_usd": 1},
            "1": {"runs": 1, "cost_usd": 2},
            "2": {"runs": 1, "cost_usd": 3},
            "3+": {"runs": 2, "cost_usd": 9},
        },
        "rebase_only": {"runs": 1, "requests": 2},
        "tripwire": {"threshold": 2, "runs": 3},
    }


def test_stats_sections_reworks_empty(ledger):
    assert build(ledger)["reworks"] == {
        "by_count": {k: {"runs": 0, "cost_usd": 0.0} for k in ("0", "1", "2", "3+")},
        "rebase_only": {"runs": 0, "requests": 0},
        "tripwire": {"threshold": 2, "runs": 0},
    }


def test_stats_severe_note_counts(ledger, make_task, experiment, monkeypatch):
    task = make_task().task_id
    noted = seed_run(ledger, task, "noted", "landed", started_at=NOW - 100)
    blank = seed_run(ledger, task, "blank", "landed", started_at=NOW - 100)
    cleared = seed_run(ledger, task, "cleared", "landed", started_at=NOW - 100)
    rejected = seed_run(
        ledger, task, "rejected", "failed", started_at=NOW - 100, failure_reason="rejected"
    )
    old = seed_run(ledger, task, "old", "landed", started_at=NOW - 8 * 86400)
    _pick_pair(ledger, experiment, task, noted, rejected)
    monkeypatch.setattr("helmraiser.ledger.db.time.time", lambda: NOW - 80)
    for rid in (noted, blank, cleared, rejected, old):
        ledger.append_event(
            rid,
            "helmraiser",
            "review_verdict",
            {"verdict": "concerns", "findings": [{"severity": "severe"}]},
        )
    monkeypatch.setattr("helmraiser.ledger.db.time.time", lambda: NOW - 70)
    _review_verdict(ledger, cleared, "clean-review")
    # These decisions are all within the window, but eligibility is by run start.
    monkeypatch.setattr("helmraiser.ledger.db.time.time", lambda: NOW - 60)
    for rid, note in (
        (noted, None),
        (noted, "Reason"),
        (blank, " \t\n"),
        (cleared, None),
        (rejected, "Rejected arm"),
        (old, "Older run"),
    ):
        ledger.record_approval(rid, "merge", "approved", note)

    data = build(ledger)
    assert data["severe_approvals"] == {"approvals": 3, "with_note": 1, "without_note": 2}
    lines = stats.render_stats(data).splitlines()
    index = lines.index("Severe approvals: total=3, with note=1, without note=2")
    assert next(i for i, line in enumerate(lines) if line.startswith("Review:")) < index
    assert lines[index + 1].startswith("Reworks:")
    assert build(ledger, since="all")["severe_approvals"] == {
        "approvals": 4,
        "with_note": 2,
        "without_note": 2,
    }


def test_stats_severe_note_empty(ledger):
    data = build(ledger)
    assert data["severe_approvals"] == {"approvals": 0, "with_note": 0, "without_note": 0}
    assert (
        "Severe approvals: total=0, with note=0, without note=0"
        in stats.render_stats(data).splitlines()
    )


def test_stats_sections_scope_requests(ledger, make_task, experiment, monkeypatch):
    task = make_task().task_id
    run = seed_run(ledger, task, "run", "landed", started_at=NOW - 100)
    # Insert in a different order from the timestamps. Only IDs determine the matching.
    for offset, stage, decision in (
        (20, "plan", "approved"),
        (40, "implement", "declined"),
        (30, "implement", None),
    ):
        monkeypatch.setattr("helmraiser.ledger.db.time.time", lambda offset=offset: NOW - offset)
        ledger.append_event(run, "helmraiser", "scope_requested", {}, stage=stage)
        if decision is not None:
            ledger.record_approval(run, "scope", decision)
        if stage == "plan":
            ledger.record_approval(run, "merge", "approved")

    for i, (stage, decision) in enumerate(
        [("implement", "pending"), ("plan", "rejected"), ("plan", "rework"), (None, "approved")]
    ):
        other = seed_run(ledger, task, str(i), "awaiting_approval", started_at=NOW - 100)
        ledger.append_event(other, "helmraiser", "scope_requested", {}, stage=stage)
        ledger.record_approval(other, "scope", decision)
    ledger.record_approval(other, "scope", "declined")  # No matching request.

    rejected = seed_run(
        ledger, task, "rejected", "failed", started_at=NOW - 100, failure_reason="rejected"
    )
    _pick_pair(ledger, experiment, task, run, rejected)
    ledger.append_event(rejected, "helmraiser", "scope_requested", {}, stage="implement")
    ledger.record_approval(rejected, "scope", "approved")

    assert build(ledger)["scope_requests"] == {
        "total": 7,
        "by_stage": {
            "plan": {
                "requests": 3,
                "approved": 1,
                "declined": 0,
                "rejected": 1,
                "pending": 0,
                "unknown": 1,
            },
            "implement": {
                "requests": 3,
                "approved": 0,
                "declined": 1,
                "rejected": 0,
                "pending": 1,
                "unknown": 1,
            },
            "unknown": {
                "requests": 1,
                "approved": 1,
                "declined": 0,
                "rejected": 0,
                "pending": 0,
                "unknown": 0,
            },
        },
    }


def test_stats_sections_scope_requests_empty(ledger):
    zeros = dict.fromkeys(("requests", "approved", "declined", "rejected", "pending", "unknown"), 0)
    assert build(ledger)["scope_requests"] == {
        "total": 0,
        "by_stage": {"plan": zeros, "implement": zeros},
    }


def test_stats_sections_remote_hosts(ledger, make_task, experiment, monkeypatch):
    task = make_task().task_id
    winner = seed_run(ledger, task, "winner", "landed", started_at=NOW - 100)
    rejected = seed_run(
        ledger, task, "rejected", "failed", started_at=NOW - 100, failure_reason="rejected"
    )
    _pick_pair(ledger, experiment, task, winner, rejected)
    old = seed_run(ledger, task, "old", "landed", started_at=NOW - 8 * 86400)
    for run, host, kind, start, end in (
        (winner, "zeta", "verify", -50, -40),
        (rejected, "zeta", "evidence", -46, -38),
        (winner, "alpha", "verify", -50, -42),
        (winner, "alpha", "verify", -42, -38),
        (winner, "zeta", "other", -34, -28),
        (old, "excluded", "verify", -34, -28),
    ):
        monkeypatch.setattr("helmraiser.ledger.db.time.time", lambda end=end: NOW + end)
        ledger.append_event(
            run, "helmraiser", "host_batch", {"host": host, "kind": kind, "seconds": end - start}
        )
    for host, kind, reason in (
        ("zeta", "verify", " unreachable: SSH exit 255"),
        ("alpha", "evidence", "unreachable: timeout"),
        (None, "verify", " no free slot "),
        ("beta", "other", ": detail"),
    ):
        ledger.append_event(
            winner, "helmraiser", "host_fallback", {"host": host, "kind": kind, "reason": reason}
        )
    for host in ("zeta", "zeta", "gamma"):
        ledger.append_event(
            winner, "helmraiser", "host_drop_failed", {"host": host, "reason": "busy"}
        )

    assert build(ledger)["remote_hosts"] == {
        "batches": {"remote": 5, "fallback_local": 4},
        "by_kind": {
            "verify": {
                "remote": 3,
                "fallback_local": 2,
                "seconds": {"median": 8, "p90": pytest.approx(9.6)},
            },
            "evidence": {"remote": 1, "fallback_local": 1, "seconds": {"median": 8, "p90": 8}},
        },
        "by_host": [
            {
                "host": host,
                "batches": batches,
                "seconds_total": seconds,
                "peak_busy_slots": peak,
                "drop_failures": drops,
            }
            for host, batches, seconds, peak, drops in (
                ("alpha", 2, 12, 1, 0),
                ("beta", 0, 0, 0, 0),
                ("gamma", 0, 0, 0, 1),
                ("zeta", 3, 24, 2, 2),
            )
        ],
        "peak_busy_slots": 2,
        "fallbacks": {
            "total": 4,
            "by_reason": {"unreachable": 2, "no free slot": 1, "unknown": 1},
        },
        "drop_failures": 3,
    }


def test_stats_sections_remote_hosts_empty(ledger):
    assert build(ledger)["remote_hosts"] == {
        "batches": {"remote": 0, "fallback_local": 0},
        "by_kind": {
            kind: {"remote": 0, "fallback_local": 0, "seconds": {"median": None, "p90": None}}
            for kind in ("verify", "evidence")
        },
        "by_host": [],
        "peak_busy_slots": 0,
        "fallbacks": {"total": 0, "by_reason": {}},
        "drop_failures": 0,
    }


def test_stats_breakdown_without_experiment_tables(tmp_path):
    db_path = tmp_path / "helmraiser.db"
    make_v11_ledger(db_path)
    with Ledger(db_path, read_only=True) as ledger:
        data = build(ledger, since="all")
        assert ledger.schema_version == 11
    assert data["runs"]["overall"]["awaiting_approval"] == 1
    assert data["runs"]["overall"]["pair_rejected"] == 0
    assert data["triage"] == []


@pytest.mark.parametrize("exclusion", [None, "iterations", "rework", "scope", "event", "earlier"])
def test_first_time_right(ledger, make_task, exclusion):
    task = make_task()
    if exclusion == "earlier":
        seed_run(ledger, task.task_id, "old", "failed", started_at=NOW - 86400 * 20)
    seed_run(ledger, task.task_id, "run", "landed", started_at=NOW - 10)
    ledger.start_iteration("run", 1, "s", "m")
    if exclusion == "iterations":
        ledger.start_iteration("run", 2, "s2", "m")
    if exclusion in {"rework", "scope"}:
        ledger.record_approval(
            "run",
            "merge" if exclusion == "rework" else "scope",
            "rework" if exclusion == "rework" else "pending",
        )
    if exclusion == "event":
        ledger.append_event("run", "helmraiser", "scope_requested", {})
    assert build(ledger)["quality"]["first_time_right"]["count"] == (1 if exclusion is None else 0)


def test_latency_two_waits(ledger, make_task, monkeypatch):
    task = make_task()
    seed_run(ledger, task.task_id, "run", "landed", started_at=NOW - 1000)
    for ts, kind, active, minutes in [(NOW - 900, "plan", 2, 2), (NOW - 600, "merge", 8, 4)]:
        monkeypatch.setattr("helmraiser.ledger.db.time.time", lambda ts=ts: ts)
        ledger.append_event(
            "run",
            "helmraiser",
            "run_end",
            {"status": "awaiting_approval", "active_minutes": active},
        )
        ledger.record_approval("run", kind, "pending")
        monkeypatch.setattr(
            "helmraiser.ledger.db.time.time", lambda ts=ts, minutes=minutes: ts + minutes * 60
        )
        ledger.record_approval("run", kind, "approve")
    latency = build(ledger)["latency"]
    assert latency["active_minutes"] == {"median": 10, "p90": 10}
    assert latency["approval_wait_minutes"]["plan"] == {"median": 2, "p90": 2}
    assert latency["approval_wait_minutes"]["merge"] == {"median": 4, "p90": 4}
    assert stats._distribution([1, 3, 9]) == {"median": 3, "p90": 7.800000000000001}


def test_hash_normalization():
    original = (
        "---\npaths: [src/a]\nverify: [{run: test x}]\nbudget: {max_cost_usd: 2}\n---\n Body\n"
    )
    queued = original.replace(
        "paths: [src/a]",
        "paths: [src/a, tests/a]\nintake: {related_tests_added: [tests/a]}\nstatus: queued\norigin: scout",
    )
    assert draft_acceptance_scope_hash(original) == draft_acceptance_scope_hash(
        queued.replace("\n", "\r\n")
    )
    assert draft_acceptance_scope_hash(original) != draft_acceptance_scope_hash(
        original.replace("test x", "test y")
    )
    with pytest.raises(ValueError):
        draft_acceptance_scope_hash("---\n[invalid\n---\n")


def test_co_change_paths_do_not_change_draft_hash():
    original = "---\npaths: [src/a]\nverify: [{run: test x}]\n---\n Body\n"
    queued = original.replace(
        "paths: [src/a]",
        'paths: [src/a, tests/a, "docs/*.md", tests/test_pin.py]\n'
        'intake: {related_tests_added: [tests/a], co_change_added: ["docs/*.md", tests/test_pin.py]}',
    )
    assert draft_acceptance_scope_hash(original) == draft_acceptance_scope_hash(queued)
    revised = queued.replace(
        '"docs/*.md", tests/test_pin.py]\n', '"docs/*.md", tests/test_pin.py, docs/new.md]\n'
    )
    assert draft_acceptance_scope_hash(original) != draft_acceptance_scope_hash(revised)


def test_grid_and_unavailable(ledger, tmp_path, monkeypatch):
    monkeypatch.setattr(stats, "head_commit", lambda p: "head")
    config = {"routing": {"scout": {"focus_projects": [str(tmp_path)]}}}
    data = stats.build_stats(ledger, config=config, now=NOW)
    assert len(data["scouts"]) == len(LENSES)
    assert [r["lens"] for r in data["scouts"]] == [
        "state",
        "docs",
        "tests",
        "guardrails",
        "cleanup",
        "housekeeping",
        "findings",
    ]
    assert all(
        r["in_focus"]
        and r["scouts"] == r["succeeded"] == r["failed"] == r["running"] == 0
        and r["drafts_written"] == 0
        and r["last_scout_ok"] is None
        and r["next_eligible_at"] is None
        and r["dropped_by_class"]
        == {
            "wrong": 0,
            "unwanted": 0,
            "duplicate": 0,
            "unusable": 0,
            "unclassified": 0,
        }
        for r in data["scouts"]
    )

    def unavailable(p):
        raise OSError("missing repository")

    monkeypatch.setattr(stats, "head_commit", unavailable)
    assert all(
        r["scheduling_error"] for r in stats.build_stats(ledger, config=config, now=NOW)["scouts"]
    )


@pytest.mark.parametrize("hash_kind", ["unchanged", "changed", "unknown"])
@pytest.mark.parametrize("transition", ["dequeue", "draft_status"])
def test_draft_queue_then_dequeue_without_run(
    ledger, make_task, tmp_project, monkeypatch, hash_kind, transition
):
    monkeypatch.setattr(stats, "head_commit", lambda p: "head")
    task = make_task()
    snapshot = "---\npaths: [src/a]\n---\nBody"
    ledger.set_task_snapshot(task.task_id, snapshot)
    ledger.create_scout(
        {
            "id": "scout",
            "project": str(tmp_project),
            "model": "fake",
            "started_at": NOW - 100,
            "report_path": "unused",
            "drafts_written": [task.task_id],
        }
    )
    baseline = (
        None
        if hash_kind == "unknown"
        else draft_acceptance_scope_hash(
            snapshot if hash_kind == "unchanged" else snapshot + " edited"
        )
    )
    ledger.create_scout_draft(task.task_id, "scout", {}, acceptance_scope_sha256=baseline)

    def cohort():
        return next(r for r in build(ledger)["scouts"] if r["lens"] == "state")

    row = cohort()
    assert row["queued"] == 1 and row["pending"] == 0
    assert {k: row["queued_" + k] for k in ("unchanged", "changed", "unknown")} == {
        k: int(k == hash_kind) for k in ("unchanged", "changed", "unknown")
    }
    if transition == "dequeue":
        assert ledger.dequeue_task(task.task_id)
    else:
        # A stale queued_at must not classify a nonqueued task as ever-queued.
        assert ledger.set_task_status(task.task_id, "draft")
        assert ledger.get_task(task.task_id)["queued_at"] is not None
    assert ledger.list_runs(task_id=task.task_id) == []
    row = cohort()
    assert row["pending"] == 1 and row["queued"] == 0
    assert all(row["queued_" + k] == 0 for k in ("unchanged", "changed", "unknown"))
    # A run retains cohort membership even when the task is no longer queued.
    seed_run(ledger, task.task_id, "run", "failed", started_at=NOW - 50)
    row = cohort()
    assert row["failed_drafts"] == 1 and row["pending"] == 0
    assert row["queued_" + hash_kind] == 1


def test_stats_breakdown_review_cost(ledger, make_task):
    task = make_task().task_id
    for rid, started_at, cost in [
        ("current", NOW - 10, 12),
        ("old", NOW - 86400 - 1, 3),
        ("other-project", NOW - 10, 0.5),
        ("future", NOW + 1, 4),
    ]:
        seed_run(ledger, task, rid, "landed", started_at=started_at, cost=cost)
    ledger.update_run("current", plan_cost_usd=2)
    _iteration(ledger, "current", 3)
    ledger.update_run("other-project", project="/other")
    _review_message(ledger, "current", "s", 0.50)
    _review_message(ledger, "current", "s", 0.75)
    _review_message(ledger, "current", "s", 10, stage="implement")
    _review_message(ledger, "current", "s", 20, event_type="message")
    _review_message(ledger, "old", "s", 2)
    _review_message(ledger, "other-project", "s", 1)
    _review_message(ledger, "future", "s", 3)

    cost = build(ledger, since="24h", project="/repo")["cost"]
    assert cost == {
        "total_usd": 12,
        "plan_usd": 2,
        "implement_usd": 3,
        "review_usd": 1.25,
        "other_usd": 5.75,
        "per_landed_usd": 12,
        "pair_rejected_usd": 0.0,
    }
    assert build(ledger, since="24h")["cost"]["review_usd"] == 2.25
    assert build(ledger, since="all", project="/repo")["cost"]["review_usd"] == 3.25
    assert build(ledger, since="24h", project="/other")["cost"]["other_usd"] == 0


@pytest.mark.parametrize(
    ("first_review", "between", "expected"),
    [
        (True, None, {"first": (1, 0.5)}),
        (True, [("review_feedback", {})], {"first": (1, 0.5), "feedback": (1, 0.75)}),
        (
            True,
            [("rework_requested", {"note": "Fix findings"})],
            {"first": (1, 0.5), "rework": (1, 0.75)},
        ),
        (
            True,
            [("rework_requested", {"rebase": True, "mechanical": True})],
            {"first": (1, 0.5), "rebase": (1, 0.75)},
        ),
        (
            True,
            [("rework_requested", {"rebase": True, "note": "Fix findings"})],
            {"first": (1, 0.5), "rework": (1, 0.75)},
        ),
        (
            True,
            [("rework_requested", {"rebase": True, "note": REBASE_NOTE})],
            {"first": (1, 0.5), "rebase": (1, 0.75)},
        ),
        (
            True,
            [
                ("review_feedback", {}),
                ("review_round_abandoned", {}),
                ("rework_requested", {"note": "Fix findings"}),
            ],
            {"first": (1, 0.5), "rework": (1, 0.75)},
        ),
        (True, [], {"first": (1, 0.5), "other": (1, 0.75)}),
        (True, [("escalated", {"reason": "review"})], {"first": (1, 0.5), "feedback": (1, 0.75)}),
        (
            True,
            [("review_feedback", {}), ("review_round_abandoned", {})],
            {"first": (1, 0.5), "other": (1, 0.75)},
        ),
        (True, [("escalated", {"reason": "verify"})], {"first": (1, 0.5), "other": (1, 0.75)}),
        (
            False,
            [("rework_requested", {"note": "Fix findings"}), ("review_round_abandoned", {})],
            {"rework": (1, 0.75)},
        ),
    ],
    ids=[
        "first",
        "feedback",
        "rework",
        "mechanical",
        "rebase-with-note",
        "legacy-rebase",
        "abandoned-then-rework",
        "rerun",
        "review-escalation",
        "abandoned",
        "verify-escalation",
        "rework-before-first",
    ],
)
def test_stats_breakdown_review_triggers(
    ledger, make_task, monkeypatch, first_review, between, expected
):
    seed_run(ledger, make_task().task_id, "run", "landed", started_at=NOW - 100)
    # Neither cost event is adjacent to its verdict, and the triggers can occur in implementation.
    if between is not None:
        _review_message(ledger, "run", "s2", 0.75)
    if first_review:
        _review_message(ledger, "run", "s1", 0.50)
        monkeypatch.setattr("helmraiser.ledger.db.time.time", lambda: NOW - 10)
        _review_verdict(ledger, "run", "s1", "concerns")
    if between is not None:
        monkeypatch.setattr("helmraiser.ledger.db.time.time", lambda: NOW - 20)
        for kind, payload in between:
            ledger.append_event("run", "helmraiser", kind, payload, stage="implement")
        _review_verdict(ledger, "run", "s2")
    review = build(ledger)["review"]
    triggers = {
        k: {"sessions": 0, "cost_usd": 0.0}
        for k in ("first", "feedback", "rework", "rebase", "other")
    }
    triggers.update({k: {"sessions": n, "cost_usd": cost} for k, (n, cost) in expected.items()})
    assert review["by_trigger"] == triggers
    assert review["first_pass"]["count"] == (0 if first_review else 1)


def test_stats_breakdown_review_unmatched_cost(ledger, make_task):
    task = make_task().task_id
    for rid in ("first", "reworked", "unreviewed"):
        seed_run(ledger, task, rid, "landed", started_at=NOW - 10)
    _review_message(ledger, "first", "shared", 1)
    _review_message(ledger, "reworked", "shared", 2)
    _review_message(ledger, "first", "unmatched", 3)
    _review_message(ledger, "first", None, 4)
    _review_message(ledger, "unreviewed", "shared", 5)
    _review_verdict(ledger, "first", "shared")
    ledger.append_event("first", "helmraiser", "review_feedback", {})
    _review_verdict(ledger, "first", None)
    ledger.append_event("reworked", "helmraiser", "rework_requested", {"note": "Fix findings"})
    _review_verdict(ledger, "reworked", "shared")

    data = build(ledger)
    assert data["review"]["runs_reviewed"] == 2
    assert data["review"]["by_trigger"] == {
        "first": {"sessions": 1, "cost_usd": 1.0},
        "feedback": {"sessions": 1, "cost_usd": 0.0},
        "rework": {"sessions": 1, "cost_usd": 2.0},
        "rebase": {"sessions": 0, "cost_usd": 0.0},
        "other": {"sessions": 0, "cost_usd": 12.0},
    }
    assert data["cost"]["review_usd"] == 15


def test_stats_breakdown_review_rounds_and_first_pass(ledger, make_task, monkeypatch):
    empty = build(ledger)["review"]
    assert empty["runs_reviewed"] == 0
    assert empty["rounds"] == {"mean": None, "distribution": {"1": 0, "2": 0, "3": 0, "4+": 0}}
    assert empty["first_pass"] == {"count": 0, "rate": None, "by_project": [], "by_model": []}

    task = make_task().task_id
    for rid, n, verdict, project, model in [
        ("one", 1, "pass", "/z", "m/z"),
        ("two", 2, "concerns", "/a", "m/a"),
        ("three", 3, "uncertain", "/z", "m/a"),
        ("five", 5, "pass", "/a", "m/a"),
        ("none", 0, None, "/unreviewed", "m/unreviewed"),
    ]:
        seed_run(ledger, task, rid, "landed", started_at=NOW - 10)
        ledger.update_run(rid, project=project, model_review=model)
        for i in range(n):
            _review_verdict(ledger, rid, str(i), verdict if i == 0 else "pass")

    list_runs = ledger.list_runs

    def with_null_model(**kwargs):
        rows = list_runs(**kwargs)
        for row in rows:
            if row["run_id"] == "three":
                row["model_review"] = None  # The current ledger schema requires a model.
        return rows

    monkeypatch.setattr(ledger, "list_runs", with_null_model)
    review = build(ledger)["review"]
    assert review["runs_reviewed"] == 4
    assert review["rounds"] == {"mean": 2.75, "distribution": {"1": 1, "2": 1, "3": 1, "4+": 1}}
    assert review["first_pass"] == {
        "count": 2,
        "rate": 0.5,
        "by_project": [
            {"project": "/a", "reviewed": 2, "passed": 1, "rate": 0.5},
            {"project": "/z", "reviewed": 2, "passed": 1, "rate": 0.5},
        ],
        "by_model": [
            {"model": "m/a", "reviewed": 2, "passed": 1, "rate": 0.5},
            {"model": "m/z", "reviewed": 1, "passed": 1, "rate": 1.0},
            {"model": "unknown", "reviewed": 1, "passed": 0, "rate": 0.0},
        ],
    }


def test_bulk_query_count(ledger, make_task, experiment):
    task = make_task()
    conn = ledger._get_conn()

    def populate(start, stop):
        for i in range(start, stop):
            seed_run(ledger, task.task_id, str(i), "landed", started_at=NOW - 100)
            _review_message(ledger, str(i), "s", 0.25)
            _review_verdict(ledger, str(i), "s")
        ledger.append_event(
            str(start),
            "helmraiser",
            "host_batch",
            {"host": "alpha", "kind": "verify", "seconds": 5},
        )
        ledger.append_event(str(start), "helmraiser", "host_setup_failed", {"host": "ignored"})
        with ledger._write() as db:
            db.executemany(
                "INSERT INTO run_events(run_id,ts,source,type,payload) VALUES (?,?,'pi','message',?)",
                [
                    (str(i), NOW - 90, json.dumps({"text": "ignored"}))
                    for i in range(start, stop)
                    for _ in range(25)
                ],
            )

    def count():
        queries = []
        conn.set_trace_callback(queries.append)
        data = build(ledger, since="all")
        conn.set_trace_callback(None)
        assert all("WHERE e.type IN" in q for q in queries if "FROM run_events" in q)
        assert all("host_setup_failed" not in q for q in queries if "FROM run_events" in q)
        return len(queries), data

    populate(0, 10)
    seed_run(
        ledger,
        task.task_id,
        "rejected",
        "failed",
        started_at=NOW - 100,
        failure_reason="rejected",
    )
    _pick_pair(ledger, experiment, task.task_id, "0", "rejected")
    small, _ = count()
    populate(10, 2000)
    large, data = count()
    assert small == large
    assert data["runs"]["overall"]["landed"] == 2000
    assert data["remote_hosts"]["batches"]["remote"] == 2


def test_triage_stats_window_and_agreement(ledger, tmp_path, monkeypatch):
    monkeypatch.setattr(stats, "head_commit", lambda p: "head")
    cutoff = NOW - stats.WINDOWS["7d"]
    repo, other = tmp_path / "a-repo", tmp_path / "b-repo"
    scout = seed_scout(ledger, repo, started_at=cutoff - 200, outcome="succeeded", cost_usd=10.0)
    other_scout = seed_scout(ledger, other, "other-scout", started_at=NOW - 10)
    landed, dropped, reported, pending, old, future = (
        seed_draft(ledger, repo, scout, slug)
        for slug in ("landed", "dropped", "reported", "pending", "old", "future")
    )
    size_held = seed_draft(ledger, repo, scout, "size-held", metadata="size: S\nrisk: normal\n")
    risk_held = seed_draft(ledger, repo, scout, "risk-held", metadata="size: S\nrisk: high\n")
    value = seed_draft(ledger, repo, scout, "value", metadata="size: S\nrisk: normal\n")

    def session(sid, started_at, cost, *decisions, outcome="succeeded", project=repo, source=scout):
        ledger.create_triage_session(
            {
                "id": sid,
                "scout_id": source,
                "project": str(project),
                "model": "p/review",
                "started_at": started_at,
                "outcome": outcome,
                "cost_usd": cost,
            }
        )
        if decisions:
            ledger.record_triage_decisions(sid, list(decisions))

    session("old", cutoff - 100, 2.0, triage_verdict(old, decided_at=NOW))
    session(
        "first",
        cutoff,
        0.25,
        triage_verdict(landed),
        triage_verdict(dropped, decision="queue", reason="Fix it."),
    )
    session(
        "second",
        NOW - 100,
        0.5,
        triage_verdict(landed, decision="queue"),
        triage_verdict(reported, decision="drop", reason="Not actionable."),
        triage_verdict(pending),
        triage_verdict(size_held),
        triage_verdict(risk_held),
        triage_verdict(value),
    )
    session("failed", NOW - 50, 0.125, outcome="failed")
    session("future", NOW + 1, 4.0, triage_verdict(future, decided_at=NOW))
    session("running", NOW, 0.0, outcome="running", project=other, source=other_scout)
    ledger.set_task_status(landed, "queued")
    ledger.set_task_status(landed, "landed")
    drop_draft(ledger, ledger.get_task(dropped), "Wrong premise.", NOW + 1, drop_class="wrong")
    report = report_draft(ledger, reported, "Worth tracking.", NOW - 31 * 86_400)
    # Change only the ledger snapshot after the verdict; the source still says size S.
    snapshot = ledger.get_task(size_held)["snapshot"]
    assert ledger.set_task_snapshot(size_held, snapshot.replace("\nsize: S\n", "\nsize: M\n"))
    for task_id in (size_held, risk_held, value):
        ledger.set_task_status(task_id, "queued")

    confusion = {
        "queue->queue": 1,
        "queue->report": 0,
        "queue->drop": 1,
        "report->queue": 3,
        "report->report": 0,
        "report->drop": 0,
        "drop->queue": 0,
        "drop->report": 1,
        "drop->drop": 0,
    }
    disagreements = [
        {
            "task_id": dropped,
            "title": "Task dropped",
            "triage_decision": "queue",
            "triage_reason": "Fix it.",
            "owner_decision": "drop",
            "owner_drop_class": "wrong",
            "owner_reason": "Wrong premise.",
        },
        {
            "task_id": reported,
            "title": "Task reported",
            "triage_decision": "drop",
            "triage_reason": "Not actionable.",
            "owner_decision": "report",
            "owner_drop_class": None,
            "owner_reason": "Worth tracking.",
        },
        {
            "task_id": value,
            "title": "Task value",
            "triage_decision": "report",
            "triage_reason": "Worth knowing.",
            "owner_decision": "queue",
            "owner_drop_class": None,
            "owner_reason": None,
        },
    ]
    expected = {
        "project": str(repo),
        "sessions": 3,
        "failed_sessions": 1,
        "cost_usd": 0.875,
        "triaged": 7,
        "undecided": 1,
        "decided": 4,
        "agreed": 1,
        "agreement_rate": 0.25,
        "confusion": confusion,
        "queue_on_wrong": 1,
        "gate_held": 2,
        "disagreements": sorted(disagreements, key=lambda item: item["task_id"]),
    }
    empty = {
        "project": str(other),
        "sessions": 1,
        "failed_sessions": 0,
        "cost_usd": 0.0,
        "triaged": 0,
        "undecided": 0,
        "decided": 0,
        "agreed": 0,
        "agreement_rate": None,
        "confusion": dict.fromkeys(confusion, 0),
        "queue_on_wrong": 0,
        "gate_held": 0,
        "disagreements": [],
    }
    assert build(ledger)["triage"] == [expected, empty]
    assert build(ledger, project=str(repo))["triage"] == [expected]
    assert build(ledger, project=str(other))["triage"] == [empty]
    assert build(ledger, project=str(tmp_path / "missing"))["triage"] == []
    all_time = build(ledger, since="all")
    assert all_time["triage"] == [
        {**expected, "sessions": 4, "cost_usd": 2.875, "triaged": 8, "undecided": 2},
        empty,
    ]
    assert sum(row["cost_usd"] for row in all_time["scouts"]) == 10.0
    assert all_time["cost"]["total_usd"] == 0.0

    assert close_stale_reported(ledger, {}, now=NOW) == [
        {
            "task_id": reported,
            "title": "Task reported",
            "reported_at": report["reported_at"],
            "action": "closed",
        }
    ]
    assert ledger.get_task(reported)["status"] == "dropped"
    assert build(ledger)["triage"] == [expected, empty]
    assert build(ledger, since="all")["triage"] == all_time["triage"]


def test_triage_stats_automatic_queue_is_undecided(ledger, tmp_path, monkeypatch):
    monkeypatch.setattr(stats, "head_commit", lambda p: "head")
    scout = seed_scout(ledger, tmp_path, started_at=NOW - 100)
    task = seed_draft(ledger, tmp_path, scout, "automatic", metadata="queued_by: helmraiser\n")
    ledger.create_triage_session(
        {
            "id": "triage",
            "scout_id": scout,
            "project": str(tmp_path),
            "model": "p/review",
            "started_at": NOW - 50,
            "outcome": "succeeded",
            "cost_usd": 0,
        }
    )
    ledger.record_triage_decisions("triage", [triage_verdict(task, decision="queue")])
    ledger.set_task_status(task, "queued")

    (summary,) = build(ledger)["triage"]
    assert summary["triaged"] == summary["undecided"] == 1
    assert summary["decided"] == summary["agreed"] == 0
    assert not any(summary["confusion"].values())
    assert summary["disagreements"] == []

    drop_draft(ledger, ledger.get_task(task), "Not worth doing.", NOW, drop_class="unwanted")
    (summary,) = build(ledger)["triage"]
    assert summary["triaged"] == summary["decided"] == 1
    assert summary["undecided"] == summary["agreed"] == 0
    assert summary["confusion"]["queue->drop"] == 1
    assert summary["disagreements"][0]["owner_reason"] == "Not worth doing."


def test_triage_stats_cli_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(stats, "load_config", lambda: {})
    with Ledger(tmp_path / "helmraiser.db"):
        pass
    runner = CliRunner()
    args = ["stats", "--data-dir", str(tmp_path)]
    for options in ([], ["--since", "all"], ["--project", str(tmp_path / "missing")]):
        result = runner.invoke(app, [*args, "--json", *options])
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["triage"] == []
    human = runner.invoke(app, args)
    assert human.exit_code == 0, human.output
    assert "Triage:" not in human.output


def test_triage_stats_cli_json_and_text(tmp_path, monkeypatch):
    repo, other = tmp_path / "a-repo", tmp_path / "b-repo"
    monkeypatch.setattr(stats, "load_config", lambda: {})
    monkeypatch.setattr(stats, "time", SimpleNamespace(time=lambda: NOW))
    triage_reason = "Should queue.\nWorth fixing."
    owner_reason = "Wrong premise.\nAlready fixed."
    with Ledger(tmp_path / "helmraiser.db") as ledger:
        scout = seed_scout(
            ledger, repo, lens="docs", started_at=NOW - 100, outcome="succeeded", cost_usd=0.5
        )
        ledger.mark_idle_scout(scout, str(repo), "head", NOW - 100)
        dropped = seed_draft(
            ledger,
            repo,
            scout,
            "wrong",
            status="dropped",
            metadata="drop_class: wrong\ndrop_reason: |-\n  Wrong premise.\n  Already fixed.\n",
        )
        queued = seed_draft(ledger, repo, scout, "queued", status="queued", metadata="size: M\n")
        held = seed_draft(ledger, repo, scout, "held", status="queued", metadata="size: M\n")
        reported = seed_draft(ledger, repo, scout, "reported", status="reported")
        pending = seed_draft(ledger, repo, scout, "pending")
        other_scout = seed_scout(ledger, other, "other-scout", started_at=NOW - 100)
        for sid, project, source, cost in (
            ("judged", repo, scout, 1.25),
            ("empty", other, other_scout, 0.0),
        ):
            ledger.create_triage_session(
                {
                    "id": sid,
                    "project": str(project),
                    "scout_id": source,
                    "model": "p/review",
                    "started_at": NOW - 10,
                    "outcome": "succeeded",
                    "cost_usd": cost,
                }
            )
        ledger.record_triage_decisions(
            "judged",
            [
                triage_verdict(dropped, decision="queue", reason=triage_reason),
                triage_verdict(queued, decision="drop", reason="No gain."),
                triage_verdict(held),
                triage_verdict(reported),
                triage_verdict(pending),
            ],
        )

    runner = CliRunner()
    args = ["stats", "--data-dir", str(tmp_path)]
    result = runner.invoke(app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    populated, empty = json.loads(result.stdout)["triage"]
    assert populated["queue_on_wrong"] == populated["undecided"] == populated["agreed"] == 1
    assert populated["agreement_rate"] == 0.333
    assert empty["agreement_rate"] is None
    assert populated["gate_held"] == 1
    assert empty["gate_held"] == 0
    assert populated["confusion"]["report->queue"] == 1
    assert [item["task_id"] for item in populated["disagreements"]] == sorted([dropped, queued])
    disagreements = {item["task_id"]: item for item in populated["disagreements"]}
    assert disagreements[dropped]["triage_reason"] == triage_reason
    assert disagreements[dropped]["owner_reason"] == owner_reason
    assert disagreements[queued]["owner_drop_class"] is None
    assert disagreements[queued]["owner_reason"] is None

    human = runner.invoke(app, args)
    assert human.exit_code == 0, human.output
    lines = human.output.splitlines()
    start = lines.index(f"  {repo} docs: reported=1") + 1
    assert lines[start : start + 4] == [
        f"Triage: {repo} agreed=1/3 (33%) queue-on-wrong=1 gate-held=1 undecided=1 sessions=1 "
        "(failed 0) cost=$1.25",
        *sorted(
            [
                f"  {dropped}: triage queue — Should queue. Worth fixing. "
                "| owner drop/wrong — Wrong premise. Already fixed.",
                f"  {queued}: triage drop — No gain. | owner queue — (no reason)",
            ]
        ),
        f"Triage: {other} agreed=0/0 (-) queue-on-wrong=0 gate-held=0 undecided=0 sessions=1 "
        "(failed 0) cost=$0.00",
    ]
    assert lines[start + 4] == f"Idle maintenance: {repo} idle_hours=0.00 scouts=1"


@pytest.mark.parametrize("outcome", ["running", "succeeded", "failed"])
def test_scout_draft_rows_count_before_completion(
    ledger, make_task, tmp_project, monkeypatch, outcome
):
    monkeypatch.setattr(stats, "head_commit", lambda p: "head")
    ledger.create_scout(
        {
            "id": "scout",
            "project": str(tmp_project),
            "model": "fake",
            "started_at": NOW - 100,
            "outcome": outcome,
            "report_path": "unused",
            "drafts_written": [],
        }
    )
    for i in range(2):
        task = make_task(task_id=f"in-progress-{i}")
        ledger.set_task_status(task.task_id, "draft")
        ledger.create_scout_draft(task.task_id, "scout", {})

    data = build(ledger)
    row = next(r for r in data["scouts"] if r["lens"] == "state")
    assert row["drafts_written"] == row["pending"] == 2
    assert row["scouts"] == 1
    assert row["running"] == int(outcome == "running")
    assert row["succeeded"] == int(outcome == "succeeded")
    assert row["failed"] == int(outcome == "failed")
    assert row["scouts"] == row["succeeded"] + row["failed"] + row["running"]
    for empty in data["scouts"]:
        if empty["lens"] != "state":
            assert empty["scouts"] == empty["running"] == empty["drafts_written"] == 0


def test_scout_cohorts_hashes_and_weekly(ledger, make_task, tmp_project, monkeypatch):
    monkeypatch.setattr(stats, "head_commit", lambda p: "head")
    proj = str(tmp_project)
    config = {"routing": {"scout": {"focus_projects": [proj], "cooldown_hours": 12}}}

    def scout(sid, ts, outcome="succeeded", error=None, written=None, *, lens="state"):
        ledger.create_scout(
            {
                "id": sid,
                "project": proj,
                "model": "fake",
                "lens": lens,
                "head_commit": "head",
                "started_at": ts,
                "ended_at": ts + 60,
                "outcome": outcome,
                "error": error,
                "report_path": "unused",
                "drafts_written": written or [],
            }
        )

    tasks = [make_task(task_id="draft-" + str(i)) for i in range(7)]
    scout("current", NOW - 100, written=[t.task_id for t in tasks])
    scout("docs", NOW - 90, lens="docs")
    base = "---\npaths: [src/a]\nverify: [{run: test x}]\n---\nBody"
    for i, task in enumerate(tasks):
        snapshot = base
        if i == 1:
            snapshot = base.replace("test x", "test y")
        if i == 2:
            snapshot = base.replace(
                "paths: [src/a]",
                "paths: [src/a, tests/a]\nintake: {related_tests_added: [tests/a]}",
            )
        ledger.set_task_snapshot(task.task_id, snapshot)
        ledger.create_scout_draft(
            task.task_id,
            "current",
            {},
            acceptance_scope_sha256=None if i == 3 else draft_acceptance_scope_hash(base),
        )
        if i < 4:
            ledger.set_task_status(task.task_id, "queued")
        elif i == 4:
            ledger.set_task_status(task.task_id, "draft")
        elif i == 5:
            seed_run(ledger, task.task_id, "failed-draft", "aborted", started_at=NOW - 50)
        else:
            seed_run(ledger, task.task_id, "landed-draft", "landed", started_at=NOW - 50)
    # make_task creates queued tasks, so explicitly distinguish never-queued draft.
    with ledger._write() as db:
        db.execute("UPDATE tasks SET queued_at=NULL WHERE task_id=?", (tasks[4].task_id,))
    data = stats.build_stats(ledger, config=config, now=NOW)
    row = next(r for r in data["scouts"] if r["lens"] == "state")
    assert row["queued_unchanged"] == 4  # unchanged, related-only, aborted and landed
    assert row["queued_changed"] == 1 and row["queued_unknown"] == 1
    assert (
        row["pending"] == 1
        and row["queued"] == 4
        and row["failed_drafts"] == 1
        and row["landed"] == 1
    )
    assert row["next_eligible_at"] == stats._iso(NOW - 40 + 12 * 3600)
    assert next(r for r in data["scouts"] if r["lens"] == "tests")[
        "next_eligible_at"
    ] == stats._iso(NOW - 30 + 3600)
    expired = stats.build_stats(ledger, config=config, now=NOW + 86400)
    assert (
        next(r for r in expired["scouts"] if r["lens"] == "state")["next_eligible_at"]
        == row["next_eligible_at"]
    )
    monkeypatch.setattr(stats, "head_commit", lambda p: "new-head")
    changed = stats.build_stats(ledger, config=config, now=NOW)
    assert next(r for r in changed["scouts"] if r["lens"] == "state")[
        "next_eligible_at"
    ] == stats._iso(NOW - 30 + 3600)
    assert data["weekly"][-1]["drafts_landed"] == 1
    # Latest fields ignore the window and retain the failed scout error.
    scout("ancient", NOW - 40 * 86400, "failed", "broken")
    old = stats.build_stats(ledger, "24h", proj, config=config, now=NOW - 30 * 86400)
    oldrow = next(r for r in old["scouts"] if r["lens"] == "state")
    # Future rows are not used as latest at a historical clock in production;
    # use a distinct lens for an old-only cohort instead.
    assert oldrow["scouts"] == 0


def test_dropped_by_class(ledger, make_task, tmp_project, monkeypatch):
    monkeypatch.setattr(stats, "head_commit", lambda p: "head")
    proj = str(tmp_project)
    other_lens = next(lens for lens in LENSES if lens != "state")
    for sid, lens, ts in [
        ("selected", "state", NOW - 100),
        ("old", "state", NOW - 2 * 86400),
        ("other", other_lens, NOW - 100),
    ]:
        ledger.create_scout(
            {
                "id": sid,
                "project": proj,
                "model": "fake",
                "lens": lens,
                "head_commit": "head",
                "started_at": ts,
                "ended_at": ts + 60,
                "outcome": "succeeded",
                "report_path": "unused",
                "drafts_written": [],
            }
        )
    classes = ["wrong", "wrong", "unwanted", "duplicate", "unusable", None, "unknown", 42]
    cases = [("selected", value, "dropped", False) for value in classes]
    cases += [
        ("selected", "wrong", "draft", False),
        ("selected", "wrong", "dropped", True),
        ("old", "wrong", "dropped", False),
        ("other", "wrong", "dropped", False),
        ("selected", "missing", "dropped", False),
    ]
    for i, (sid, value, status, landed) in enumerate(cases):
        task = make_task(task_id=f"drop-{i}")
        snapshot = "---\nid: drop\n"
        if value != "missing":
            snapshot += "drop_class: " + json.dumps(value) + "\n"
        snapshot += "---\nBody"
        ledger.set_task_snapshot(task.task_id, snapshot)
        ledger.create_scout_draft(task.task_id, sid, {})
        ledger.set_task_status(task.task_id, status)
        if landed:
            seed_run(ledger, task.task_id, "landed-drop", "landed", started_at=NOW - 50)
            with ledger._write() as db:
                db.execute("UPDATE runs SET project=? WHERE run_id=?", (proj, "landed-drop"))
    data = build(ledger, since="24h", project=proj)
    row = next(r for r in data["scouts"] if r["lens"] == "state")
    assert row["dropped_by_class"] == {
        "wrong": 2,
        "unwanted": 1,
        "duplicate": 1,
        "unusable": 1,
        "unclassified": 4,
    }
    assert sum(row["dropped_by_class"].values()) == row["dropped"] == 9
    assert row["landed"] == 1
    assert all(r["project"] == proj for r in data["scouts"])
    for r in data["scouts"]:
        if r["lens"] not in {"state", other_lens}:
            assert set(r["dropped_by_class"].values()) == {0}
    unrelated = build(ledger, project="/unrelated")["scouts"]
    assert len(unrelated) == len(LENSES)
    assert all(r["project"] == "/unrelated" and r["dropped"] == 0 for r in unrelated)
    assert all(set(r["dropped_by_class"].values()) == {0} for r in unrelated)


def test_reported_scout_draft_outcomes(ledger, make_task, tmp_project, monkeypatch):
    monkeypatch.setattr(stats, "head_commit", lambda p: "head")
    project = str(tmp_project)
    for lens in ("state", "docs", "tests"):
        ledger.create_scout(
            {
                "id": lens,
                "project": project,
                "lens": lens,
                "model": "fake",
                "started_at": NOW - 100,
                "outcome": "succeeded",
                "report_path": "unused",
            }
        )
    for lens in ("state", "docs"):
        ledger.mark_idle_scout(lens, project, "head", NOW - 100)

    for lens, status in [
        ("state", "draft"),
        ("state", "reported"),
        ("state", "dropped"),
        ("docs", "draft"),
        ("tests", "reported"),
    ]:
        task = make_task(task_id=f"{lens}-{status}")
        task = replace(task, status=status, extra={**task.extra, "drop_class": "wrong"})
        ledger.upsert_task(task, render_task(task))
        ledger.create_scout_draft(task.task_id, lens, {})
        if lens == "state" and status == "reported":
            reported_task = task.task_id

    def by_lens(rows):
        return {row["lens"]: row for row in rows}

    data = build(ledger)
    scouts = by_lens(data["scouts"])
    maintenance = by_lens(data["maintenance"]["lenses"])
    for cohort in (scouts, maintenance):
        row = cohort["state"]
        assert row["drafts_written"] == 3
        assert row["pending"] == row["reported"] == row["dropped"] == 1
        assert row["dropped_by_class"]["wrong"] == sum(row["dropped_by_class"].values()) == 1
        assert "reported" not in cohort["docs"]
    assert scouts["tests"]["reported"] == 1 and "tests" not in maintenance
    text = stats.render_stats(data)
    assert f"{project} state: reported=1" in text
    assert f"{project} tests: reported=1" in text
    assert any(
        line.startswith("  state: scouts=") and "reported=1" in line for line in text.splitlines()
    )
    assert "reported=0" not in text

    ledger.set_task_status(reported_task, "draft")
    promoted = build(ledger)
    for rows in (promoted["scouts"], promoted["maintenance"]["lenses"]):
        row = by_lens(rows)["state"]
        assert row["pending"] == 2 and "reported" not in row


def test_reported_scout_draft_does_not_erase_weekly_landing(
    ledger, make_task, tmp_project, monkeypatch
):
    monkeypatch.setattr(stats, "head_commit", lambda p: "head")
    task = make_task(task_id="landed-then-reported")
    ledger.create_scout(
        {
            "id": "scout",
            "project": str(tmp_project),
            "model": "fake",
            "started_at": NOW - 100,
            "outcome": "succeeded",
            "report_path": "unused",
            "drafts_written": [task.task_id],
        }
    )
    ledger.create_scout_draft(task.task_id, "scout", {})
    seed_run(ledger, task.task_id, "landed", "landed", started_at=NOW - 50)
    ledger.set_task_status(task.task_id, "reported")

    data = build(ledger)
    row = next(r for r in data["scouts"] if r["lens"] == "state")
    assert row["reported"] == row["queued_unknown"] == 1
    assert row["landed"] == row["pending"] == row["dropped"] == 0
    assert data["weekly"][-1]["drafts_landed"] == 1


def test_old_latest_scout(ledger, tmp_project, monkeypatch):
    monkeypatch.setattr(stats, "head_commit", lambda p: "head")
    ledger.create_scout(
        {
            "id": "old",
            "project": str(tmp_project),
            "lens": "docs",
            "model": "fake",
            "started_at": NOW - 40 * 86400,
            "ended_at": NOW - 40 * 86400 + 60,
            "outcome": "failed",
            "error": "broken",
            "report_path": "unused",
            "drafts_written": [],
        }
    )
    row = next(r for r in build(ledger)["scouts"] if r["lens"] == "docs")
    assert row["scouts"] == 0 and row["last_scout_ok"] is False
    assert row["last_scout_error"] == "broken" and row["last_scout_drafts"] == 0


def test_window_week_boundary(ledger, make_task):
    task = make_task()
    for rid, started in [("sunday", NOW - 86400), ("monday", NOW - 60), ("old", NOW - 40 * 86400)]:
        seed_run(ledger, task.task_id, rid, "landed", started_at=started)
    data = build(ledger)
    assert [(w["week"], w["landed"]) for w in data["weekly"]] == [("2026-W01", 1), ("2026-W02", 1)]
    assert build(ledger, since="all")["runs"]["overall"]["landed"] == 3
    assert build(ledger, since="24h")["runs"]["overall"]["landed"] == 2


def test_stats_breakdown_weekly_review(ledger, make_task, experiment):
    task = make_task().task_id
    for rid, day, status in [
        ("sunday", 1, "landed"),
        ("monday", 0, "landed"),
        ("loser", 0, "failed"),
        ("unreviewed", 0, "running"),
    ]:
        seed_run(
            ledger,
            task,
            rid,
            status,
            started_at=NOW - day * 86400 - 10,
            failure_reason="rejected" if rid == "loser" else None,
        )
    _pick_pair(ledger, experiment, task, "monday", "loser")
    _review_verdict(ledger, "sunday", "s1", "concerns")
    _review_verdict(ledger, "sunday", "s2")
    _review_verdict(ledger, "monday", "s1")
    _review_verdict(ledger, "loser", "s1", "uncertain")
    for rid, sid, cost in [
        ("sunday", "s1", 0.75),
        ("sunday", "s2", 0.75),
        ("sunday", "orphan", 0.50),
        ("monday", "s1", 1),
        ("loser", "s1", 4),
        ("unreviewed", "orphan", 5),
    ]:
        _review_message(ledger, rid, sid, cost)

    def weekly_review_rows(data):
        return [
            (
                w["week"],
                w["landed"],
                w["failed"],
                w["pair_rejected"],
                w["review_rounds_per_run"],
                w["first_review_pass_rate"],
                w["review_usd_per_run"],
            )
            for w in data["weekly"]
        ]

    data = build(ledger)
    assert weekly_review_rows(data) == [
        ("2026-W01", 1, 0, 0, 2.0, 0.0, 2.0),
        ("2026-W02", 1, 0, 1, 1.0, 1.0, 1.0),
    ]
    assert weekly_review_rows(build(ledger, since="30d"))[-3] == (
        "2025-W52",
        0,
        0,
        0,
        None,
        None,
        None,
    )
    assert data["cost"]["review_usd"] == 12
    assert data["review"]["runs_reviewed"] == 2
    assert data["review"]["by_trigger"]["first"] == {"sessions": 2, "cost_usd": 1.75}
    assert data["review"]["by_trigger"]["other"] == {"sessions": 1, "cost_usd": 6.25}


def test_stats_breakdown_render_populated(ledger, make_task, experiment, tmp_project):
    task = make_task(task_id="pair").task_id
    seed_run(ledger, task, "winner", "landed", started_at=NOW - 10, cost=10)
    seed_run(
        ledger,
        task,
        "loser",
        "failed",
        started_at=NOW - 20,
        cost=4,
        failure_reason="rejected",
    )
    _pick_pair(ledger, experiment, task, "winner", "loser")
    ledger.update_run("winner", plan_cost_usd=2, model_review="m/alpha")
    _iteration(ledger, "winner", 3)
    ledger.append_event("winner", "helmraiser", "run_end", {"active_minutes": 3})
    _review_verdict(ledger, "winner", "s1", "concerns")
    ledger.append_event("winner", "helmraiser", "review_feedback", {})
    _review_verdict(ledger, "winner", "s2")
    _review_message(ledger, "winner", "s1", 1)
    _review_message(ledger, "winner", "s2", 0.5)
    _review_message(ledger, "loser", "s1", 2)

    other = make_task(task_id="other").task_id
    seed_run(ledger, other, "old", "landed", started_at=NOW - 86400, cost=6)
    ledger.update_run("old", project="/zeta", model_review="m/zeta")
    ledger.append_event(
        "old", "helmraiser", "rework_requested", {"rebase": True, "mechanical": True}
    )
    _review_verdict(ledger, "old", "s1")
    _review_message(ledger, "old", "s1", 2)
    failed = make_task(task_id="failure").task_id
    seed_run(
        ledger,
        failed,
        "budget",
        "failed",
        started_at=NOW - 86410,
        cost=2,
        failure_reason="budget:iterations",
    )
    seed_run(
        ledger,
        failed,
        "unpaired",
        "failed",
        started_at=NOW - 30,
        cost=0,
        failure_reason="rejected",
    )
    ledger.create_scout(
        {
            "id": "scout",
            "project": str(tmp_project),
            "model": "fake",
            "started_at": NOW - 100,
            "report_path": "unused",
            "drafts_written": [],
        }
    )

    output = stats.render_stats(build(ledger))
    lines = output.splitlines()
    assert lines[0] == "Stats (7d)"
    assert lines[1].startswith("Runs: landed=2, failed=2") and lines[1].endswith("pair_rejected=1")
    assert lines[2].startswith("Cost: $22.00")
    for snippet in (
        "plan=$2.00",
        "implement=$3.00",
        "review=$5.50",
        "other=$11.50",
        "rejected pair arms=$4.00",
        "per landed=$11.00",
        "/repo: landed=1",
        "/zeta: landed=1",
        "Review: reviewed=2",
        "mean rounds=1.50",
        "1=50%, 2=50%, 3=0%, 4+=0%",
        "first-review pass=50% (1/2)",
        "First-review pass by project:",
        "/repo: 0% (0/1)",
        "/zeta: 100% (1/1)",
        "First-review pass by model:",
        "m/alpha: 0% (0/1)",
        "m/zeta: 100% (1/1)",
        "first: sessions=1, cost=$1.00",
        "feedback: sessions=1, cost=$0.50",
        "rework: sessions=0, cost=$0.00",
        "rebase: sessions=1, cost=$2.00",
        "other: sessions=0, cost=$0.00",
        "Failures:",
        "budget: 1",
        "rejected: 1",
        "Quality:",
        "first-time-right: 50% (1/2)",
        "rework rate: -",
        "scope request rate: 0%",
        "retried tasks: 1",
        "review verdicts:",
        "Latency (minutes):",
        "active: median=3.00, p90=3.00",
        "merge approval wait: median=-, p90=-",
        "Weekly:",
    ):
        assert snippet in output
    assert [line.split() for line in lines if line.lstrip().startswith("2026-W")] == [
        ["2026-W01", "1", "1", "0", "1.00", "100%", "$2.00"],
        ["2026-W02", "1", "1", "1", "2.00", "0%", "$1.50"],
    ]
    assert lines[-1] == f"Scout cohorts: {len(LENSES)}; weekly buckets: 2"


def test_stats_breakdown_render_empty(ledger):
    output = stats.render_stats(build(ledger))
    assert output.splitlines()[0] == "Stats (7d)"
    assert "Runs: landed=0" in output
    assert "Cost: $0.00" in output and "per landed=-" in output
    assert "Failures: none" in output
    assert "first-review pass=- (0/0)" in output
    assert any(
        line.split() == ["2026-W01", "0", "0", "0", "-", "-", "-"] for line in output.splitlines()
    )
    assert output.endswith("Scout cohorts: 0; weekly buckets: 2")


def test_stats_sections_render_populated(ledger, make_task, monkeypatch):
    run = seed_run(ledger, make_task().task_id, "run", "landed", started_at=NOW - 100, cost=3)
    monkeypatch.setattr("helmraiser.ledger.db.time.time", lambda: NOW - 10)
    for payload in (
        {"note": "First fix"},
        {"note": "Second fix"},
        {"rebase": True, "mechanical": True},
    ):
        ledger.append_event(run, "helmraiser", "rework_requested", payload)
    ledger.append_event(run, "helmraiser", "scope_requested", {}, stage="plan")
    ledger.record_approval(run, "scope", "approved")
    ledger.append_event(
        run, "helmraiser", "host_batch", {"host": "alpha", "kind": "verify", "seconds": 6}
    )
    ledger.append_event(
        run,
        "helmraiser",
        "host_fallback",
        {"host": "alpha", "kind": "evidence", "reason": "unreachable: timeout"},
    )
    ledger.append_event(run, "helmraiser", "host_drop_failed", {"host": "alpha", "reason": "busy"})

    output = stats.render_stats(build(ledger))
    headings = ("Review:", "Reworks:", "Scope requests:", "Remote hosts:", "Failures:")
    offsets = [output.index(heading) for heading in headings]
    assert offsets == sorted(offsets)
    assert "0=0 ($0.00), 1=0 ($0.00), 2=1 ($3.00), 3+=0 ($0.00)" in output
    assert "rebase-only runs=1; tripwire (>=2) runs=1" in output
    assert "Scope requests: total=1" in output
    assert "  plan: requested=1, approved=1, declined=0, rejected=0, pending=0, unknown=0" in output
    assert "Remote hosts: remote=1, fallback-local=1, peak busy slots=1, drop failures=1" in output
    assert "  alpha: batches=1, seconds total=6.00, peak busy slots=1, drop failures=1" in output
    assert "  fallback reasons: unreachable=1" in output


def test_stats_sections_render_empty(ledger):
    output = stats.render_stats(build(ledger))
    assert (
        "Reworks: coordinator reworks per run: 0=0 ($0.00), 1=0 ($0.00), 2=0 ($0.00), 3+=0 ($0.00); "
        "rebase-only runs=0; tripwire (>=2) runs=0" in output
    )
    assert "Scope requests: total=0" in output
    assert "Remote hosts: remote=0, fallback-local=0, peak busy slots=0, drop failures=0" in output
