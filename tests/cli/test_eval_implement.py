"""``eval implement`` queues a past experiment's tasks in an eval data dir, each on a
branch at the base commit its pair started from."""

import json
import subprocess
from pathlib import Path

from typer.testing import CliRunner

from helmraiser.cli import app
from helmraiser.ledger.db import Ledger
from helmraiser.ledger.rundir import RunDir
from helmraiser.task.loader import parse_task
from tests.ledger.test_db import run_row

runner = CliRunner()


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def snapshot(project: Path, task_id: str) -> str:
    return (
        "---\n"
        f"id: {task_id}\n"
        "title: A replayed task\n"
        f"project: {project}\n"
        "status: done\n"
        "base: main\n"
        "depends_on: [earlier-task]\n"
        "verify:\n- name: true\n  run: 'true'\n"
        "---\n\nDo the thing.\n"
    )


def seed(source_dir: Path, project: Path) -> tuple[str, str]:
    """A source ledger with an ended experiment and one pair; returns the task id and
    the base commit its run X recorded, which is older than main's tip."""
    base_commit = git(project, "rev-parse", "HEAD")
    (project / "later.txt").write_text("later\n")
    git(project, "add", "later.txt")
    git(project, "commit", "-qm", "later")
    with Ledger(source_dir / "helmraiser.db") as ledger:
        experiment = ledger.start_experiment(
            "old", {"A": {"skills": "default"}, "B": {"skills": "none"}}, quota_brake=0.9
        )
        text = snapshot(project, "t1")
        spec = parse_task(text, project / "t1.md", {})
        task_id = ledger.upsert_task(spec, text)
        pair_id = ledger.create_pair(experiment, task_id, "A", "B")
        ledger.create_run(
            {**run_row("run-x", task_id, str(project), "landed"), "base_commit": base_commit}
        )
        with ledger._write() as conn:
            conn.execute("UPDATE pairs SET run_x = ? WHERE id = ?", ("run-x", pair_id))
        task_md = RunDir("run-x", source_dir).task_md
        task_md.parent.mkdir(parents=True)
        task_md.write_text(text)
        ledger.end_experiment(experiment, "end_pairs")
    return task_id, base_commit


def test_queues_each_task_on_a_branch_at_its_recorded_base(tmp_project, tmp_path):
    source_dir = tmp_path / "source"
    out = tmp_path / "eval"
    task_id, base_commit = seed(source_dir, tmp_project)

    result = runner.invoke(
        app,
        ["eval", "implement", "old", "--out", str(out), "--name", "r1"]
        + ["--data-dir", str(source_dir), "--json"],
    )

    assert result.exit_code == 0, result.output
    queued = json.loads(result.output)["queued"]
    assert [q["task_id"] for q in queued] == [task_id]
    assert queued[0]["branch"] == "helmraiser-replay/r1/t1"
    assert queued[0]["branch_status"] == "created"
    assert git(tmp_project, "rev-parse", "helmraiser-replay/r1/t1") == base_commit
    with Ledger(out / "helmraiser.db", read_only=True) as ledger:
        row = ledger.get_task(task_id)
    assert row is not None and row["status"] == "queued"
    text = str(row["snapshot"])
    assert "base: helmraiser-replay/r1/t1" in text
    assert "depends_on" not in text and "earlier-task" not in text
    with Ledger(source_dir / "helmraiser.db", read_only=True) as ledger:
        source_row = ledger.get_task(task_id)  # the source ledger is only read
    assert source_row is not None and source_row["status"] == "done"

    again = runner.invoke(
        app,
        ["eval", "implement", "old", "--out", str(out), "--name", "r1"]
        + ["--data-dir", str(source_dir), "--json"],
    )
    assert again.exit_code == 0, again.output
    assert json.loads(again.output)["queued"][0]["branch_status"] == "kept"


def test_refuses_a_branch_at_another_commit(tmp_project, tmp_path):
    source_dir = tmp_path / "source"
    seed(source_dir, tmp_project)
    git(tmp_project, "branch", "helmraiser-replay/r1/t1", "main")

    result = runner.invoke(
        app,
        ["eval", "implement", "old", "--out", str(tmp_path / "eval"), "--name", "r1"]
        + ["--data-dir", str(source_dir)],
    )

    assert result.exit_code == 1
    assert "exists at another commit" in result.output


def test_refuses_an_unknown_experiment_and_the_source_dir(tmp_project, tmp_path):
    source_dir = tmp_path / "source"
    seed(source_dir, tmp_project)
    common = ["--name", "r1", "--data-dir", str(source_dir)]

    unknown = runner.invoke(
        app, ["eval", "implement", "nope", "--out", str(tmp_path / "e"), *common]
    )
    same = runner.invoke(app, ["eval", "implement", "old", "--out", str(source_dir), *common])

    assert unknown.exit_code == 2 and "no experiment named nope" in unknown.output
    assert same.exit_code == 2 and "must not be the source data dir" in same.output
