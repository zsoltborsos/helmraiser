"""Queue proved scout drafts, never approve or land their runs."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from time import time
from typing import Any

from markdown_it import MarkdownIt

from helmraiser.ledger.db import TERMINAL_RUN_STATUSES, Ledger
from helmraiser.ledger.rundir import RunDir
from helmraiser.loop.intake import _acceptance_commit, _acceptance_ref
from helmraiser.loop.reworks import is_rebase_only
from helmraiser.loop.scout_state import (
    configured_focus_projects,
    configured_paused_projects,
    draft_staleness,
)
from helmraiser.project_notes import inside_without_symlinks, read_project_notes
from helmraiser.task.loader import TaskLoadError, parse_task
from helmraiser.task.model import TaskSpec
from helmraiser.task.structural import is_test_file
from helmraiser.utils.markdown import parse_frontmatter

_WEEK = 7 * 86400

_DOC_EXCLUDED_NAMES = {
    "tasks.md",
    "current_state.md",
    "status.md",
    "known-issues.md",
    "agents.md",
    "claude.md",
    "skill.md",
}
_DOC_EXCLUDED_DIRS = {"skills", ".claude", ".github"}
_STALE = "draft files changed since the scout"
_UNKNOWN_BASE = "could not verify files at the scout commit and current base"
_CHANGED_DRAFT = "draft changed since triage started"


class _Ineligible(Exception):
    """A refusal safe to show to the person deciding on a draft."""


def _project_check(repo: Path, ledger: Ledger, config: dict[str, Any]) -> dict[str, Any]:
    scout = config["routing"]["scout"]
    settings = scout["auto_queue"]
    if repo not in {Path(project).resolve() for project in settings["projects"]}:
        raise _Ineligible("project is not enabled for automatic queueing")
    if scout["triage"] is not True:
        raise _Ineligible("triage is off")
    if repo not in configured_focus_projects(config):
        raise _Ineligible("project is not a focus project")
    if repo in configured_paused_projects(config):
        raise _Ineligible("project scouting is paused")
    if ledger.is_paused() is not None:
        raise _Ineligible("queue is paused")
    notes = read_project_notes(repo)
    if notes is not None and not notes.truncated:
        tokens = MarkdownIt("commonmark").parse(notes.text)
        if any(
            token.type == "heading_open"
            and token.level == 0
            and content.content.startswith("Direction")
            for token, content in zip(tokens, tokens[1:], strict=False)
        ):
            return settings
    raise _Ineligible("project notes have no readable Direction heading")


@dataclass(frozen=True)
class _Draft:
    spec: TaskSpec
    text: str
    lens: str
    commit: str
    candidate: object
    updated_at: float


def _read_draft(
    repo: Path, ledger: Ledger, config: dict[str, Any], task_id: str, scout_id: str
) -> _Draft:
    task = ledger.get_task(task_id)
    if not task or task["status"] != "draft" or task["project"] != str(repo):
        raise _Ineligible("task is no longer a draft in this project")
    draft = ledger.get_scout_draft(task_id)
    scout = ledger.get_scout(scout_id)
    if not draft or draft["scout_id"] != scout_id or not scout or scout["project"] != str(repo):
        raise _Ineligible("task does not belong to this scout")
    source = Path(task["source_path"])
    if (
        not source.is_relative_to(repo)
        or ".." in (relative := source.relative_to(repo)).parts
        or not inside_without_symlinks(repo, source, relative)
        or not source.is_file()
    ):
        raise _Ineligible("draft source is not a regular file in the project")
    try:
        text = source.read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise _Ineligible("draft source could not be read") from exc
    if text != task["snapshot"]:
        raise _Ineligible("draft file does not match the ledger snapshot")
    try:
        spec = parse_task(text, source, config)
    except TaskLoadError as exc:
        raise _Ineligible("draft could not be read as a task") from exc
    if spec.status != "draft" or spec.task_id != task_id or spec.project != repo:
        raise _Ineligible("draft identity does not match the ledger")
    return _Draft(
        spec, text, scout["lens"], scout["head_commit"], draft["candidate"], task["updated_at"]
    )


def _kind_check(draft: _Draft, settings: dict[str, Any]) -> None:
    if draft.lens not in ("tests", "docs") or draft.lens not in settings["kinds"]:
        raise _Ineligible("draft kind is not enabled for automatic queueing")
    if draft.lens == "tests" and not draft.spec.title.startswith("False picture:"):
        raise _Ineligible("test draft is not labelled False picture:")


def _literal_path(path: str) -> bool:
    value = PurePosixPath(path)
    return bool(
        value.parts
        and not value.is_absolute()
        and ".." not in value.parts
        and value.as_posix() == path
        and not any(char in path for char in "*?[]\0")
    )


def _path_check(repo: Path, lens: str, commit: str, paths: tuple[str, ...] | None) -> None:
    if not paths or not all(_literal_path(path) for path in paths):
        raise _Ineligible("scope must contain only literal file paths")
    for path in paths:
        file = PurePosixPath(path)
        if lens == "tests" and not is_test_file(file.name):
            raise _Ineligible("test draft scope contains a non-test file")
        if lens == "docs" and (
            file.suffix.lower() not in (".md", ".markdown")
            or file.name.lower() in _DOC_EXCLUDED_NAMES
            or any(part.lower() in _DOC_EXCLUDED_DIRS for part in file.parts[:-1])
        ):
            raise _Ineligible("document draft scope contains an ineligible file")
    _require_base_files(repo, commit, paths)


def _git(repo: Path, *args: str) -> bytes:
    try:
        return subprocess.run(
            ["git", "--literal-pathspecs", *args],
            cwd=repo,
            capture_output=True,
            check=True,
            timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise _Ineligible(_UNKNOWN_BASE) from exc


def _require_base_files(repo: Path, commit: str, paths: tuple[str, ...]) -> None:
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise _Ineligible(_UNKNOWN_BASE)
    entries = _git(repo, "ls-tree", "-z", "--full-tree", f"{commit}^{{commit}}", "--", *paths)
    regular = set()
    for entry in entries.split(b"\0"):
        mode, _, name = entry.partition(b"\t")
        if mode.startswith((b"100644 blob ", b"100755 blob ")):
            regular.add(os.fsdecode(name))
    if not regular.issuperset(paths):
        raise _Ineligible("scope includes a path that was not a regular file at the scout commit")


def _size_risk_check(spec: TaskSpec) -> None:
    if spec.extra.get("size") != "S":
        raise _Ineligible("draft is not size S")
    if spec.risk != "normal":
        raise _Ineligible("draft does not explicitly have normal risk")


def _base_commit(spec: TaskSpec) -> str:
    try:
        return _acceptance_commit(spec.project, _acceptance_ref(spec))
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise _Ineligible(_UNKNOWN_BASE) from exc


def _staleness_check(ledger: Ledger, draft: _Draft, base: str, paths: tuple[str, ...]) -> None:
    candidate = draft.candidate
    if not isinstance(candidate, dict):
        raise _Ineligible("could not verify the draft's citations")
    premise = set(paths)
    for field in ("files", "evidence"):
        entries = candidate.get(field)
        if not isinstance(entries, list):
            raise _Ineligible("could not verify the draft's citations")
        for entry in entries:
            if not isinstance(entry, str):
                raise _Ineligible("could not verify the draft's citations")
            if field == "evidence":
                entry, _, line = entry.rpartition(":")
                if not line.isdecimal():
                    raise _Ineligible("could not verify the draft's citations")
            if not _literal_path(entry):
                raise _Ineligible("could not verify the draft's citations")
            premise.add(entry)
    repo = draft.spec.project
    if cited_only := premise.difference(paths):
        _require_base_files(repo, draft.commit, tuple(sorted(cited_only)))
    stale = draft_staleness(ledger, draft.spec.task_id)
    if stale is None:
        raise _Ineligible(_UNKNOWN_BASE)
    if stale or _git(
        repo,
        "diff",
        "--name-only",
        "--no-renames",
        "--no-ext-diff",
        "-z",
        draft.commit,
        base,
        "--",
        *sorted(premise),
    ):
        raise _Ineligible(_STALE)


def _triage_check(ledger: Ledger, draft: _Draft, scout_id: str, session_id: str) -> None:
    project = str(draft.spec.project)
    session = ledger.get_triage_session(session_id)
    if not session or (
        session["project"] != project
        or session["scout_id"] != scout_id
        or session["outcome"] != "succeeded"
    ):
        raise _Ineligible("left for a person")
    if draft.updated_at > session["started_at"]:
        raise _Ineligible(_CHANGED_DRAFT)
    if not any(
        row["task_id"] == draft.spec.task_id
        and row["session_id"] == session_id
        and row["decision"] == "queue"
        for row in ledger.triage_decisions(project=project)
    ):
        raise _Ineligible("left for a person")


def _automatic_snapshot(text: str) -> bool:
    parsed = parse_frontmatter(text)
    if parsed.get("error") or not parsed["frontmatter"].get("id"):
        raise _Ineligible("could not read task history for weekly limits")
    return parsed["frontmatter"].get("queued_by") == "helmraiser"


def _automatic_run(data_dir: Path, run_id: str) -> bool:
    path = RunDir(run_id, data_dir).task_md
    if not path.is_file() or path.is_symlink():
        raise _Ineligible("could not read run task snapshot for weekly limits")
    try:
        return _automatic_snapshot(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        raise _Ineligible("could not read run task snapshot for weekly limits") from exc


def _bad_run(ledger: Ledger, run_id: str, oldest: float, now: float) -> bool:
    if any(
        row["decision"] == "rejected" and oldest <= row["decided_at"] <= now
        for row in ledger.approvals(run_id)
    ):
        return True
    for event in ledger.events(run_id, types=("run_end", "rework_requested")):
        if oldest <= event["ts"] <= now:
            payload = event["payload"]
            if not isinstance(payload, dict):
                raise _Ineligible("could not read run outcomes for weekly limits")
            if event["type"] == "rework_requested" and not is_rebase_only(payload):
                return True
            if event["type"] == "run_end":
                if not isinstance(payload.get("status"), str):
                    raise _Ineligible("could not read run outcomes for weekly limits")
                if payload["status"] == "failed":
                    return True
    return False


def _ledger_check(ledger: Ledger, project: str, data_dir: Path, settings: dict[str, Any]) -> None:
    now = time()
    oldest = now - _WEEK
    with ledger.read_snapshot():
        if ledger.active_experiment() is not None:
            raise _Ineligible("an experiment is active")
        tasks = ledger.list_tasks(project=project)
        runs = ledger.list_runs(project=project)
        automatic_tasks = set()
        for task in tasks:
            if _automatic_snapshot(task["snapshot"]):
                automatic_tasks.add(task["task_id"])
                if task["status"] in {"queued", "running", "resuming", "awaiting_approval"}:
                    raise _Ineligible("another automatic task is unfinished")
        automatic_runs = []
        for run in runs:
            if _automatic_run(data_dir, run["run_id"]):
                if run["status"] not in TERMINAL_RUN_STATUSES:
                    raise _Ineligible("another automatic task is unfinished")
                automatic_runs.append(run["run_id"])
                automatic_tasks.add(run["task_id"])
        weekly_tasks = {
            task["task_id"]
            for task in tasks
            if task["task_id"] in automatic_tasks
            and task["queued_at"] is not None
            and oldest <= task["queued_at"] <= now
        }
        limit = settings["max_per_week"]
        if len(weekly_tasks) >= limit:
            raise _Ineligible(f"weekly task limit reached ({len(weekly_tasks)} of {limit})")
        costs = [run["cost_usd"] for run in runs if run["task_id"] in weekly_tasks]
        if any(
            not isinstance(cost, (int, float)) or not 0 <= cost < float("inf") for cost in costs
        ):
            raise _Ineligible("could not read run costs for weekly limits")
        cost = sum(costs)
        limit = settings["max_cost_usd_per_week"]
        if cost >= limit:
            raise _Ineligible(f"weekly run cost limit reached (${cost:g} of ${limit:g})")
        bad = sum(_bad_run(ledger, run_id, oldest, now) for run_id in automatic_runs)
        limit = settings["max_bad_runs_per_week"]
        if bad >= limit:
            raise _Ineligible(f"weekly bad run limit reached ({bad} of {limit})")
