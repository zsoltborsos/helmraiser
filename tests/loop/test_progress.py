from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from helmraiser.ledger.db import Ledger
from helmraiser.loop.progress import build_progress
from helmraiser.utils.markdown import serialize_frontmatter

NOW = 1_750_000_000.0
CUTOFF = NOW - 86400
OLD = CUTOFF - 1
PR_URL = "https://example.test/project/pull/1"


def _seed_task(
    ledger: Ledger,
    project: Path,
    slug: str,
    *,
    title: str | None = None,
    source: str = "manual",
    body: str = "## Goal\n\nMake progress.",
    created_at: float = OLD,
    queued_at: float | None = None,
    status: str = "draft",
    **frontmatter: Any,
) -> str:
    task_id = f"-{project.name}/{slug}"
    snapshot = serialize_frontmatter({"source": source, **frontmatter}, body)
    with ledger._write() as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, id, project, title, priority, status, policy, "
            "isolation, source_path, snapshot, created_at, updated_at, queued_at) "
            "VALUES (?, ?, ?, ?, 1, ?, 'review', 'none', ?, ?, ?, ?, ?)",
            (
                task_id,
                slug,
                str(project),
                title or slug,
                status,
                str(project / slug),
                snapshot,
                created_at,
                NOW,
                queued_at,
            ),
        )
    return task_id


def _seed_run(ledger: Ledger, project: Path, slug: str, task_id: str, **fields: Any) -> str:
    return ledger.create_run(
        {
            "run_id": slug,
            "task_id": task_id,
            "project": str(project),
            "status": "landed",
            "started_at": OLD,
            "ended_at": OLD,
            "policy": "review",
            "isolation": "none",
            "model_implement": "test/implement",
            "model_review": "test/review",
            "pi_version": "test",
            **fields,
        }
    )


def _append_event_at(ledger: Ledger, run_id: str, ts: float, kind: str, **payload: Any) -> None:
    event = ledger.append_event(run_id, "helmraiser", kind, payload)
    with ledger._write() as conn:
        conn.execute("UPDATE run_events SET ts = ? WHERE id = ?", (ts, event))


def test_progress_window_and_runs(ledger: Ledger, tmp_project: Path, tmp_path: Path) -> None:
    body = f"## Goal\n\nA reason wrapped across\nlines. {'x' * 400}\n\nNot this paragraph."
    scout = _seed_task(ledger, tmp_project, "scouted", source="scout-findings", body=body)
    manual = _seed_task(ledger, tmp_project, "by-hand", body="## Verify\n\nNo goal here.")
    _seed_run(ledger, tmp_project, "local", manual, ended_at=CUTOFF)
    _seed_run(ledger, tmp_project, "pr", scout, delivery="pr", pr_url=PR_URL, cost_usd=1.234567)
    _append_event_at(ledger, "pr", CUTOFF, "land", result="merged")
    _append_event_at(ledger, "pr", NOW, "land", result="merged")
    _append_event_at(ledger, "pr", OLD, "review_feedback")
    _append_event_at(ledger, "pr", NOW, "review_feedback")
    _append_event_at(ledger, "pr", NOW, "review_verdict")
    _seed_run(ledger, tmp_project, "outside", manual)
    _append_event_at(ledger, "outside", NOW - 1, "landed_outside")
    _seed_run(ledger, tmp_project, "old", manual)
    _seed_run(ledger, tmp_project, "future", manual, ended_at=NOW + 1)
    _seed_run(ledger, tmp_project, "open-pr", scout, delivery="pr", pr_url=PR_URL, ended_at=NOW)
    _append_event_at(ledger, "open-pr", NOW, "delivered")
    _seed_run(ledger, tmp_project, "reworked-pr", scout, delivery="pr", pr_url=PR_URL)
    _append_event_at(ledger, "reworked-pr", NOW, "land", result="merged")
    _append_event_at(ledger, "reworked-pr", NOW, "rework_requested")
    _seed_run(ledger, tmp_project, "failed-land", scout, delivery="pr", pr_url=PR_URL)
    _append_event_at(ledger, "failed-land", NOW, "land", result="merged")
    _append_event_at(ledger, "failed-land", NOW - 1, "land", result="failed")
    _seed_run(ledger, tmp_project, "awaiting", scout, status="awaiting_approval", ended_at=None)
    ledger.record_approval("awaiting", "plan", "approved")
    ledger.record_approval("awaiting", "merge", "pending")
    other_project = tmp_path / "other"
    other = _seed_task(ledger, other_project, "elsewhere")
    _seed_run(ledger, other_project, "other-project", other, ended_at=NOW)

    subdir = tmp_project / "subdir"
    subdir.mkdir()
    data = build_progress(ledger, subdir, now=NOW)

    assert data["project"] == str(tmp_project)
    assert data["window"] == {
        "since": "24h",
        "from": datetime.fromtimestamp(CUTOFF, UTC).isoformat(),
        "to": datetime.fromtimestamp(NOW, UTC).isoformat(),
    }
    assert data["headline"]["runs_landed"] == 3
    assert data["headline"]["runs_in_flight"] == 1
    assert [row["run_id"] for row in data["landed"]] == ["pr", "outside", "local"]
    assert data["landed"][0] == {
        "run_id": "pr",
        "task_id": scout,
        "title": "scouted",
        "source": "scout",
        "why": "A reason wrapped across lines. "
        + "x" * (400 - len("A reason wrapped across lines. ")),
        "cost_usd": 1.2346,
        "review_rounds": 2,
        "pr_url": PR_URL,
        "files_changed": None,
        "insertions": None,
        "deletions": None,
    }
    assert data["landed"][-1]["source"] == "manual"
    assert data["landed"][-1]["why"] == ""
    assert data["in_flight"] == [
        {
            "run_id": "awaiting",
            "title": "scouted",
            "source": "scout",
            "status": "awaiting_approval",
            "pending": "merge",
        }
    ]


def test_progress_draft_transitions_and_triage(
    ledger: Ledger, tmp_project: Path, tmp_path: Path
) -> None:
    at_now = datetime.fromtimestamp(NOW, UTC).isoformat()
    offset = timezone(timedelta(hours=3))
    at_cutoff = datetime.fromtimestamp(CUTOFF, offset).isoformat()
    promoted = _seed_task(
        ledger,
        tmp_project,
        "promoted",
        source="scout abc",
        status="landed",
        queued_at=NOW,
        reported_at=at_cutoff,
        report_reason="Worth holding",
    )
    reported = _seed_task(
        ledger,
        tmp_project,
        "reported",
        source="scout abc",
        status="reported",
        created_at=CUTOFF,
        reported_at=at_now,
        report_reason="Owner decision needed",
    )
    _seed_task(
        ledger,
        tmp_project,
        "duplicate",
        source="scout",
        status="dropped",
        created_at=NOW,
        dropped_at=datetime.fromtimestamp(NOW, UTC),
        drop_reason="Already moved",
        drop_class="duplicate",
    )
    _seed_task(
        ledger,
        tmp_project,
        "no-class",
        source="scout",
        status="dropped",
        dropped_at=at_cutoff,
        drop_reason="Not needed",
    )
    _seed_task(ledger, tmp_project, "bad-date", source="scout", dropped_at="not a date")
    _seed_task(ledger, tmp_project, "not-scout", created_at=NOW, queued_at=NOW, reported_at=at_now)
    _seed_task(
        ledger,
        tmp_project,
        "future",
        source="scout",
        created_at=NOW + 1,
        queued_at=NOW + 1,
        dropped_at=datetime.fromtimestamp(NOW + 1, UTC).isoformat(),
    )
    _seed_task(
        ledger,
        tmp_project,
        "old-report",
        source="scout",
        queued_at=OLD,
        reported_at=datetime.fromtimestamp(OLD, UTC).isoformat(),
    )
    other_project = tmp_path / "other"
    _seed_task(
        ledger, other_project, "elsewhere", source="scout", created_at=NOW, reported_at=at_now
    )

    for i, (project, timestamp, cost) in enumerate(
        [
            (tmp_project, CUTOFF, 0.1),
            (tmp_project, NOW, 0.2),
            (tmp_project, OLD, 5),
            (tmp_project, NOW + 1, 6),
            (other_project, NOW, 7),
        ]
    ):
        scout_id = ledger.create_scout(
            {
                "id": f"scout-{i}",
                "project": str(project),
                "model": "test/scout",
                "report_path": "unused",
            }
        )
        ledger.create_triage_session(
            {
                "id": f"triage-{i}",
                "scout_id": scout_id,
                "project": str(project),
                "model": "test/triage",
                "started_at": timestamp,
                "cost_usd": cost,
            }
        )

    data = build_progress(ledger, tmp_project, now=NOW)

    assert data["headline"] == {
        "drafts_proposed": 2,
        "drafts_queued_by_hand": 1,
        "drafts_reported": 2,
        "drafts_dropped": 2,
        "runs_landed": 0,
        "runs_in_flight": 0,
        "cost_by_source_usd": {"manual": 0.0, "scout": 0.0},
        "triage_sessions": 2,
        "triage_cost_usd": 0.3,
    }
    assert data["drafts"] == {
        "reported": [
            {
                "title": "reported",
                "reason": "Owner decision needed",
                "promote_command": f"helmraiser drafts promote {reported}",
            },
            {
                "title": "promoted",
                "reason": "Worth holding",
                "promote_command": f"helmraiser drafts promote {promoted}",
            },
        ],
        "dropped": [
            {"title": "duplicate", "class": "duplicate", "reason": "Already moved"},
            {"title": "no-class", "class": None, "reason": "Not needed"},
        ],
    }


def test_progress_without_triage_table(ledger: Ledger, tmp_project: Path) -> None:
    with ledger._write() as conn:
        conn.execute("DROP TABLE triage_decisions")
        conn.execute("DROP TABLE triage_sessions")
        conn.execute("PRAGMA user_version = 13")
    with Ledger(ledger.db_path, read_only=True) as older:
        assert not older.triage_available
        data = build_progress(older, tmp_project, now=NOW)
    assert data["headline"]["triage_sessions"] == 0
    assert data["headline"]["triage_cost_usd"] == 0.0


def test_progress_cost_is_windowed_and_project_scoped(
    ledger: Ledger, tmp_project: Path, tmp_path: Path
) -> None:
    scout = _seed_task(ledger, tmp_project, "scout-work", source="scout abc")
    manual = _seed_task(ledger, tmp_project, "manual-work")
    _seed_run(
        ledger,
        tmp_project,
        "old-scout",
        scout,
        ended_at=NOW,
        cost_usd=1.6,
        model_plan="test/plan",
        plan_cost_usd=0.1,
    )
    _seed_run(
        ledger,
        tmp_project,
        "active-scout",
        scout,
        status="running",
        ended_at=None,
        cost_usd=0.6,
    )
    _seed_run(
        ledger,
        tmp_project,
        "failed",
        manual,
        status="failed",
        started_at=CUTOFF,
        ended_at=NOW,
        cost_usd=0.42,
        model_plan="test/plan",
        plan_cost_usd=0.12,
    )
    _seed_run(
        ledger,
        tmp_project,
        "ends-later",
        manual,
        started_at=NOW,
        ended_at=NOW + 1,
        cost_usd=20,
        model_plan="test/plan",
        plan_cost_usd=0.2,
    )
    _seed_run(
        ledger, tmp_project, "future", scout, started_at=NOW + 1, ended_at=NOW + 1, cost_usd=9
    )
    other_project = tmp_path / "other"
    other = _seed_task(ledger, other_project, "elsewhere", source="scout abc")
    _seed_run(ledger, other_project, "other-cost", other, ended_at=NOW, cost_usd=5)
    with ledger._write() as conn:
        conn.executemany(
            "INSERT INTO iterations (run_id, n, session_id, model, started_at, ended_at, cost_usd) "
            "VALUES (?, ?, 'session', 'test/implement', ?, ?, ?)",
            [
                ("old-scout", 1, OLD - 1, OLD, 0.3),
                ("old-scout", 2, OLD, CUTOFF, 0.7),
                ("active-scout", 1, CUTOFF, None, 0.25),
                ("ends-later", 1, NOW, NOW + 1, 9),
            ],
        )

    data = build_progress(ledger, tmp_project, now=NOW)

    assert data["headline"]["cost_by_source_usd"] == {"manual": 0.62, "scout": 1.8}
    assert [(row["run_id"], row["cost_usd"]) for row in data["landed"]] == [("old-scout", 1.6)]
