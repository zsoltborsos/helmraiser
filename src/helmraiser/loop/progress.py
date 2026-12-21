"""Read-only project progress from the ledger and the primary checkout."""

from __future__ import annotations

import os
import re
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from helmraiser.ledger.db import TERMINAL_RUN_STATUSES, Ledger
from helmraiser.loop.report import parse_since
from helmraiser.utils.markdown import parse_frontmatter

_LANDING_EVENTS = ("land", "rework_requested", "landed_outside")


class ProgressProjectError(ValueError):
    """The supplied path has no usable primary checkout."""


def _git(project: Path, *args: str) -> bytes | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=project,
            env={**os.environ, "LC_ALL": "C", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"},
            capture_output=True,
            check=True,
            timeout=30,
        ).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _primary_checkout(project: Path) -> Path:
    try:
        output = _git(project.expanduser(), "worktree", "list", "--porcelain", "-z")
        first = (output or b"").split(b"\0", 1)[0]
        if first.startswith(b"worktree "):
            primary = Path(os.fsdecode(first.removeprefix(b"worktree ")))
            if primary.is_absolute():
                primary = primary.resolve(strict=True)
                if _git(primary, "rev-parse", "--show-toplevel") == os.fsencode(primary) + b"\n":
                    return primary
    except (OSError, RuntimeError, ValueError):
        pass
    raise ProgressProjectError(f"cannot use the primary Git checkout for {project}")


def _source(frontmatter: dict[str, Any]) -> str:
    source = frontmatter.get("source")
    return "scout" if isinstance(source, str) and source.startswith("scout") else "manual"


def _goal(body: str) -> str:
    heading = re.search(r"(?m)^##[ \t]+Goal[ \t]*\r?$", body)
    if heading is None:
        return ""
    paragraph = []
    for line in body[heading.end() :].strip().splitlines():
        line = line.strip()
        if not line or re.match(r"^#{1,6}(?:\s|$)", line):
            break
        paragraph.append(line)
    return " ".join(paragraph)[:400]


def _landed_at(run: dict[str, Any], events: list[dict[str, Any]]) -> float | None:
    if run["status"] != "landed":
        return None
    if run["delivery"] == "pr":
        last = next((e for e in reversed(events) if e["type"] in _LANDING_EVENTS), None)
        if last is not None and (
            last["type"] == "landed_outside"
            or (last["type"] == "land" and last["payload"].get("result") == "merged")
        ):
            return float(last["ts"])
        return None
    # record-landed keeps the failed or aborted run's original end time.
    outside = next((e for e in reversed(events) if e["type"] == "landed_outside"), None)
    timestamp = outside["ts"] if outside is not None else run["ended_at"]
    return float(timestamp) if timestamp is not None else None


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=UTC).isoformat()


def build_progress(
    ledger: Ledger, project: Path, *, since: str = "24h", now: float | None = None
) -> dict[str, Any]:
    """Summarize a project's work over an inclusive UTC window and its current in-flight runs."""
    now = time.time() if now is None else now
    cutoff = now - parse_since(since)
    window = {"since": since, "from": _iso(cutoff), "to": _iso(now)}
    primary = _primary_checkout(project)
    project_key = str(primary)
    landed: list[tuple[float, dict[str, Any]]] = []
    in_flight: list[dict[str, Any]] = []
    with ledger.read_snapshot():
        tasks = {}
        for task in ledger.list_tasks(project=project_key):
            parsed = parse_frontmatter(task["snapshot"])
            tasks[task["task_id"]] = {
                "title": task["title"] or task["task_id"],
                "source": _source(parsed["frontmatter"]),
                "why": _goal(parsed["body"]),
            }
        runs = ledger.list_runs(project=project_key)
        for run in sorted(runs, key=lambda r: (-r["started_at"], r["run_id"])):
            run_id, task_id, status = run["run_id"], run["task_id"], run["status"]
            task_data = tasks.get(task_id) or {"title": task_id, "source": _source({}), "why": ""}
            entry = {"run_id": run_id, "title": task_data["title"], "source": task_data["source"]}
            if status not in TERMINAL_RUN_STATUSES:
                pending = ledger.pending_approval(run_id)
                in_flight.append(
                    {**entry, "status": status, "pending": pending and pending["kind"]}
                )
            elif status == "landed":
                events = ledger.events(run_id, types=(*_LANDING_EVENTS, "review_feedback"))
                timestamp = _landed_at(run, events)
                if timestamp is not None and cutoff <= timestamp <= now:
                    landed.append(
                        (
                            timestamp,
                            {
                                **entry,
                                "task_id": task_id,
                                "why": task_data["why"],
                                "cost_usd": round(float(run["cost_usd"] or 0.0), 4),
                                "review_rounds": sum(
                                    e["type"] == "review_feedback" for e in events
                                ),
                                "pr_url": run["pr_url"],
                                "files_changed": None,
                                "insertions": None,
                                "deletions": None,
                            },
                        )
                    )

    landed.sort(key=lambda item: (-item[0], item[1]["run_id"]))
    return {
        "project": project_key,
        "window": window,
        "headline": {"runs_landed": len(landed), "runs_in_flight": len(in_flight)},
        "landed": [entry for _, entry in landed],
        "in_flight": in_flight,
        "drafts": {"reported": [], "dropped": []},
        "other_commits": [],
        "plan": {},
    }
