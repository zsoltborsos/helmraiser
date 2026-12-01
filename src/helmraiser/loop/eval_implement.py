"""``eval implement``: queue the tasks of a past experiment again, each pinned to the
base commit its pair started from, in a separate eval data directory.

A live experiment started in that directory then runs each task as a pair, picked
blind with ``pick --no-deliver``, and ``experiment report`` scores it. Nothing in
the eval directory touches the main ledger: the source ledger is only read.

Each task gets a local branch ``helmraiser-replay/<name>/<id>`` at its recorded base
commit, and its snapshot (the task as dispatched, before any arm) is queued with
``base:`` set to that branch and no ``depends_on``.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from helmraiser.code_snapshot import without_snapshot
from helmraiser.ledger.db import Ledger
from helmraiser.ledger.rundir import RunDir
from helmraiser.task.loader import parse_task, render_task

BRANCH_PREFIX = "helmraiser-replay"
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class ReplayPrepError(ValueError):
    """The replay cannot be prepared; the message says why."""


@dataclass(frozen=True)
class ReplayTask:
    task_id: str
    project: Path
    base_commit: str
    branch: str
    snapshot: str


def replay_branch(name: str, task_id: str) -> str:
    """The local branch a replayed task starts from."""
    short = task_id.rsplit(":", 1)[-1]
    return f"{BRANCH_PREFIX}/{name}/{short}"


def _git(project: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(project),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env=without_snapshot(os.environ),
    )


def experiment_tasks(
    source: Ledger, source_data_dir: Path, experiment: str, name: str
) -> list[ReplayTask]:
    """The tasks of ``experiment``'s pairs in ``source``, in pair order: each with the
    base commit and dispatched snapshot of a run of its pair that recorded both."""
    row = source.get_experiment(experiment)
    if row is None:
        raise ReplayPrepError(f"no experiment named {experiment}")
    tasks: list[ReplayTask] = []
    for pair in source.experiment_pairs(int(row["id"])):
        task_id = str(pair["task_id"])
        found: ReplayTask | None = None
        for key in ("run_x", "run_y"):
            run = source.get_run(str(pair[key])) if pair[key] else None
            if run is None or not run["base_commit"]:
                continue
            task_md = RunDir(str(run["run_id"]), source_data_dir).task_md
            if not task_md.is_file():
                continue
            found = ReplayTask(
                task_id=task_id,
                project=Path(str(run["project"])),
                base_commit=str(run["base_commit"]),
                branch=replay_branch(name, task_id),
                snapshot=task_md.read_text(encoding="utf-8"),
            )
            break
        if found is None:
            raise ReplayPrepError(f"task {task_id}: no run of its pair has a base and snapshot")
        tasks.append(found)
    return tasks


def pin_branch(task: ReplayTask) -> str:
    """Create the task's replay branch at its base commit: ``created``, or ``kept``
    when it already points there. Refused when it points anywhere else."""
    current = _git(task.project, "rev-parse", "--verify", "--quiet", f"refs/heads/{task.branch}")
    if current.returncode == 0:
        if current.stdout.strip() == task.base_commit:
            return "kept"
        raise ReplayPrepError(
            f"branch {task.branch} in {task.project} exists at another commit "
            f"({current.stdout.strip()[:12]}, not {task.base_commit[:12]})"
        )
    made = _git(task.project, "branch", "--no-track", task.branch, task.base_commit)
    if made.returncode:
        raise ReplayPrepError(f"git branch {task.branch} failed: {made.stderr.strip()}")
    return "created"


def queue_replay(task: ReplayTask, target: Ledger, tasks_dir: Path, config: dict[str, Any]) -> str:
    """Queue ``task`` in ``target`` from its branch; the file is written to
    ``tasks_dir``. Returns the queued task id."""
    source_path = tasks_dir / f"{task.task_id.rsplit(':', 1)[-1]}.md"
    spec = parse_task(task.snapshot, source_path, config)
    if spec.project.resolve() != task.project.resolve():
        raise ReplayPrepError(f"task {task.task_id}: its snapshot names another project")
    spec = replace(spec, status="queued", base=task.branch, depends_on=())
    document = render_task(spec)
    tasks_dir.mkdir(parents=True, exist_ok=True)
    source_path.write_text(document, encoding="utf-8")
    return target.upsert_task(spec, document)


def check_name(name: str) -> None:
    if not _NAME.match(name):
        raise ReplayPrepError(f"name {name!r}: use letters, digits, '.', '_' or '-'")
