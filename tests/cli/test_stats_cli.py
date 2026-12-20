"""CLI stats opens only an existing, supported ledger and never mutates it."""

import json
import re
import sqlite3
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from helmraiser.cli import app
from helmraiser.ledger.db import Ledger
from tests.cli.test_status_report_log import seed_run, seed_task
from tests.loop.test_scout_triage import seed_draft, seed_scout, verdict

runner = CliRunner()


def test_json_read_only(tmp_path, monkeypatch):
    monkeypatch.setattr("helmraiser.loop.stats.load_config", lambda: {})
    db = tmp_path / "helmraiser.db"
    with Ledger(db):
        pass
    before = db.read_bytes()
    files = set(tmp_path.rglob("*"))
    with sqlite3.connect(db) as conn:
        rows = list(conn.iterdump())
    for args in [[], ["--since", "all"], ["--project", str(tmp_path / "missing")]]:
        result = runner.invoke(app, ["stats", "--data-dir", str(tmp_path), "--json", *args])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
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
            "latency",
            "scouts",
            "triage",
            "maintenance",
            "weekly",
        }
        assert data["runs"]["overall"]["landed"] == 0
        assert data["triage"] == []
        assert data["window"]["since"] == ("all" if "all" in args else "7d")
        if "--project" in args:
            assert data["window"]["project"] == str((tmp_path / "missing").resolve())
            assert all(r["scheduling_error"] for r in data["scouts"])
    with sqlite3.connect(db) as conn:
        assert rows == list(conn.iterdump())
    assert db.read_bytes() == before
    # SQLite read-only WAL readers may create shared-memory sidecars, not data.
    assert (
        set(tmp_path.rglob("*")) - {tmp_path / "helmraiser.db-wal", tmp_path / "helmraiser.db-shm"}
        == files
    )
    human = runner.invoke(app, ["stats", "--data-dir", str(tmp_path)])
    assert human.exit_code == 0
    assert "landed=0" in human.output and "$0.00" in human.output


def test_stats_breakdown_cli_human_empty(tmp_path, monkeypatch):
    monkeypatch.setattr("helmraiser.loop.stats.load_config", lambda: {})
    with Ledger(tmp_path / "helmraiser.db"):
        pass
    result = runner.invoke(app, ["stats", "--data-dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[0] == "Stats (7d)"
    assert "landed=0" in result.output
    assert "pair_rejected=0" in result.output
    assert "Cost: $0.00" in result.output
    assert "Review:" in result.output
    assert "Failures: none" in result.output
    assert "Scout cohorts:" in result.output
    assert "Triage:" not in result.output


def test_stats_sections_cli_empty(tmp_path, monkeypatch):
    monkeypatch.setattr("helmraiser.loop.stats.load_config", lambda: {})
    with Ledger(tmp_path / "helmraiser.db"):
        pass
    args = ["stats", "--data-dir", str(tmp_path)]
    result = runner.invoke(app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["reworks"]["tripwire"]["runs"] == 0
    assert data["scope_requests"]["total"] == 0
    assert data["remote_hosts"]["peak_busy_slots"] == 0

    human = runner.invoke(app, args)
    assert human.exit_code == 0, human.output
    reworks, scope, remote = (
        human.output.index(s) for s in ("Reworks:", "Scope requests:", "Remote hosts:")
    )
    assert reworks < scope < remote
    assert "tripwire (>=2) runs=0" in human.output[reworks:scope]
    assert "Scope requests: total=0" in human.output
    assert (
        "Remote hosts: remote=0, fallback-local=0, peak busy slots=0, drop failures=0"
        in human.output
    )


@pytest.mark.parametrize("populated", [False, True])
def test_stats_cli_severe_note_json_and_text(tmp_path, monkeypatch, populated):
    now = 1767614400.0
    monkeypatch.setattr("helmraiser.loop.stats.load_config", lambda: {})
    monkeypatch.setattr("helmraiser.loop.stats.time", SimpleNamespace(time=lambda: now))
    with Ledger(tmp_path / "helmraiser.db") as ledger:
        if populated:
            task = seed_task(ledger, tmp_path / "repo")
            with monkeypatch.context() as patch:
                patch.setattr("helmraiser.ledger.db.time", SimpleNamespace(time=lambda: now - 10))
                for rid, note in (("noted", "Reason"), ("historical", None)):
                    seed_run(ledger, task, rid, "landed", started_at=now - 60)
                    ledger.append_event(
                        rid,
                        "helmraiser",
                        "review_verdict",
                        {"verdict": "concerns", "findings": [{"severity": "severe"}]},
                    )
                    ledger.record_approval(rid, "merge", "approved", note)

    args = ["stats", "--data-dir", str(tmp_path)]
    result = runner.invoke(app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    count = int(populated)
    assert json.loads(result.stdout)["severe_approvals"] == {
        "approvals": 2 * count,
        "with_note": count,
        "without_note": count,
    }
    human = runner.invoke(app, args)
    assert human.exit_code == 0, human.output
    assert (
        f"Severe approvals: total={2 * count}, with note={count}, without note={count}"
        in human.output.splitlines()
    )


def test_triage_stats_cli_json_and_text(tmp_path, monkeypatch):
    now = 1767614400.0
    repo, other = tmp_path / "a-repo", tmp_path / "b-repo"
    monkeypatch.setattr("helmraiser.loop.stats.load_config", lambda: {})
    monkeypatch.setattr("helmraiser.loop.stats.time", SimpleNamespace(time=lambda: now))
    triage_reason = "Should queue.\nWorth fixing."
    owner_reason = "Wrong premise.\nAlready fixed."
    with Ledger(tmp_path / "helmraiser.db") as ledger:
        scout = seed_scout(
            ledger, repo, lens="docs", started_at=now - 100, outcome="succeeded", cost_usd=0.5
        )
        ledger.mark_idle_scout(scout, str(repo), "head", now - 100)
        dropped = seed_draft(
            ledger,
            repo,
            scout,
            "wrong",
            status="dropped",
            metadata="drop_class: wrong\ndrop_reason: |-\n  Wrong premise.\n  Already fixed.\n",
        )
        queued = seed_draft(ledger, repo, scout, "queued", status="queued")
        reported = seed_draft(ledger, repo, scout, "reported", status="reported")
        pending = seed_draft(ledger, repo, scout, "pending")
        other_scout = seed_scout(ledger, other, "other-scout", started_at=now - 100)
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
                    "started_at": now - 10,
                    "outcome": "succeeded",
                    "cost_usd": cost,
                }
            )
        ledger.record_triage_decisions(
            "judged",
            [
                verdict(dropped, decision="queue", reason=triage_reason),
                verdict(queued, decision="drop", reason="No gain."),
                verdict(reported),
                verdict(pending),
            ],
        )

    args = ["stats", "--data-dir", str(tmp_path)]
    result = runner.invoke(app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    populated, empty = json.loads(result.stdout)["triage"]
    assert populated["queue_on_wrong"] == populated["undecided"] == populated["agreed"] == 1
    assert populated["agreement_rate"] == 0.333
    assert empty["agreement_rate"] is None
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
        f"Triage: {repo} agreed=1/3 (33%) queue-on-wrong=1 undecided=1 sessions=1 "
        "(failed 0) cost=$1.25",
        *sorted(
            [
                f"  {dropped}: triage queue — Should queue. Worth fixing. "
                "| owner drop/wrong — Wrong premise. Already fixed.",
                f"  {queued}: triage drop — No gain. | owner queue — (no reason)",
            ]
        ),
        f"Triage: {other} agreed=0/0 (-) queue-on-wrong=0 undecided=0 sessions=1 "
        "(failed 0) cost=$0.00",
    ]
    assert lines[start + 4] == f"Idle maintenance: {repo} idle_hours=0.00 scouts=1"


def test_maintenance_stats_cli_output(tmp_path, monkeypatch):
    now = 1767614400.0
    project = str(tmp_path / "repo")
    monkeypatch.setattr("helmraiser.loop.stats.load_config", lambda: {})
    monkeypatch.setattr("helmraiser.loop.stats.time", SimpleNamespace(time=lambda: now))
    with Ledger(tmp_path / "helmraiser.db") as ledger:
        ledger.create_scout(
            {
                "id": "idle-docs",
                "project": project,
                "lens": "docs",
                "model": "fake",
                "started_at": now - 600,
                "ended_at": now - 500,
                "outcome": "succeeded",
                "report_path": "unused",
                "cost_usd": 1.0,
            }
        )
        ledger.mark_idle_scout("idle-docs", project, "head", now - 600)
        ledger.add_idle_seconds(project, now - 60, 1800)
        ledger.add_idle_seconds(str(tmp_path / "other"), now - 60, 3600)

    args = ["stats", "--data-dir", str(tmp_path), "--since", "all", "--project", project]
    result = runner.invoke(app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["window"]["project"] == project
    assert data["window"]["since"] == "all"
    assert set(data["maintenance"]) == {"projects", "lenses"}
    assert data["maintenance"]["projects"] == [
        {
            "project": project,
            "idle_hours_available": 0.5,
            "idle_scouts": 1,
            "succeeded": 1,
            "failed": 0,
            "running": 0,
            "drafts_written": 0,
            "scout_cost_usd": 1.0,
        }
    ]
    (lens,) = data["maintenance"]["lenses"]
    assert lens["project"] == project and lens["lens"] == "docs" and lens["idle_scouts"] == 1
    assert lens["first_review"] == {"reviewed": 0, "passed": 0, "rate": None}
    assert lens["cost_per_landed_usd"] is None

    human = runner.invoke(app, args)
    assert human.exit_code == 0, human.output
    assert human.output.splitlines()[-3:] == [
        "Scout cohorts: 7; weekly buckets: 1",
        f"Idle maintenance: {project} idle_hours=0.50 scouts=1",
        "  docs: scouts=1 drafts=0 queued_ever=0 landed=0 dropped=0 "
        "(wrong=0, unwanted=0, duplicate=0, unusable=0, unclassified=0) "
        "first-review pass=0/0 cost per landed=n/a",
    ]


def test_invalid_and_missing(tmp_path):
    bad = runner.invoke(app, ["stats", "--since", "2d", "--data-dir", str(tmp_path)])
    assert bad.exit_code == 2
    assert not (tmp_path / "helmraiser.db").exists()
    missing = runner.invoke(app, ["stats", "--data-dir", str(tmp_path), "--json"])
    assert missing.exit_code == 1
    assert "cannot read ledger" in missing.output
    assert not (tmp_path / "helmraiser.db").exists()


def test_old_ledger(tmp_path):
    with Ledger(tmp_path / "helmraiser.db"):
        pass
    with sqlite3.connect(tmp_path / "helmraiser.db") as conn:
        conn.execute("PRAGMA user_version=10")
    result = runner.invoke(app, ["stats", "--data-dir", str(tmp_path)])
    assert result.exit_code == 1
    with sqlite3.connect(tmp_path / "helmraiser.db") as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 10


def test_help():
    result = runner.invoke(app, ["stats", "--help"], env={"COLUMNS": "120"})
    assert result.exit_code == 0
    text = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    for option in ["--since", "--project", "--json", "--data-dir", "90d", "all"]:
        assert option in text
