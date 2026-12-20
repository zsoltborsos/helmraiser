import sqlite3
from pathlib import Path
from typing import Any

import pytest

from helmraiser.ledger.db import Ledger
from helmraiser.task.loader import parse_task


@pytest.fixture
def ledger(tmp_path):
    with Ledger(tmp_path / "data" / "helmraiser.db") as db:
        yield db


def seed_scout(ledger: Ledger, project: Path, scout_id: str = "scout-id", **fields: Any) -> str:
    ledger.create_scout(
        {
            "id": scout_id,
            "project": str(project),
            "model": "p/scout",
            "report_path": "/report.md",
            **fields,
        }
    )
    return scout_id


def seed_draft(
    ledger: Ledger,
    project: Path,
    scout_id: str | None,
    slug: str = "draft-id",
    *,
    status: str = "draft",
    metadata: str = "",
    candidate: dict[str, Any] | None = None,
) -> str:
    path = project / "drafts" / f"{slug}.md"
    snapshot = (
        f"---\nid: {slug}\ntitle: Task {slug}\nproject: {project}\nstatus: {status}\n"
        f"{metadata}---\nSnapshot body\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(snapshot, encoding="utf-8")
    task_id = ledger.upsert_task(parse_task(snapshot, path, {}), snapshot)
    if scout_id is not None:
        ledger.create_scout_draft(task_id, scout_id, candidate or {})
    return task_id


def seed_session(ledger: Ledger, project: Path, scout_id: str, session_id: str) -> None:
    ledger.create_triage_session(
        {"id": session_id, "scout_id": scout_id, "project": str(project), "model": "p/review"}
    )


def verdict(task_id: str, **fields: Any) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "decision": "report",
        "reason": "Worth knowing.",
        "stale_files": ["src/changed.py"],
        "decided_at": 10.0,
        **fields,
    }


USAGE = {"cost_usd": 0.25, "tokens_in": 150, "tokens_out": 42}


def test_finish_triage_commits_usage_and_decisions(ledger, tmp_path):
    scout_id = seed_scout(ledger, tmp_path)
    task_id = seed_draft(ledger, tmp_path, scout_id)
    seed_session(ledger, tmp_path, scout_id, "session")
    ledger.finish_triage_session(
        "session", outcome="succeeded", error=None, decisions=[verdict(task_id)], **USAGE
    )
    row = ledger.get_triage_session("session")
    assert row["outcome"] == "succeeded"
    assert row["ended_at"] >= row["started_at"]
    assert {key: row[key] for key in USAGE} == USAGE
    assert ledger.triage_decisions() == [
        {
            **verdict(task_id),
            "session_id": "session",
            "scout_id": scout_id,
            "project": str(tmp_path),
            "model": "p/review",
        }
    ]


@pytest.mark.parametrize("prior_decision", [False, True])
def test_bad_second_decision_rolls_back_session_and_first_upsert(ledger, tmp_path, prior_decision):
    scout_id = seed_scout(ledger, tmp_path)
    task_id = seed_draft(ledger, tmp_path, scout_id)
    if prior_decision:
        seed_session(ledger, tmp_path, scout_id, "prior")
        ledger.record_triage_decisions("prior", [verdict(task_id, decision="drop")])
    before = ledger.triage_decisions()
    seed_session(ledger, tmp_path, scout_id, "session")
    running = ledger.get_triage_session("session")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        ledger.finish_triage_session(
            "session",
            outcome="succeeded",
            error=None,
            decisions=[verdict(task_id), verdict("missing-task")],
            **USAGE,
        )
    assert ledger.get_triage_session("session") == running
    assert ledger.triage_decisions() == before
    ledger.finish_triage_session("session", outcome="failed", error="write failed", **USAGE)
    assert ledger.get_triage_session("session")["outcome"] == "failed"


def test_failed_session_refuses_decision_batch(ledger, tmp_path):
    scout_id = seed_scout(ledger, tmp_path)
    seed_session(ledger, tmp_path, scout_id, "session")
    running = ledger.get_triage_session("session")
    with pytest.raises(ValueError, match="require a succeeded session"):
        ledger.finish_triage_session(
            "session", outcome="failed", error="failed", decisions=[], **USAGE
        )
    assert ledger.get_triage_session("session") == running
