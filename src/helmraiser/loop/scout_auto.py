"""Queue proved scout drafts, never approve or land their runs."""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import subprocess
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from math import isfinite
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from time import time
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict, cast

from helmraiser.config import load_config, scout_auto_queue_enabled
from helmraiser.ledger.db import TERMINAL_RUN_STATUSES, Ledger
from helmraiser.ledger.rundir import RunDir
from helmraiser.loop.intake import (
    Refused,
    _acceptance_commit,
    _acceptance_ref,
    _acceptance_steps,
    check_acceptance,
    prepare,
    queue,
    queued_scope,
)
from helmraiser.loop.reworks import is_rebase_only
from helmraiser.loop.scout_state import (
    configured_focus_projects,
    configured_paused_projects,
    draft_staleness,
)
from helmraiser.loop.spend import WEEK_SECONDS, caps_enforcement, never_startable
from helmraiser.project_notes import inside_without_symlinks, read_project_notes
from helmraiser.task.loader import TaskLoadError, parse_task
from helmraiser.task.model import TaskSpec, VerifyStep
from helmraiser.task.project import load_project_defaults
from helmraiser.task.structural import _RELATED_SOURCE_SUFFIXES, is_test_file
from helmraiser.utils.markdown import parse_frontmatter

if TYPE_CHECKING:
    from helmraiser.loop.scout import ScoutOutcome

_DOC_EXCLUDED_NAMES = {
    "tasks.md",
    "current_state.md",
    "status.md",
    "known-issues.md",
    "agents.md",
    "claude.md",
    "claude.local.md",
    "skill.md",
}
_DOC_EXCLUDED_DIRS = {"skills", ".claude", ".pi", ".helmraiser", ".github"}
_STALE = "draft files changed since the scout"
_UNKNOWN_BASE = "could not verify files at the scout commit and current base"
_CHANGED_DRAFT = "draft changed since triage started"
_PASS_BUSY = "another automatic queueing pass is running"
_SCOUTING_PAUSED = "project scouting is paused"
_QUEUE_PAUSED = "queue is paused"
_ACTIVE_EXPERIMENT = "an experiment is active"
_UNFINISHED_TASK = "another automatic task is unfinished"
_WEEKLY_TASK_LIMIT = "weekly task limit reached ("
_WEEKLY_COST_LIMIT = "weekly run cost limit reached ("
_WEEKLY_BAD_RUN_LIMIT = "weekly bad run limit reached ("
_BASE_MOVED_BEFORE = "base moved before the acceptance check"
_BASE_MOVED_DURING = "base moved during the acceptance check"
AUTO_QUEUE_INTERRUPTED = "automatic queueing interrupted"
_PROOF_FAILED = "acceptance check did not pass"
_RETRY_SECONDS = 86_400


class _Ineligible(Exception):
    """A refusal safe to show to the person deciding on a draft."""


class _ProofCameBackGreen(_Ineligible):
    """The declared red step passed, and no other step failed unexpectedly."""


class _QueuedBeforeInterrupt(KeyboardInterrupt):
    """The task was saved, but no further drafts should be considered."""


def _has_direction_heading(text: str) -> bool:
    fence = ""
    for line in text.splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        elif marker:
            fence = marker[1]
        elif re.match(r"^ {0,3}#{1,6}[ \t]+Direction", line):
            return True
    return False


def _auto_queue_settings(config: dict[str, Any]) -> dict[str, Any]:
    routing = config.get("routing")
    scout = routing.get("scout") if isinstance(routing, dict) else None
    if not isinstance(scout, dict) or not isinstance(settings := scout.get("auto_queue"), dict):
        raise _Ineligible("could not read automatic queue settings")
    return settings


def _project_check(repo: Path, ledger: Ledger, config: dict[str, Any]) -> dict[str, Any]:
    settings = _auto_queue_settings(config)
    if not scout_auto_queue_enabled(config, repo):
        raise _Ineligible("project is not enabled for automatic queueing")
    if config["routing"]["scout"]["triage"] is not True:
        raise _Ineligible("triage is off")
    if repo not in configured_focus_projects(config):
        raise _Ineligible("project is not a focus project")
    if repo in configured_paused_projects(config):
        raise _Ineligible(_SCOUTING_PAUSED)
    if ledger.is_paused() is not None:
        raise _Ineligible(_QUEUE_PAUSED)
    notes = read_project_notes(repo)
    if notes is not None and not notes.truncated and _has_direction_heading(notes.text):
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
        and not any(char in path for char in "*?\0")
    )


def _path_check(repo: Path, lens: str, commit: str, paths: tuple[str, ...] | None) -> None:
    if not paths or not all(_literal_path(path) for path in paths):
        raise _Ineligible("declared paths must contain only literal file paths")
    for path in paths:
        file = PurePosixPath(path)
        if lens == "tests" and (
            not is_test_file(file.name) or file.suffix not in _RELATED_SOURCE_SUFFIXES
        ):
            raise _Ineligible("test draft paths include a non-test file")
        if lens == "docs" and (
            file.suffix.lower() not in (".md", ".markdown")
            or file.name.lower() in _DOC_EXCLUDED_NAMES
            or any(part.lower() in _DOC_EXCLUDED_DIRS for part in file.parts[:-1])
        ):
            raise _Ineligible("document draft paths include an ineligible file")
    if not _all_regular_at_commit(repo, commit, paths):
        raise _Ineligible(
            "declared paths include a path that was not a regular file at the scout commit"
        )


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


def _all_regular_at_commit(repo: Path, commit: str, paths: tuple[str, ...]) -> bool:
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise _Ineligible(_UNKNOWN_BASE)
    entries = _git(repo, "ls-tree", "-z", "--full-tree", f"{commit}^{{commit}}", "--", *paths)
    regular = set()
    for entry in entries.split(b"\0"):
        mode, _, name = entry.partition(b"\t")
        if mode.startswith((b"100644 blob ", b"100755 blob ")):
            regular.add(os.fsdecode(name))
    return regular.issuperset(paths)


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


def _files_changed(repo: Path, older: str, newer: str, paths: tuple[str, ...]) -> bool:
    return bool(
        _git(
            repo,
            "diff",
            "--name-only",
            "--no-renames",
            "--no-ext-diff",
            "-z",
            older,
            newer,
            "--",
            *paths,
        )
    )


def _staleness_check(
    ledger: Ledger, draft: _Draft, base: str, paths: tuple[str, ...]
) -> tuple[str, ...]:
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
    cited_only = tuple(sorted(premise.difference(paths)))
    if cited_only and not _all_regular_at_commit(repo, draft.commit, cited_only):
        raise _Ineligible("a cited path was not a regular file at the scout commit")
    stale = draft_staleness(ledger, draft.spec.task_id)
    if stale is None:
        raise _Ineligible(_UNKNOWN_BASE)
    ordered = tuple(sorted(premise))
    if draft.lens == "tests":
        if not _all_regular_at_commit(repo, base, ordered):
            raise _Ineligible("a cited or declared path is not a regular file at the current base")
    elif stale or _files_changed(repo, draft.commit, base, ordered):
        raise _Ineligible(_STALE)
    return ordered


def _matching_triage_session(
    ledger: Ledger, project: str, scout_id: str, session_id: str
) -> dict[str, Any] | None:
    session = ledger.get_triage_session(session_id)
    if (
        session is not None
        and session["project"] == project
        and session["scout_id"] == scout_id
        and session["outcome"] == "succeeded"
    ):
        return session
    return None


def _triage_check(ledger: Ledger, draft: _Draft, scout_id: str, session_id: str) -> None:
    project = str(draft.spec.project)
    if _matching_triage_session(ledger, project, scout_id, session_id) is None or not any(
        row["task_id"] == draft.spec.task_id
        and row["session_id"] == session_id
        and row["decision"] == "queue"
        for row in ledger.triage_decisions(project=project)
    ):
        raise _Ineligible("left for a person")


def _snapshot_frontmatter(text: str) -> dict[str, Any]:
    parsed = parse_frontmatter(text)
    frontmatter: object = parsed["frontmatter"]
    if parsed.get("error") or not isinstance(frontmatter, dict) or not frontmatter.get("id"):
        raise _Ineligible("could not read task history for weekly limits")
    return frontmatter


def _run_frontmatter(data_dir: Path, run_id: str) -> dict[str, Any]:
    path = RunDir(run_id, data_dir).task_md
    try:
        if not path.is_file() or path.is_symlink():
            raise _Ineligible("not a regular run snapshot")
        return _snapshot_frontmatter(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, _Ineligible) as exc:
        raise _Ineligible("could not read run task snapshot for weekly limits") from exc


def _record_automatic_queue(
    history: dict[str, set[float]], task_id: str, frontmatter: dict[str, Any]
) -> bool:
    if frontmatter.get("queued_by") != "helmraiser":
        return False
    dates = history.setdefault(task_id, set())
    intake = frontmatter.get("intake")
    stamp = intake.get("approved_at") if isinstance(intake, dict) else None
    if isinstance(stamp, (str, datetime)):
        try:
            date = datetime.fromisoformat(stamp) if isinstance(stamp, str) else stamp
            if date.tzinfo is not None:
                dates.add(date.timestamp())
        except (ValueError, OverflowError, OSError):
            pass  # The ledger or another marked snapshot may have a usable date.
    return True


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


def _has_weekly_event(ledger: Ledger, run_id: str, oldest: float, now: float) -> bool:
    # Only existence matters. Don't load or decode the run's entire event history.
    return (
        ledger._get_conn()
        .execute(
            "SELECT 1 FROM run_events WHERE run_id = ? AND ts BETWEEN ? AND ? LIMIT 1",
            (run_id, oldest, now),
        )
        .fetchone()
        is not None
    )


def _ledger_check(ledger: Ledger, project: str, data_dir: Path, settings: dict[str, Any]) -> None:
    now = time()
    oldest = now - WEEK_SECONDS
    with ledger.read_snapshot():
        if ledger.active_experiment() is not None:
            raise _Ineligible(_ACTIVE_EXPERIMENT)
        tasks = ledger.list_tasks(project=project)
        automatic_tasks: dict[str, set[float]] = {}
        for task in tasks:
            _record_automatic_queue(
                automatic_tasks, task["task_id"], _snapshot_frontmatter(task["snapshot"])
            )
        unfinished_task_ids = {
            task["task_id"]
            for task in tasks
            if task["status"] in {"queued", "running", "resuming", "awaiting_approval"}
        }
        # A worker can mark a task running before it writes the run's snapshot.
        if not unfinished_task_ids.isdisjoint(automatic_tasks):
            raise _Ineligible(_UNFINISHED_TASK)
        runs = ledger.list_runs(project=project)
        automatic_runs = []
        for run in runs:
            run_id = run["run_id"]
            terminal = run["status"] in TERMINAL_RUN_STATUSES
            try:
                frontmatter = _run_frontmatter(data_dir, run_id)
            except _Ineligible:
                if not terminal or _has_weekly_event(ledger, run_id, oldest, now):
                    raise
                continue
            if _record_automatic_queue(automatic_tasks, run["task_id"], frontmatter):
                if not terminal:
                    raise _Ineligible(_UNFINISHED_TASK)
                automatic_runs.append(run_id)
        if not unfinished_task_ids.isdisjoint(automatic_tasks):
            raise _Ineligible(_UNFINISHED_TASK)
        marked_tasks = [task for task in tasks if task["task_id"] in automatic_tasks]
        weekly_tasks = set()
        for task in marked_tasks:
            task_id, queued_at = task["task_id"], task["queued_at"]
            if isinstance(queued_at, (int, float)) and isfinite(queued_at):
                dates = {queued_at}
            else:
                # Queue removal and intake --propose clear queued_at. The preserved
                # intake stamp, not the run's later start time, proves when it queued.
                dates = automatic_tasks[task_id]
                if not dates:
                    raise _Ineligible("could not establish automatic task queue date")
            if any(oldest <= date <= now for date in dates):
                weekly_tasks.add(task_id)
        limit = settings["max_per_week"]
        if len(weekly_tasks) >= limit:
            raise _Ineligible(f"{_WEEKLY_TASK_LIMIT}{len(weekly_tasks)} of {limit})")
        costs = [run["cost_usd"] for run in runs if run["task_id"] in weekly_tasks]
        if any(
            not isinstance(cost, (int, float)) or not 0 <= cost < float("inf") for cost in costs
        ):
            raise _Ineligible("could not read run costs for weekly limits")
        # SQLite stores REAL costs. Use their decimal values at the spending boundary.
        cost = sum((Decimal(str(amount)) for amount in costs), Decimal(0))
        cost_limit = Decimal(str(settings["max_cost_usd_per_week"]))
        if cost >= cost_limit:
            raise _Ineligible(
                f"{_WEEKLY_COST_LIMIT}${cost.normalize():f} of ${cost_limit.normalize():f})"
            )
        bad = sum(_bad_run(ledger, run_id, oldest, now) for run_id in automatic_runs)
        limit = settings["max_bad_runs_per_week"]
        if bad >= limit:
            raise _Ineligible(f"{_WEEKLY_BAD_RUN_LIMIT}{bad} of {limit})")


def _fresh_config() -> dict[str, Any]:
    try:
        return load_config()
    except (OSError, ValueError) as exc:
        raise _Ineligible("could not read automatic queue settings") from exc


def is_temporary_auto_queue_refusal(reason: str) -> bool:
    """Does this saved reason hold a draft until the project's next turn?"""
    return reason in {
        _PASS_BUSY,
        _SCOUTING_PAUSED,
        _QUEUE_PAUSED,
        _ACTIVE_EXPERIMENT,
        _UNFINISHED_TASK,
        _BASE_MOVED_BEFORE,
        _BASE_MOVED_DURING,
        AUTO_QUEUE_INTERRUPTED,
    } or reason.startswith((_WEEKLY_TASK_LIMIT, _WEEKLY_COST_LIMIT, _WEEKLY_BAD_RUN_LIMIT))


def _proof_indexes(spec: TaskSpec, lens: str) -> list[int]:
    indexes = [
        i
        for i, step in enumerate(spec.verify)
        if step.red_on_base is True
        and step.red_output
        and step.red_output.strip()
        and (lens != "tests" or "MUTANT SURVIVED:" in step.red_output)
    ]
    if not indexes:
        if lens == "tests":
            raise _Ineligible("no verify step declares red on base with MUTANT SURVIVED:")
        raise _Ineligible("no verify step declares red on base with expected output")
    return indexes


def _proof_check(
    checked: dict[str, Any], steps: list[VerifyStep], indexes: list[int], lens: str
) -> None:
    results = checked.get("steps")
    if (
        checked.get("error") is not None
        or not isinstance(results, list)
        or len(results) != len(steps)
    ):
        raise _Ineligible(_PROOF_FAILED)
    proved = unexpected_green = False
    for i, (result, step) in enumerate(zip(results, steps, strict=True)):
        if not isinstance(result, dict) or result.get("name") != step.name:
            raise _Ineligible(_PROOF_FAILED)
        exit_code = result.get("exit_code")
        # A missing-target diagnostic can look like an expected red even on timeout.
        if type(exit_code) is not int:
            raise _Ineligible(_PROOF_FAILED)
        classification = result.get("class")
        # Preflight classifies a declared red that exits 0 as a failure, even
        # though the command itself completed successfully.
        if i in indexes and classification == "fail" and exit_code == 0:
            unexpected_green = True
        elif classification not in ("green", "expected red"):
            raise _Ineligible(_PROOF_FAILED)
        elif i in indexes and classification == "expected red":
            proved = True
    if unexpected_green:
        raise _ProofCameBackGreen(
            "the test already catches the fault"
            if lens == "tests"
            else "the check no longer finds the fault"
        )
    if not proved:
        raise _ProofCameBackGreen("declared verify step did not come back expected red")


def _subscription_check(ledger: Ledger, config: dict[str, Any], spec: TaskSpec) -> None:
    if never_startable(config, spec) is not None and caps_enforcement(ledger, config)[0]:
        raise _Ineligible("task cannot start under enforced subscription caps")


_Retry = Literal["when_files_change", "after_day"]


class _ProofRefusal(TypedDict):
    base_commit: str
    draft_sha256: str
    reason: str
    checked_at: float
    retry: _Retry


@dataclass
class _ProofAttempt:
    identity: tuple[str, str] | None = None
    retry: _Retry | None = None


def _reuse_refusal(
    memo: _ProofRefusal, repo: Path, base: str, digest: str, premise: tuple[str, ...]
) -> bool:
    if memo["draft_sha256"] != digest:
        return False
    if memo["retry"] == "after_day":
        return 0 <= time() - memo["checked_at"] < _RETRY_SECONDS
    if memo["base_commit"] == base:
        return True
    try:
        return not _files_changed(repo, memo["base_commit"], base, premise)
    except _Ineligible:
        # An old commit may no longer be readable. Prove the draft again.
        return False


def _queue_one(
    repo: Path,
    ledger: Ledger,
    data_dir: Path,
    task_id: str,
    scout_id: str,
    session_id: str,
    attempt: _ProofAttempt,
    remembered: _ProofRefusal | None,
) -> None:
    config = _fresh_config()
    settings = _project_check(repo, ledger, config)
    draft = _read_draft(repo, ledger, config, task_id, scout_id)
    _kind_check(draft, settings)
    _path_check(repo, draft.lens, draft.commit, draft.spec.paths)

    spec = replace(draft.spec, priority="low", policy="review", origin=None, experiment=False)
    prepared = prepare(
        spec, config=config, data_dir=data_dir, approve=True, check=False, adapter=None, model=None
    )
    scope = queued_scope(prepared, ledger) if not isinstance(prepared, Refused) else prepared
    paths = draft.spec.paths if isinstance(scope, Refused) else scope.spec.paths
    if paths != draft.spec.paths:
        _path_check(repo, draft.lens, draft.commit, paths)
    _size_risk_check(draft.spec)
    base = _base_commit(draft.spec)
    premise = _staleness_check(ledger, draft, base, paths or ())
    session = _matching_triage_session(ledger, str(repo), scout_id, session_id)
    if session is not None and draft.updated_at > session["started_at"]:
        raise _Ineligible(_CHANGED_DRAFT)
    _ledger_check(ledger, str(repo), data_dir, settings)
    if isinstance(prepared, Refused) or isinstance(scope, Refused):
        raise _Ineligible("draft does not have a valid acceptance block or declared paths")
    if prepared.source_text != draft.text:
        raise _Ineligible(_CHANGED_DRAFT)
    indexes = _proof_indexes(spec, draft.lens)
    _subscription_check(ledger, config, prepared.spec)
    defaults = load_project_defaults(repo)
    steps = _acceptance_steps(prepared.spec, defaults)

    if _base_commit(prepared.spec) != base:
        raise _Ineligible(_BASE_MOVED_BEFORE)
    # No cheap factual refusal depends on what the judge said.
    _triage_check(ledger, draft, scout_id, session_id)
    digest = sha256(draft.text.encode("utf-8")).hexdigest()
    if remembered is not None and _reuse_refusal(remembered, repo, base, digest, premise):
        raise _Ineligible(remembered["reason"])
    attempt.identity = base, digest
    try:
        checked = check_acceptance(prepared.spec, config=config, data_dir=data_dir)
    except Exception:
        if _base_commit(prepared.spec) != base:
            raise _Ineligible(_BASE_MOVED_DURING) from None
        attempt.retry = "after_day"
        raise
    if _base_commit(prepared.spec) != base:
        raise _Ineligible(_BASE_MOVED_DURING)
    reused = checked.get("reused")
    if reused is not None and (not isinstance(reused, dict) or reused.get("commit") != base):
        raise _Ineligible("acceptance check was for a different base")
    try:
        _proof_check(checked, steps, indexes, draft.lens)
    except _ProofCameBackGreen:
        attempt.retry = "when_files_change"
        raise
    except Exception:
        attempt.retry = "after_day"
        raise

    # The check may have taken a while. Honour newer settings and owner decisions.
    config = _fresh_config()
    settings = _project_check(repo, ledger, config)
    current = _read_draft(repo, ledger, config, task_id, scout_id)
    if current != draft:
        raise _Ineligible(_CHANGED_DRAFT)
    _kind_check(current, settings)
    _ledger_check(ledger, str(repo), data_dir, settings)
    if load_project_defaults(repo) != defaults:
        raise _Ineligible("project defaults changed during the acceptance check")
    _subscription_check(ledger, config, prepared.spec)
    _triage_check(ledger, current, scout_id, session_id)

    guard_reason = None

    def guard(final_spec: TaskSpec) -> str | None:
        nonlocal guard_reason
        try:
            if _base_commit(final_spec) != base:
                raise _Ineligible(_BASE_MOVED_DURING)
            _path_check(repo, current.lens, current.commit, final_spec.paths)
            _staleness_check(ledger, current, base, final_spec.paths or ())
        except _Ineligible as exc:
            guard_reason = str(exc)
        return guard_reason

    try:
        saved = queue(
            replace(prepared, check=checked), ledger, config=config, auto_queue_guard=guard
        )
    except KeyboardInterrupt:
        # Intake has already reconciled an interrupted save. Read the committed
        # snapshot: a worker may have claimed the task since it was queued.
        with suppress(Exception):
            row = ledger.get_task(task_id)
            if row is not None and row["queued_at"] is not None:
                frontmatter = _snapshot_frontmatter(row["snapshot"])
                if (
                    frontmatter.get("status") == "queued"
                    and frontmatter.get("queued_by") == "helmraiser"
                ):
                    raise _QueuedBeforeInterrupt from None
        raise
    except Exception:
        attempt.retry = "after_day"
        raise
    if isinstance(saved, Refused):
        if guard_reason is not None:
            raise _Ineligible(guard_reason)
        # Intake can also refuse an invalid scope, a newly held subscription,
        # or a file edited after our last check. None is a failed write.
        if saved.errors is None:
            with suppress(_Ineligible):
                _subscription_check(ledger, config, prepared.spec)
                if _read_draft(repo, ledger, config, task_id, scout_id) == current:
                    attempt.retry = "after_day"
        raise _Ineligible("intake could not save the draft")


class AutoQueueResult(TypedDict):
    task_id: str
    queued: bool
    reason: str


class _AutoQueueRecord(AutoQueueResult):
    proof_refusal: NotRequired[_ProofRefusal]


def _record_path(data_dir: Path, scout_id: str) -> Path | None:
    if scout_id in ("", ".", "..") or "\0" in scout_id or Path(scout_id).name != scout_id:
        return None
    return RunDir(scout_id, data_dir).path / "auto-queue.json"


def _utf8_string(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _valid_proof_refusal(memo: object) -> bool:
    if not isinstance(memo, dict):
        return False
    base, digest, stamp = memo.get("base_commit"), memo.get("draft_sha256"), memo.get("checked_at")
    if not isinstance(stamp, (int, float)) or isinstance(stamp, bool):
        return False
    try:
        if not isfinite(stamp) or stamp < 0:
            return False
    except OverflowError:
        return False
    return (
        isinstance(base, str)
        and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base) is not None
        and isinstance(digest, str)
        and re.fullmatch(r"[0-9a-f]{64}", digest) is not None
        and _utf8_string(memo.get("reason"))
        and memo.get("retry") in ("when_files_change", "after_day")
    )


def read_auto_queue_record(data_dir: Path, scout_id: str) -> list[_AutoQueueRecord]:
    record = _record_path(data_dir, scout_id)
    if record is None:
        return []
    try:
        if record.parent.is_symlink() or not stat.S_ISREG(record.lstat().st_mode):
            return []
        items = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return []
    if not isinstance(items, list):
        return []
    rows = []
    for item in items:
        if (
            not isinstance(item, dict)
            or not _utf8_string(item.get("task_id"))
            or not isinstance(item.get("queued"), bool)
            or not _utf8_string(item.get("reason"))
        ):
            continue
        if item["queued"] or not _valid_proof_refusal(item.get("proof_refusal")):
            item.pop("proof_refusal", None)
        rows.append(cast(_AutoQueueRecord, item))
    return rows


def _merge_auto_queue_record(
    data_dir: Path, scout_id: str, updates: list[_AutoQueueRecord], *, clear_refusal: bool = False
) -> None:
    record = _record_path(data_dir, scout_id)
    if record is None:
        return
    # A busy scout can still record its refusals while the project pass checks a draft.
    with suppress(OSError, ValueError, RecursionError):
        fd = os.open(record.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        temp_path = None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            rows = read_auto_queue_record(data_dir, scout_id)
            positions: dict[str, int] = {}
            for i, row in enumerate(rows):
                positions.setdefault(row["task_id"], i)
            for update in updates:
                i = positions.setdefault(update["task_id"], len(rows))
                if i == len(rows):
                    rows.append(update)
                else:
                    rows[i].update(update)
                if update["queued"] or clear_refusal:
                    rows[i].pop("proof_refusal", None)
            with NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                prefix=".auto-queue-",
                dir=record.parent,
                delete=False,
            ) as temp:
                temp_path = Path(temp.name)
                json.dump(rows, temp)
            temp_path.replace(record)
            temp_path = None
        finally:
            try:
                if temp_path is not None:
                    temp_path.unlink(missing_ok=True)
            finally:
                os.close(fd)


def _consider_drafts(
    repo: Path,
    ledger: Ledger,
    data_dir: Path,
    drafts: Iterable[tuple[str, str, str]],
    *,
    stop_on_success: bool,
) -> list[AutoQueueResult]:
    results: list[AutoQueueResult] = []
    try:
        for task_id, scout_id, session_id in drafts:
            attempt = _ProofAttempt()
            queued = interrupted = False
            try:
                memo = next(
                    (
                        row.get("proof_refusal")
                        for row in read_auto_queue_record(data_dir, scout_id)
                        if row["task_id"] == task_id
                    ),
                    None,
                )
                _queue_one(repo, ledger, data_dir, task_id, scout_id, session_id, attempt, memo)
            except KeyboardInterrupt as exc:
                interrupted = True
                queued = isinstance(exc, _QueuedBeforeInterrupt)
                reason = "queued" if queued else AUTO_QUEUE_INTERRUPTED
            except _Ineligible as exc:
                reason = str(exc)
            except Exception:
                # Never change the scout/triage outcome or leak output from a failed check.
                reason = "could not complete automatic queueing"
            else:
                queued = True
                reason = "queued"
            results.append({"task_id": task_id, "queued": queued, "reason": reason})
            update: _AutoQueueRecord = {"task_id": task_id, "queued": queued, "reason": reason}
            if (
                not queued
                and not interrupted
                and attempt.identity is not None
                and attempt.retry is not None
            ):
                base, digest = attempt.identity
                update["proof_refusal"] = {
                    "base_commit": base,
                    "draft_sha256": digest,
                    "reason": reason,
                    "checked_at": time(),
                    "retry": attempt.retry,
                }
            # A fresh attempt supersedes an old memo even if we did not learn a new refusal.
            # Before a check starts, keep a previous memo (including on a memo hit).
            _merge_auto_queue_record(
                data_dir,
                scout_id,
                [update],
                clear_refusal=attempt.identity is not None and "proof_refusal" not in update,
            )
            if interrupted or (queued and stop_on_success):
                break
    except KeyboardInterrupt:
        if not results:
            raise
    return results


@contextmanager
def _project_pass_lock(repo: Path, data_dir: Path) -> Iterator[bool]:
    key = sha256(os.fsencode(repo.resolve())).hexdigest()
    path = data_dir / f"auto-queue-{key}.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("automatic queueing lock is not a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        # Never unlink the lock file: later passes must lock the same inode.
        os.close(fd)


def auto_queue_drafts(
    repo: Path, ledger: Ledger, data_dir: Path, outcome: ScoutOutcome, session_id: str
) -> list[AutoQueueResult]:
    """Consider only this scout's drafts, in the order they were written."""
    if not outcome.written_task_ids:
        return []
    with _project_pass_lock(repo, data_dir) as acquired:
        if acquired:
            drafts = (
                (task_id, outcome.scout_id, session_id) for task_id in outcome.written_task_ids
            )
            return _consider_drafts(repo, ledger, data_dir, drafts, stop_on_success=False)
        busy: list[_AutoQueueRecord] = [
            {"task_id": task_id, "queued": False, "reason": _PASS_BUSY}
            for task_id in outcome.written_task_ids
        ]
        with suppress(KeyboardInterrupt):
            _merge_auto_queue_record(data_dir, outcome.scout_id, busy)
        return list(busy)


class AutoQueuePass(TypedDict):
    project: str
    reason: str | None
    results: list[AutoQueueResult]


def _has_waiting_draft(ledger: Ledger, project: str, kinds: list[str]) -> bool:
    if not kinds or not ledger.triage_available:
        return False
    placeholders = ", ".join("?" for _ in kinds)
    row = (
        ledger._get_conn()
        .execute(
            f"""
        SELECT 1 FROM tasks
        JOIN scout_drafts USING (task_id)
        JOIN triage_decisions USING (task_id)
        JOIN scouts ON scouts.id = scout_drafts.scout_id
        WHERE tasks.project = ? AND tasks.status = 'draft' AND triage_decisions.decision = 'queue'
          AND scouts.lens IN ({placeholders})
        LIMIT 1
        """,
            (project, *kinds),
        )
        .fetchone()
    )
    return row is not None


def can_start_waiting_draft_pass(
    repo: Path, ledger: Ledger, data_dir: Path, config: dict[str, Any]
) -> bool:
    """Read-only worker start trigger; the command rechecks eligibility under its lock."""
    project = str(repo)
    try:
        settings = _auto_queue_settings(config)
        if not scout_auto_queue_enabled(config, repo):
            return False
        if not _has_waiting_draft(ledger, project, settings["kinds"]):
            return False
        _project_check(repo, ledger, config)
        if any(scout["project"] == project for scout in ledger.list_running_scouts()):
            return False
        _ledger_check(ledger, project, data_dir, settings)
    except _Ineligible:
        return False
    return True


def _waiting_drafts(ledger: Ledger, project: str) -> Iterator[tuple[str, str, str]]:
    if not ledger.triage_available:
        return
    eligible = """
        FROM tasks
        JOIN scout_drafts USING (task_id)
        JOIN triage_decisions USING (task_id)
        WHERE tasks.project = ? AND tasks.status = 'draft' AND triage_decisions.decision = 'queue'
    """
    candidates = (
        ledger._get_conn()
        .execute(
            "SELECT tasks.task_id " + eligible + "ORDER BY tasks.created_at ASC, tasks.task_id ASC",
            (project,),
        )
        .fetchall()
    )
    for (task_id,) in candidates:
        # A previous proof may have taken minutes. Read the current decision and
        # its session before sending this draft to intake. Saving the previous draft
        # may have replaced the ledger connection.
        row = (
            ledger._get_conn()
            .execute(
                "SELECT scout_drafts.scout_id, triage_decisions.session_id "
                + eligible
                + "AND tasks.task_id = ?",
                (project, task_id),
            )
            .fetchone()
        )
        if row is not None:
            yield task_id, row["scout_id"], row["session_id"]


def auto_queue_waiting_drafts(repo: Path, ledger: Ledger, data_dir: Path) -> AutoQueuePass:
    """Reconsider the project's triaged drafts, queueing at most one."""
    project = str(repo)
    with _project_pass_lock(repo, data_dir) as acquired:
        if not acquired:
            return {"project": project, "reason": _PASS_BUSY, "results": []}
        try:
            settings = _project_check(repo, ledger, _fresh_config())
            _ledger_check(ledger, project, data_dir, settings)
        except _Ineligible as exc:
            return {"project": project, "reason": str(exc), "results": []}
        results = _consider_drafts(
            repo, ledger, data_dir, _waiting_drafts(ledger, project), stop_on_success=True
        )
        return {"project": project, "reason": None, "results": results}
