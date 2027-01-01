"""The long-running ``work`` loop (``--watch``, ``--max-parallel``, ``worker start``).

A supervisor runs each eligible project's next run in its own child process,
``python -m helmraiser work --once --json --supervised --project <p>``, with up to
``max_parallel`` children at once. The children take their run from the ledger as
``work --once`` always does (resumable runs first, the task lock, the atomic
``claim_resumable``); the supervisor only picks which projects to start. It starts
resumable runs first, then selects queued tasks and batch jobs through admission. In
watch mode it then considers ``python -m helmraiser drafts auto-queue`` and scouts,
in that order. Batch jobs and draft passes take one child slot each and no project run
slot. Project siblings require opt-in disjoint paths; scouts never overlap a project
child. It starts nothing while the queue is paused.

With ``watch`` it never exits on its own: when nothing is eligible it re-checks every
``poll_s`` seconds, and at once when a child finishes. A stop request
(``worker.stop``) lets the running children finish, then it exits. Without ``watch``
it exits as soon as nothing is running and nothing is eligible.

An error in one project's work (its reconcile, loading and checking its next task with
the project's ``project.toml``, starting its child, or a child that fails without a
run) does not stop the supervisor: it is reported once per distinct error (an event
line and a desktop notice), listed in ``worker.active.json`` until that step works
again, and keeps the project out for ``PROJECT_ERROR_BACKOFF_S`` while the others are
served. Draft-pass errors have their own events and alerts, without project backoff.
Errors outside one project (the ledger) can still end the supervisor.

Given ``code_version`` and ``reexec``, it restarts itself on new code: every ``poll_s``
it compares ``code_version()`` (the checkout's HEAD) with the version it runs
(``running_code``, the commit of its code snapshot, else HEAD when it started), and
once that changes it records its children and immediately calls ``reexec`` with the
new version, replacing the process (same pid and argv) on the new snapshot. The new
image adopts the running children, which keep their slots and their original code
snapshots (see ``helmraiser.code_snapshot``).

When it ends it adds ``exit`` (``{at, reason}``: ``stopped``, ``max_runs`` or
``drained``) to the background worker's record, when it is that worker.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from threading import current_thread, main_thread
from types import FrameType
from typing import TYPE_CHECKING, Any, Literal, Protocol

import typer

from helmraiser.cli.base_sync import HeldBaseSync, base_sync_text
from helmraiser.cli.worker_commands import (
    _event_text,
    batch_pid_alive,
    read_record,
    update_record,
    write_active,
)
from helmraiser.code_snapshot import PACKAGE_PATH, source_repo
from helmraiser.config import load_config
from helmraiser.ledger.db import (
    IDLE_RUN_STATUSES,
    RESUMING_RUN_STATUS,
    TERMINAL_RUN_STATUSES,
    Ledger,
    ProjectScope,
    ScoutRequestUnavailable,
    is_busy,
)
from helmraiser.ledger.rundir import RunDir
from helmraiser.loop import admission
from helmraiser.loop.batch_run import BATCH_OUTCOME_KEYS
from helmraiser.loop.cleanup import clean_discarded_fixes, clean_worktrees
from helmraiser.loop.preflight_slot import active_checks
from helmraiser.loop.reconcile import find_phantom_runs, reconcile
from helmraiser.loop.reworks import rethink_hint
from helmraiser.loop.scout_idle import idle_settings, pick_idle_lens, project_idle
from helmraiser.loop.scout_state import (
    ScoutError,
    configured_focus_projects,
    configured_paused_projects,
    head_commit,
    scout_gate,
)
from helmraiser.loop.status import scout_status_changed, write_status
from helmraiser.runner.process_control import PosixProcessController, ProcessController
from helmraiser.storage.state import StateManager
from helmraiser.task.project import effective_run_limit, worktree_manager

if TYPE_CHECKING:
    from helmraiser.loop.admission import Decision
    from helmraiser.loop.structure_change import StructureCache

# A child that ends without a run (an error, or another worker got there first)
# keeps its project out of the next checks for this long.
NO_RUN_BACKOFF_S = 300.0
# A project whose work raised an error is left out for this long.
PROJECT_ERROR_BACKOFF_S = 300.0
WORKTREE_SWEEP_INTERVAL_S = 3600.0
STRUCTURE_NOTES_WAIT_S = 1200.0
STRUCTURE_NOTES_TERM_GRACE_S = 10.0
# ``work``'s exit code for a paused queue: a child without a run for that reason
# did not fail.
EXIT_PAUSED = 3
BATCH_RETRY_BACKOFF_S = 60.0
DRAFTS_LOOK_INTERVAL_S = 600.0

OUTCOME_KEYS = frozenset({"run_id", "status", "iterations", "cost_usd"})
SCOUT_OUTCOME_KEYS = frozenset({"scout_id", "outcome", "written_task_ids", "report_path"})
RESTART_CHILDREN_ENV = "HELMRAISER_RESTART_CHILDREN"


class ChildProcess(Protocol):
    pid: int

    def poll(self) -> int | None: ...


class StructureNoteProcess(Protocol):
    pid: int

    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...
    def wait(self, timeout: float | None = None) -> int: ...
    def kill(self) -> None: ...


StructureNoteSpawn = Callable[[Path], StructureNoteProcess]


@dataclass
class _StructureNotePass:
    process: StructureNoteProcess
    output: Path
    poll_error: str | None = None

    def poll(self) -> int | None:
        try:
            return self.process.poll()
        except OSError as exc:
            self.poll_error = f"poll failed: {exc}"
            return None


@dataclass(frozen=True)
class _ProgressPublication:
    now: float
    projects: list[str] | None
    deadline: float
    needs_start: bool


def _read_child_stat(pid: int, proc_root: Path = Path("/proc")) -> tuple[str, str] | None:
    """Process state and Linux start-time identity (stat field 22)."""
    try:
        text = (proc_root / str(pid) / "stat").read_text()
        fields = text[text.rindex(")") + 1 :].split()
        if len(fields[0]) != 1 or not fields[19].isdigit():
            return None
        return fields[0], fields[19]
    except (OSError, ValueError, IndexError):
        return None


class AdoptedProcess:
    """Poll an exec-preserved child without reconstructing Popen.

    If its original exit status is unavailable, completion uses exit code 1.
    Never wait on a PID without the identity captured at spawn time.
    """

    def __init__(self, pid: int, start_token: str | None) -> None:
        self.pid = pid
        self.start_token = start_token
        self.returncode: int | None = None

    def poll(self) -> int | None:
        if self.returncode is not None:
            return self.returncode
        identity = _read_child_stat(self.pid) if self.pid > 1 else None
        if not self.start_token or identity is None or identity[1] != self.start_token:
            self.returncode = 1
        else:
            try:
                pid, status = os.waitpid(self.pid, os.WNOHANG)
                if pid:
                    self.returncode = os.waitstatus_to_exitcode(status)
            except ChildProcessError:
                identity = _read_child_stat(self.pid)
                if (
                    identity is None
                    or identity[1] != self.start_token
                    or identity[0] in {"Z", "X", "x"}
                ):
                    self.returncode = 1
        return self.returncode


# (project, file for the child's stdout) → the started child
Spawn = Callable[[str, Path], ChildProcess]
# (project, stdout file, assigned scout id, optional request id, lens) → child.
# Only idle scouts also get the keyword idle=True.
ScoutSpawn = Callable[..., ChildProcess]
# (the new code, announce called just before the exec) → why the process could not be
# replaced; it returns only then
Reexec = Callable[["CodeVersion", Callable[[], None]], str]


@dataclass(frozen=True)
class CodeVersion:
    """Committed Helmraiser code: a commit of the checkout and the git tree of its
    ``src/helmraiser``."""

    commit: str
    tree: str

    @property
    def short(self) -> str:
        return self.commit[:8]


def code_version(repo: Path | None = None, ref: str = "HEAD") -> CodeVersion | None:
    """The ``CodeVersion`` of ``ref`` in the Helmraiser checkout ``repo`` (default
    ``source_repo()``: ``HELMRAISER_SOURCE_REPO`` on a snapshot, else the checkout the
    package is loaded from); ``None`` without a checkout, or when git fails.

    Only committed state counts: the tree changes only when a commit changes the
    package's files, so a docs-only commit or an uncommitted edit in the checkout
    does not restart the worker."""
    where = repo if repo is not None else source_repo()
    if where is None:
        return None
    try:
        result = subprocess.run(
            ["git", "-C", str(where), "rev-parse", ref, f"{ref}:{PACKAGE_PATH}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    lines = result.stdout.split()
    if result.returncode != 0 or len(lines) != 2:
        return None
    return CodeVersion(commit=lines[0], tree=lines[1])


@dataclass
class Child:
    project: str
    process: ChildProcess
    output: Path
    started_at: float
    run_id: str | None = None
    kind: str = "run"
    scout_id: str | None = None
    request_id: int | None = None
    start_token: str | None = None
    code_commit: str | None = None
    lens: str = "state"
    job_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        payload = {
            "pid": self.process.pid,
            "project": self.project,
            "run_id": self.run_id,
            "kind": self.kind,
            "started_at": self.started_at,
        }
        if self.kind == "scout":
            payload["scout_id"] = self.scout_id
            payload["lens"] = self.lens
        elif self.kind == "batch":
            payload["job_id"] = self.job_id
        return payload

    def restart_dict(self) -> dict[str, Any]:
        """Private handoff; keep public child/event payloads unchanged."""
        return {
            **self.as_dict(),
            "scout_id": self.scout_id,
            "request_id": self.request_id,
            "output": str(self.output.resolve()),
            "start_token": self.start_token,
            "code_commit": self.code_commit,
        }


def read_restart_children(data_dir: Path) -> list[Child]:
    """Inspect this process's handoff without consuming it (also used by pruning)."""
    from helmraiser.loop.scout_lenses import LENSES

    record = read_record(data_dir)
    entries: Any = None
    if record is not None and record.get("pid") == os.getpid():
        entries = record.get("restart_children")
    if entries is None:
        try:
            payload = json.loads(os.environ.get(RESTART_CHILDREN_ENV, "null"))
            if isinstance(payload, dict) and payload.get("pid") == os.getpid():
                entries = payload.get("children")
        except ValueError:
            pass
    if not isinstance(entries, list):
        return []
    children: list[Child] = []
    pids: set[int] = set()
    run_ids: set[str] = set()
    output_dir = (data_dir / "worker-children").resolve()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        pid, project = entry.get("pid"), entry.get("project")
        started_at, output = entry.get("started_at"), entry.get("output")
        kind, job_id = entry.get("kind"), entry.get("job_id")
        if (
            type(pid) is not int
            or pid <= 1
            or pid == os.getpid()
            or pid in pids
            or not isinstance(project, str)
            or not project
            or (
                entry.get("run_id") is not None
                and (not isinstance(entry["run_id"], str) or entry["run_id"] in run_ids)
            )
            or any(
                c.project == project
                and (c.kind == "scout" or kind == "scout" or c.kind == kind == "drafts")
                for c in children
            )
            or kind not in ("run", "scout", "batch", "drafts")
            or (kind == "batch" and (not isinstance(job_id, str) or not job_id))
            or not isinstance(entry.get("lens", "state"), str)
            or entry.get("lens", "state") not in LENSES
            or not isinstance(started_at, (int, float))
            or isinstance(started_at, bool)
            or not math.isfinite(started_at)
            or not isinstance(output, str)
            or not Path(output).is_absolute()
            or not Path(output).resolve().is_relative_to(output_dir)
            or Path(output).resolve() == output_dir
            or any(
                entry.get(key) is not None and not isinstance(entry[key], str)
                for key in ("run_id", "scout_id", "start_token", "code_commit")
            )
            or (entry.get("request_id") is not None and type(entry["request_id"]) is not int)
            or (kind == "scout" and not entry.get("scout_id"))
        ):
            continue
        children.append(
            Child(
                project=project,
                process=AdoptedProcess(pid, entry.get("start_token")),
                output=Path(output),
                started_at=float(started_at),
                kind=kind,
                run_id=entry.get("run_id"),
                scout_id=entry.get("scout_id"),
                request_id=entry.get("request_id"),
                start_token=entry.get("start_token"),
                code_commit=entry.get("code_commit"),
                lens=entry.get("lens", "state"),
                job_id=job_id if kind == "batch" else None,
            )
        )
        pids.add(pid)
        if entry.get("run_id") is not None:
            run_ids.add(entry["run_id"])
    return children


def restore_children(data_dir: Path) -> list[Child]:
    """Consume the handoff before startup reconciliation or publication."""
    children = read_restart_children(data_dir)
    update_record(os.getpid(), {"restart_children": None}, data_dir)
    os.environ.pop(RESTART_CHILDREN_ENV, None)
    return children


@dataclass
class SupervisorResult:
    outcomes: list[dict[str, Any]] = field(default_factory=list)
    skipped: set[str] = field(default_factory=set)
    paused: dict[str, Any] | None = None
    stopped: bool = False


def is_outcome(data: Any) -> bool:
    return isinstance(data, dict) and OUTCOME_KEYS <= set(data)


def is_scout_outcome(data: Any) -> bool:
    return isinstance(data, dict) and SCOUT_OUTCOME_KEYS <= set(data)


def outcome_text(outcome: dict[str, Any]) -> list[str]:
    lines = [
        f"{outcome['status']} {outcome.get('task_id')} run {outcome['run_id']} — "
        f"{outcome.get('iterations', 0)} iteration(s), ${float(outcome['cost_usd']):.4f}, "
        f"{float(outcome.get('minutes') or 0.0):.1f} min"
    ]
    if outcome.get("failure_reason"):
        lines.append(f"  reason: {outcome['failure_reason']}")
    if outcome.get("pr_url"):
        lines.append(f"  pr: {outcome['pr_url']}")
    if outcome.get("pending_approval"):
        lines.append(f"  next: helmraiser approve {outcome['run_id']} (or reject)")
    if outcome.get("pending_approval") == "merge":
        hint = rethink_hint(str(outcome["run_id"]), outcome.get("coordinator_reworks", 0))
        if hint is not None:
            lines.append(f"  next: {hint}")
    return lines


@contextmanager
def _progress_sweep_sigterm() -> Iterator[None]:
    """Carry the worker's termination past best-effort readers such as YAML parsing."""
    from helmraiser.cli.commands import WorkerTerminated

    previous = signal.getsignal(signal.SIGTERM)
    if not callable(previous) or current_thread() is not main_thread():
        yield
        return

    class Interrupted(BaseException):
        def __init__(self, termination: WorkerTerminated) -> None:
            super().__init__(str(termination))
            self.termination = termination

    interrupted = False

    def terminate(signum: int, frame: FrameType | None) -> None:
        nonlocal interrupted
        if interrupted:
            return  # Do not interrupt the cleanup a second time.
        try:
            previous(signum, frame)
        except WorkerTerminated as exc:
            interrupted = True
            raise Interrupted(exc) from None

    try:
        signal.signal(signal.SIGTERM, terminate)
        yield
    except Interrupted as exc:
        raise exc.termination from None
    finally:
        signal.signal(signal.SIGTERM, previous)


@contextmanager
def _defer_structure_note_sigterm() -> Iterator[None]:
    """Don't unwind while taking ownership of a child or cleaning it up."""
    previous = signal.getsignal(signal.SIGTERM)
    if not callable(previous) or current_thread() is not main_thread():
        yield
        return

    received: tuple[int, FrameType | None] | None = None

    def defer(signum: int, frame: FrameType | None) -> None:
        nonlocal received
        received = (signum, frame)

    try:
        signal.signal(signal.SIGTERM, defer)
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)
        if received is not None:
            previous(*received)


def _remove_structure_note_output(directory: Path, errors: list[str]) -> None:
    try:
        shutil.rmtree(directory)
    except OSError as exc:
        errors.append(f"structure-note output cleanup failed: {exc}")


def _read_structure_note_output(path: Path, counts: dict[str, int], errors: list[str]) -> None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        errors.append(f"could not read structure-note output: {exc}")
        return
    except (ValueError, RecursionError):
        errors.append("structure-note output is not valid UTF-8 JSON")
        return
    if not isinstance(data, dict):
        errors.append("structure-note output is not a JSON object")
        return
    error = data.get("error")
    if isinstance(error, str):
        errors.append(error)
        if "notes" not in data:
            return
    elif "error" in data:
        errors.append("invalid error in structure-note output")
    rows = data.get("notes")
    if not isinstance(rows, list):
        errors.append("structure-note output has no notes array")
        return
    for number, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            errors.append(f"structure-note result {number} is not an object")
            continue
        error = row.get("error")
        if isinstance(error, str):
            errors.append(error)
        elif "error" in row:
            errors.append(f"invalid error in structure-note result {number}")
        outcome = row.get("outcome")
        if outcome == "succeeded":
            counts["written"] += 1
        elif outcome == "failed" or (outcome is None and isinstance(error, str)):
            counts["failed"] += 1
        elif outcome == "skipped":
            counts["skipped"] += 1
        else:
            errors.append(f"invalid outcome in structure-note result {number}")


class Supervisor:
    def __init__(
        self,
        *,
        ledger: Ledger,
        data_dir: Path,
        scope: ProjectScope,
        max_parallel: int,
        watch: bool,
        max_runs: int | None,
        poll_s: float,
        base_sync_interval_s: float = 300.0,
        stop_file: Path,
        spawn: Spawn,
        decide: Callable[[ProjectScope, Collection[str]], Decision],
        notify: Callable[[dict[str, Any]], None],
        as_json: bool,
        alert: Callable[[str], None] = lambda text: None,
        code_version: Callable[[], CodeVersion | None] | None = None,
        reexec: Reexec | None = None,
        running_code: CodeVersion | None = None,
        controller: ProcessController | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        run_config: dict[str, Any] | None = None,
        scout_config: dict[str, Any] | None = None,
        spawn_scout: ScoutSpawn | None = None,
        spawn_drafts: Spawn | None = None,
        spawn_batch: Callable[[str, Path], ChildProcess] | None = None,
        spawn_structure_notes: StructureNoteSpawn | None = None,
        no_caps: bool = False,
        children: list[Child] | None = None,
        begin_pass: Callable[[], None] | None = None,
        survey_holds: Callable[[ProjectScope, float], Decision] | None = None,
    ) -> None:
        self.ledger = ledger
        self.data_dir = data_dir
        self.scope = scope
        self.max_parallel = max_parallel
        self.watch = watch
        self.max_runs = max_runs
        self.poll_s = poll_s
        self.tick = min(1.0, poll_s)
        self.stop_file = stop_file
        self.spawn = spawn
        self.decide = decide
        self.begin_pass = begin_pass
        self.survey_holds = survey_holds
        self.notify = notify
        self.alert = alert
        self.code_version = code_version
        self.reexec = reexec
        self.running_code = running_code
        self.as_json = as_json
        self.controller = controller or PosixProcessController()
        self.sleep = sleep
        self.clock = clock
        self.base_sync = HeldBaseSync(base_sync_interval_s, clock=clock)
        self.wall_clock = wall_clock
        self.run_config = load_config() if run_config is None else run_config
        self.registered: set[int] = set()
        self.scout_config = scout_config
        self._last_idle_settings_error: str | None = None
        self._idle_last_seen: dict[str, float] = {}
        self._pending_idle_mark_clears: set[str] = set()
        self.spawn_scout = spawn_scout
        self.spawn_drafts = spawn_drafts
        self._drafts_last_look: dict[str, float] = {}
        self._drafts_alerted: set[tuple[str, str]] = set()
        self._last_drafts_settings_error: str | None = None
        self.spawn_batch = spawn_batch
        self.no_caps = no_caps
        self.children = list(children or [])
        self.started = sum(child.kind == "run" for child in self.children)
        self.stopping = False
        self.backoff: dict[str, float] = {}
        self.batch_backoff: dict[str, float] = {}
        self.reported_skips: dict[str, str] = {}
        self.leeboard_holds: list[dict[str, Any]] = []
        self._leeboard_holds_pending = False
        # project → its current error: {project, stage, error, since, retry_at}
        self.errors: dict[str, dict[str, Any]] = {}
        self.error_times: dict[str, float] = {}
        self.alerted: set[tuple[str, str]] = set()
        self.paused: dict[str, Any] | None = None
        self.last_worktree_sweep: float | None = None
        self.last_progress_date: date | None = None
        self.spawn_structure_notes = spawn_structure_notes
        self._structure_notes: _StructureNotePass | None = None
        self._progress_publication: _ProgressPublication | None = None
        self.code: CodeVersion | None = None  # the code this process started on
        self.restart_to: CodeVersion | None = None  # new code detected by the latest poll
        self.result = SupervisorResult()

    # ── loop ──────────────────────────────────────────────────────────

    def run(self) -> SupervisorResult:
        self._publish()
        if self.code_version is not None and self.reexec is not None:
            self.code = self.running_code or self.code_version()
        next_check = self.clock()
        next_code_check = self.clock() + self.poll_s
        try:
            while True:
                # A ledger held past the busy timeout (an fsync stall, a long writer)
                # fails this tick only; the next one tries again, and its reconcile
                # closes a run whose child died on the same lock.
                try:
                    self._check_stop()
                    if not self.stopping:
                        self._poll_structure_notes()
                    if self._pending_idle_mark_clears:
                        for scout_id in self._pending_idle_mark_clears.copy():
                            self.ledger.clear_idle_scout(scout_id)
                            self._pending_idle_mark_clears.remove(scout_id)
                        self._publish(scouts_only=True)
                        next_check = self.clock()
                    if self._reap() or self._identify_children():
                        next_check = self.clock()  # a slot opened: look again at once
                    # Completion and status writes can take time. Honor a stop that landed
                    # during them before restarting or filling the newly freed slots.
                    self._check_stop()
                    if not self.stopping and self.code is not None and self.restart_to is None:
                        if self.clock() >= next_code_check:
                            next_code_check = self.clock() + self.poll_s
                            self._check_code()
                    # Finish deferred marker cleanup before it would be lost on exit or exec.
                    if (
                        not self.stopping
                        and self.restart_to is not None
                        and not self._pending_idle_mark_clears
                    ):
                        self._restart()  # returns only when the process was not replaced
                        next_check = self.clock()
                    checked, spawned = False, 0
                    if (
                        not self.stopping
                        and self.restart_to is None
                        and not self._limit_reached()
                        and self.clock() >= next_check
                    ):
                        spawned = self._fill()
                        checked = True
                        next_check = self.clock() + self.poll_s
                    draining = self.stopping or self._limit_reached()
                    if draining:
                        self._report_leeboard_holds([])
                    if not self.children and not self._pending_idle_mark_clears:
                        if draining:
                            break
                        if not self.watch and checked and not spawned:
                            break
                except sqlite3.OperationalError as exc:
                    if not is_busy(exc):
                        raise
                    self._ledger_busy("tick", exc)
                self.sleep(self.tick)
        finally:
            try:
                self._stop_structure_notes()
            finally:
                self.leeboard_holds = []
                self._publish()
        reason = (
            "stopped" if self.result.stopped else "max_runs" if self._limit_reached() else "drained"
        )
        # Only the recorded background worker has a record to update.
        update_record(
            os.getpid(),
            {"exit": {"at": datetime.now(UTC).isoformat(), "reason": reason}},
            self.data_dir,
        )
        self.result.paused = self.ledger.is_paused()
        return self.result

    def _check_stop(self) -> None:
        if self.stopping or not self.stop_file.exists():
            return
        self.stop_file.unlink(missing_ok=True)
        self.stopping = True
        self.result.stopped = True
        self._say(
            {"stopping": True, "running": len(self.children)},
            f"stop requested; waiting for {len(self.children)} running run(s)",
        )
        self._stop_structure_notes()

    def _limit_reached(self) -> bool:
        return self.max_runs is not None and self.started >= self.max_runs

    def _may_start(self) -> bool:
        if self.stopping or self.restart_to is not None or self._limit_reached():
            return False
        # A drafts pass and its own check share a slot; a scout and its check do not.
        drafts_pids = {child.process.pid for child in self.children if child.kind == "drafts"}
        checks = sum(check["pid"] not in drafts_pids for check in active_checks(self.data_dir))
        return len(self.children) + checks < self.max_parallel

    # ── restarting on new code ────────────────────────────────────────

    def _check_code(self) -> None:
        current = self.code_version() if self.code_version is not None else None
        if current is None or self.code is None or current.tree == self.code.tree:
            return
        self.restart_to = current
        running = len(self.children)
        self._say(
            {"code_changed": {"from": self.code.commit, "to": current.commit, "running": running}},
            f"helmraiser code changed ({self.code.short} → {current.short}); "
            f"restarting now; keeping {running} running child(ren)",
        )

    def _restart(self) -> None:
        old, new = self.code, self.restart_to
        assert old is not None and new is not None and self.reexec is not None
        text = f"worker restarted on new code ({old.short} → {new.short})"

        def announce() -> None:
            restarted = {"at": datetime.now(UTC).isoformat(), "from": old.commit, "to": new.commit}
            update_record(os.getpid(), {"restarted": restarted}, self.data_dir)
            self._say({"restarting": {"from": old.commit, "to": new.commit}}, text)
            self.alert(text)

        publication = self._progress_publication
        self._stop_structure_notes()
        # A stop may have arrived during the child's termination grace period.
        self._check_stop()
        if self.stopping:
            return
        handoff = []
        for child in self.children:
            entry = child.restart_dict()
            if child.kind == "run" and child.run_id is None:
                entry["run_id"] = self._child_run_id(child)
            handoff.append(entry)
        update_record(os.getpid(), {"restart_children": handoff}, self.data_dir)
        os.environ[RESTART_CHILDREN_ENV] = json.dumps({"pid": os.getpid(), "children": handoff})
        problem = self.reexec(new, announce)
        update_record(os.getpid(), {"restart_children": None}, self.data_dir)
        os.environ.pop(RESTART_CHILDREN_ENV, None)
        self._say(
            {"restart_failed": {"to": new.commit, "error": problem}},
            f"not restarted on new code ({new.short}): {problem}; staying on {old.short}",
        )
        self.alert(f"worker not restarted on new code ({new.short}): {problem}")
        # Serve on; try again only when the code changes again.
        self.code, self.restart_to = new, None
        # Both the failed replacement and publication can take time before _fill resumes.
        self._check_stop()
        if not self.stopping and publication is not None:
            self._publish_progress_reports(publication.now, publication.projects)
            self._check_stop()

    def _child_run_id(self, child: Child) -> str | None:
        """Best-effort ID lookup, only with a matching run and child task lock."""
        path = Path(child.project) / ".helmraiser" / "state.db"
        if not path.is_file():
            return None
        try:
            state = StateManager(path)
            for run in self.ledger.list_runs(project=child.project):
                lock = state.get_run_lock(str(run["run_id"]))
                if lock and lock["pid"] == child.process.pid:
                    return str(run["run_id"])
        except Exception:
            pass  # Optional metadata must not prevent an otherwise valid restart.
        return None

    def _identify_children(self) -> bool:
        changed = False
        for child in self.children:
            if child.kind != "run" or child.process.pid in self.registered:
                continue
            run_id = self._child_run_id(child)
            if run_id is not None and (child.run_id is None or child.run_id == run_id):
                child.run_id = run_id
                self.registered.add(child.process.pid)
                changed = True
        if changed:
            self._publish()
        return changed

    def _run_scope(self) -> ProjectScope:
        self._identify_children()
        blocked = self._backing_off(set(self.backoff))
        project_children = [
            child for child in self.children if child.kind not in ("batch", "drafts")
        ]
        for project in {child.project for child in project_children}:
            children = [child for child in project_children if child.project == project]
            if any(c.kind == "scout" or c.process.pid not in self.registered for c in children):
                blocked.add(project)
                continue
            try:
                pairs = [
                    self.ledger.pair_for_run(c.run_id) if c.run_id is not None else None
                    for c in children
                ]
                # Both runs of a pair take one slot.
                slots = {
                    ("pair", pair["id"]) if pair is not None else ("pid", child.process.pid)
                    for child, pair in zip(children, pairs, strict=True)
                }
                if len(slots) >= effective_run_limit(
                    Path(project), self.run_config
                ) and not self._arm_waiting([pair for pair in pairs if pair is not None]):
                    blocked.add(project)
            except Exception as exc:
                self._project_error(project, "task", exc)
                blocked.add(project)
        return self.scope.without(blocked)

    def _arm_waiting(self, pairs: list[dict[str, Any]]) -> bool:
        """One of ``pairs`` (those of a project's children) has a run that waits for a
        child: the second run before its start, or either run handed back. It shares
        the slot of the pair's running run, so the project stays open at its run limit;
        the ledger's own admission still holds the project's other tasks."""
        running = {child.run_id for child in self.children}
        for pair in pairs:
            for run_id in (pair["run_x"], pair["run_y"]):
                row = self.ledger.get_run(run_id) if run_id not in running else None
                if row is not None and row["status"] == RESUMING_RUN_STATUS:
                    return True
        return False

    # ── starting children ─────────────────────────────────────────────

    def _sweep_worktrees(self) -> None:
        if not self.watch:
            return
        now = self.clock()
        if (
            self.last_worktree_sweep is not None
            and now - self.last_worktree_sweep < WORKTREE_SWEEP_INTERVAL_S
        ):
            return
        self.last_worktree_sweep = now
        self._sweep_reported_drafts()
        self._sweep_dead_scouts()
        self._sweep_progress_reports()
        try:
            busy = {child.project for child in self.children}
            projects = sorted(
                {
                    str(row["project"])
                    for row in self.ledger.list_runs()
                    if self.scope.matches(str(row["project"])) and row["project"] not in busy
                }
            )
        except Exception as exc:
            self._say({"cleanup_error": str(exc)}, f"worktree cleanup failed: {exc}")
            return
        sweep_at = self.wall_clock()
        for project in projects:
            try:
                entries = clean_worktrees(
                    self.ledger,
                    config=self.run_config,
                    project=Path(project),
                    now=sweep_at,
                )
                removed = [entry for entry in entries if entry["action"] == "removed"]
                if removed:
                    self._say(
                        {"cleaned": removed},
                        "\n".join(
                            f"cleaned {entry['run_id']} ({entry['reason']}): "
                            f"{entry['worktree_path']}"
                            for entry in removed
                        ),
                    )
            except Exception as exc:
                self._say(
                    {"cleanup_error": str(exc), "project": project},
                    f"worktree cleanup failed for {project}: {exc}",
                )

            try:
                fixes = clean_discarded_fixes(
                    self.ledger, config=self.run_config, project=Path(project), now=sweep_at
                )
                cleaned_fixes = []
                for row in fixes:
                    removed_refs = [ref for ref in row["refs"] if ref["action"] == "removed"]
                    if removed_refs:
                        cleaned_fixes.append({**row, "refs": removed_refs})
                if cleaned_fixes:
                    self._say(
                        {"cleaned_fixes": cleaned_fixes},
                        "\n".join(
                            f"cleaned discarded fix {row['run_id']} in {project}: {ref['ref']}"
                            for row in cleaned_fixes
                            for ref in row["refs"]
                        ),
                    )
            except Exception as exc:
                error = type(exc).__name__
                self._say(
                    {"fix_cleanup_error": error, "project": project},
                    f"discarded fix cleanup failed for {project}: {error}",
                )

            try:
                # A deleted project keeps its ledger rows; there is nothing to maintain.
                if not Path(project).is_dir() or any(
                    row["status"] in {"starting", "running"}
                    for row in self.ledger.list_runs(project=project)
                ):
                    continue
                worktree_manager(Path(project)).run_maintenance()
            except Exception as exc:
                self._say(
                    {"maintenance_error": str(exc), "project": project},
                    f"git maintenance failed for {project}: {exc}",
                )

    def _sweep_reported_drafts(self) -> None:
        try:
            from helmraiser.loop.scout import close_stale_reported

            projects = sorted(
                {
                    row["project"]
                    for row in self.ledger.list_tasks(status="reported")
                    if self.scope.matches(row["project"])
                }
            )
        except Exception as exc:
            self._say({"reported_close_error": str(exc)}, f"reported draft sweep failed: {exc}")
            return

        now = self.wall_clock()
        any_closed = False
        for project in projects:
            try:
                entries = close_stale_reported(
                    self.ledger, self.run_config, project=project, now=now
                )
            except Exception as exc:
                self._say(
                    {"reported_close_error": str(exc), "project": project},
                    f"reported draft sweep failed for {project}: {exc}",
                )
                continue
            closed = [entry for entry in entries if entry["action"] == "closed"]
            if closed:
                any_closed = True
                self._say(
                    {"closed_reported": closed},
                    "\n".join(
                        " ".join(
                            f"closed {entry['task_id']} {entry['title']} "
                            f"(reported at {entry['reported_at']})".splitlines()
                        )
                        for entry in closed
                    ),
                )
            for entry in entries:
                if entry["action"] == "error":
                    task_id, error = entry["task_id"], entry["error"]
                    self._say(
                        {"reported_close_error": error, "project": project, "task_id": task_id},
                        f"reported draft close failed for {task_id}: {error}",
                    )

        if any_closed:
            try:
                write_status(self.ledger, self.data_dir)
            except Exception as exc:
                self._say(
                    {"reported_close_error": str(exc), "stage": "status"},
                    f"status write after closing reported drafts failed: {exc}",
                )

    def _sweep_dead_scouts(self) -> None:
        from helmraiser.cli.commands import WorkerTerminated

        try:
            from helmraiser.loop.scout_recovery import recover_dead_scouts

            entries = recover_dead_scouts(
                self.ledger, self.data_dir, now=self.wall_clock(), scope=self.scope.matches
            )
        except WorkerTerminated:
            raise
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            self._say({"scout_recovery_error": error}, f"scout recovery sweep failed: {error}")
            return

        closed = [entry for entry in entries if entry["action"] == "closed"]
        if closed:
            self._say(
                {"closed_scouts": closed},
                "\n".join(f"closed dead scout {e['scout_id']} for {e['project']}" for e in closed),
            )
        for entry in entries:
            if "error" in entry:
                scout_id, project, error = entry["scout_id"], entry["project"], entry["error"]
                self._say(
                    {"scout_recovery_error": error, "project": project, "scout_id": scout_id},
                    f"scout recovery failed for {scout_id} ({project}): {error}",
                )

        if closed:
            try:
                with _progress_sweep_sigterm():
                    write_status(self.ledger, self.data_dir)
            except WorkerTerminated:
                raise
            except Exception as exc:
                error = str(exc) or type(exc).__name__
                self._say(
                    {"scout_recovery_error": error, "stage": "status"},
                    f"status write after closing dead scouts failed: {error}",
                )

    def _sweep_progress_reports(self) -> None:
        from helmraiser.cli.commands import WorkerTerminated

        try:
            now = self.wall_clock()
            today = datetime.fromtimestamp(now, UTC).date()
            if self.last_progress_date is not None and today <= self.last_progress_date:
                return
            self.last_progress_date = today
        except WorkerTerminated:
            raise
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            self._say({"progress_write_error": error}, f"progress report sweep failed: {error}")
            return

        if self.spawn_structure_notes is None:
            self._publish_progress_reports(now)
            return

        # Dispatch can advance a project's only recent task past the sweep's cutoff.
        # Save the project keys, not a ledger transaction: notes must be read after the pass.
        try:
            with _progress_sweep_sigterm():
                from helmraiser.loop.progress import progress_projects

                projects = progress_projects(self.ledger, now=now, scope=self.scope.matches)
        except WorkerTerminated:
            raise
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            self._say({"progress_write_error": error}, f"progress report sweep failed: {error}")
            projects = None  # Fall back to discovery at publication.

        if self._structure_notes is None:
            self._start_structure_notes(now, projects, self.spawn_structure_notes)
        else:
            # A previous date may still have a live pass after its pages were published.
            self._progress_publication = _ProgressPublication(
                now, projects, self.clock() + STRUCTURE_NOTES_WAIT_S, needs_start=True
            )

    def _start_structure_notes(
        self,
        now: float,
        projects: list[str] | None,
        spawn: StructureNoteSpawn,
        *,
        deadline: float | None = None,
    ) -> None:
        from helmraiser.cli.commands import WorkerTerminated

        directory: Path | None = None
        errors: list[str] = []
        with _defer_structure_note_sigterm():
            try:
                directory = Path(tempfile.mkdtemp(prefix="structure-notes-", dir=self.data_dir))
                output = directory / "stdout.json"
                process = spawn(output)
                self._structure_notes = _StructureNotePass(process, output)
            except WorkerTerminated:
                raise
            except Exception as exc:
                errors.append(str(exc) or type(exc).__name__)
            else:
                self._progress_publication = _ProgressPublication(
                    now,
                    projects,
                    self.clock() + STRUCTURE_NOTES_WAIT_S if deadline is None else deadline,
                    needs_start=False,
                )
                self._say(
                    {"structure_notes_started": {"pid": process.pid}},
                    f"started pending structure notes (pid {process.pid})",
                )
                return
            finally:
                if directory is not None and self._structure_notes is None:
                    _remove_structure_note_output(directory, errors)
        error = "; ".join(errors)
        self._say(
            {"structure_notes_start_error": error},
            f"could not start pending structure notes: {error}",
        )
        self._publish_progress_reports(now, projects)

    def _poll_structure_notes(self) -> None:
        child = self._structure_notes
        if child is not None and (code := child.poll()) is not None:
            with _defer_structure_note_sigterm():
                self._finish_structure_notes(child, code)

        pending = self._progress_publication
        if pending is None:
            return
        if self.clock() < pending.deadline:
            if self._structure_notes is not None:
                return
            if (
                pending.needs_start
                and not self.ledger.is_paused()
                and self.clock() < pending.deadline
            ):
                spawn = self.spawn_structure_notes
                assert spawn is not None
                self._progress_publication = None
                self._start_structure_notes(
                    pending.now, pending.projects, spawn, deadline=pending.deadline
                )
                return
        self._progress_publication = None
        self._publish_progress_reports(pending.now, pending.projects)

    def _stop_structure_notes(self) -> None:
        self._progress_publication = None
        child = self._structure_notes
        if child is None:
            return
        with _defer_structure_note_sigterm():
            code = child.poll()
            if code is None:
                child.process.terminate()
                try:
                    code = child.process.wait(timeout=STRUCTURE_NOTES_TERM_GRACE_S)
                except subprocess.TimeoutExpired:
                    child.process.kill()
                    code = child.process.wait()
            self._finish_structure_notes(child, code)

    def _finish_structure_notes(self, child: _StructureNotePass, code: int) -> None:
        errors = [child.poll_error] if child.poll_error is not None else []
        counts = {"written": 0, "failed": 0, "skipped": 0}
        try:
            _read_structure_note_output(child.output, counts, errors)
        finally:
            _remove_structure_note_output(child.output.parent, errors)
            self._structure_notes = None
        pid = child.process.pid
        text = f"pending structure notes finished (pid {pid}, exit {code}): " + ", ".join(
            f"{count} {key}" for key, count in counts.items()
        )
        self._say(
            {
                "structure_notes_finished": {
                    "pid": pid,
                    "exit_code": code,
                    **counts,
                    "errors": errors,
                }
            },
            "\n".join([text, *errors]),
        )

    def _publish_progress_reports(self, now: float, projects: list[str] | None = None) -> None:
        from helmraiser.cli.commands import WorkerTerminated

        try:
            with _progress_sweep_sigterm():
                from helmraiser.loop.progress_write import (
                    write_progress_overview,
                    write_progress_reports,
                )

                scope = self.scope.matches
                structure_cache: StructureCache = {}
                try:
                    entries = write_progress_reports(
                        self.ledger,
                        self.data_dir,
                        now=now,
                        scope=scope,
                        projects=projects,
                        structure_cache=structure_cache,
                    )
                except WorkerTerminated:
                    raise
                except Exception as exc:
                    error = str(exc) or type(exc).__name__
                    self._say(
                        {"progress_write_error": error}, f"progress report sweep failed: {error}"
                    )
                    entries = []
                else:
                    if projects is None:
                        projects = [entry["project"] for entry in entries]
                try:
                    entries.append(
                        write_progress_overview(
                            self.ledger,
                            self.data_dir,
                            now=now,
                            scope=scope,
                            projects=projects,
                            structure_cache=structure_cache,
                        )
                    )
                except WorkerTerminated:
                    raise
                except Exception as exc:
                    entries.append(
                        {
                            "project": None,
                            "written": [],
                            "skipped": [],
                            "error": str(exc) or type(exc).__name__,
                        }
                    )
        except WorkerTerminated:
            raise
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            self._say({"progress_write_error": error}, f"progress report sweep failed: {error}")
            return

        for entry in entries:
            project, paths, error = entry["project"], entry["written"], entry["error"]
            if paths:
                label = "progress overview" if project is None else "progress report"
                self._say(
                    {"progress_written": paths, "project": project},
                    "\n".join(f"wrote {label}: {path}" for path in paths),
                )
            if error is not None:
                message = (
                    f"progress overview failed: {error}"
                    if project is None
                    else f"progress report sweep failed for {project}: {error}"
                )
                self._say({"progress_write_error": error, "project": project}, message)

    def _batches_enabled(self) -> bool:
        return self.spawn_batch is not None and self.scope.include is None

    def _reconcile_batches(self) -> None:
        children = {child.process.pid: child for child in self.children}
        for job in self.ledger.list_batch_jobs("running"):
            pid, job_id = job["pid"], job["job_id"]
            if type(pid) is int and pid > 1:
                child = children.get(pid)
                if child is not None:
                    if child.kind == "batch" and child.job_id == job_id:
                        continue
                elif batch_pid_alive(pid, job_id):
                    continue
            self._pause_lost_batch(job_id, pid, "worker lost")

    def _batch_check_error(self, job_id: str, stage: str, error: str) -> None:
        self._say(
            {"batch_check_error": {"job_id": job_id, "stage": stage, "error": error}},
            f"batch {job_id}: {stage} check failed: {error}",
        )

    def _resume_batches(self, now: float) -> None:
        for job in admission.resumable_batches(
            self.ledger,
            self.run_config,
            now,
            no_caps=self.no_caps,
            on_error=lambda job_id, error: self._batch_check_error(job_id, "resume", error),
        ):
            job_id = job["job_id"]
            # The owner may have changed the pause during the eligibility check.
            # Serialize the recheck and transition with `batch pause|resume|cancel`.
            try:
                with (self.data_dir / "batch-move.lock").open("ab") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue  # An owner action is in progress. Retry next pass.
                    current = self.ledger.get_batch_job(job_id)
                    if current is None or current["pause_kind"] != job["pause_kind"]:
                        continue
                    moved = self.ledger.move_batch_job(job_id, "queued", from_=["paused"])
            except OSError as exc:
                self._batch_check_error(job_id, "resume", str(exc))
                continue
            if moved:
                reason = job["pause_reason"] or job["pause_kind"]
                self._say(
                    {"batch_resumed": {"job_id": job_id, "reason": reason}},
                    f"batch resumed {job_id}: {reason}",
                )

    def _fill(self) -> int:
        batches_enabled = self._batches_enabled()
        if batches_enabled:
            self._reconcile_batches()
        self._identify_children()
        in_flight = {child.project for child in self.children}
        self._reconcile(self.scope.without(self._backing_off(set(self.errors))))
        paused = self.ledger.is_paused()
        if paused:
            if self.paused is None:
                self._say({"paused": paused}, f"queue paused: {paused.get('reason')}; waiting")
            self.paused = paused
            self._idle_last_seen.clear()
            self._report_leeboard_holds([])
            return 0
        self.paused = None
        self._sweep_worktrees()
        sync_scope = self.scope.without(in_flight | self._backing_off(set(self.backoff)))
        for payload in self.base_sync.check(self.ledger, sync_scope, config=self.run_config):
            self._say({"base_sync": payload}, base_sync_text(payload))
        if self.begin_pass is not None:
            try:
                self.begin_pass()
            except Exception as exc:
                # Never schedule against stale caps if configuration can't be loaded.
                self._say({"scheduling_error": str(exc)}, f"scheduling pass failed: {exc}")
                return 0
        checked_at = self.wall_clock()
        if batches_enabled:
            self._resume_batches(checked_at)
        skips: dict[str, tuple[dict[str, Any], str]] = {}
        batch_errors: set[str] = set()
        spawned = 0
        while self._may_start():
            # Recomputed each time: a start, or a project error, changes it.
            scope = self._run_scope()
            resumable = self.ledger.next_resumable(
                scope=scope,
                config=self.run_config,
                exclude={c.run_id for c in self.children if c.run_id is not None},
            )
            if resumable is not None:
                project, run_id = str(resumable["project"]), str(resumable["run_id"])
            else:
                item = self._next_task(scope, skips, batch_errors)
                if item is None:
                    break
                kind, row = item
                if kind == "batch":
                    if self._start_batch(row):
                        spawned += 1
                    continue
                project, run_id = str(row["project"]), None
            if self._start(project, run_id):
                spawned += 1
        self._report_skips(skips)
        if self.survey_holds is not None:
            rows: list[dict[str, Any]] = []
            try:
                survey = self.survey_holds(self.scope, checked_at)
                if survey.paused is None:
                    rows = [
                        {
                            **skip.payload,
                            "task_id": skip.task_id,
                            "text": skip.text,
                            "checked_at": checked_at,
                        }
                        for skip in survey.skips
                        if skip.kind == "leeboard"
                    ]
            except Exception as exc:
                self._say({"leeboard_survey_error": str(exc)}, f"Leeboard survey failed: {exc}")
            self._report_leeboard_holds(rows)
        spawned += self._fill_drafts()
        if self.watch and self.spawn_scout is not None and self.scout_config is not None:
            spawned += self._fill_scouts()
        return spawned

    def _fill_drafts(self) -> int:
        if (
            not self.watch
            or self.spawn_drafts is None
            or any(child.kind == "drafts" for child in self.children)
            or not self._may_start()
        ):
            return 0

        from helmraiser.cli.commands import WorkerTerminated
        from helmraiser.loop.scout_auto import can_start_waiting_draft_pass

        try:
            config = load_config()
            projects = configured_focus_projects(config)
        except WorkerTerminated:
            raise
        except Exception as exc:
            error = str(exc)
            if error != self._last_drafts_settings_error:
                self._last_drafts_settings_error = error
                self._drafts_error(None, "settings", error)
            return 0
        self._last_drafts_settings_error = None

        scouting = {child.project for child in self.children if child.kind == "scout"}
        for repo in projects:
            project = str(repo)
            if not self.scope.matches(project) or project in scouting:
                continue
            now = self.clock()
            if now - self._drafts_last_look.get(project, float("-inf")) < DRAFTS_LOOK_INTERVAL_S:
                continue
            try:
                eligible = can_start_waiting_draft_pass(repo, self.ledger, self.data_dir, config)
            except WorkerTerminated:
                raise
            except Exception as exc:
                if isinstance(exc, sqlite3.OperationalError) and is_busy(exc):
                    raise
                self._drafts_last_look[project] = now
                self._drafts_error(project, "check", str(exc))
                continue
            self._drafts_last_look[project] = now
            if eligible:
                self._check_stop()
                if not self._may_start():
                    return 0
                if self._start_drafts(project):
                    return 1
        return 0

    def _fill_scouts(self) -> int:
        spawned = 0
        config = self.scout_config or {}
        for request in self.ledger.list_scout_requests():
            if not self._may_start():
                break
            project = str(request["project"])
            in_flight = {child.project for child in self.children}
            if project in in_flight or project in self._backing_off(set(self.backoff)):
                continue
            if not self.scope.matches(project):
                continue
            try:
                scout_gate(
                    Path(project),
                    self.ledger,
                    config,
                    self.wall_clock(),
                    refresh=False,
                    ignore_enabled_and_cooldown=True,
                    lens=request["lens"],
                )
            except ScoutError:
                continue
            except Exception as exc:
                self._project_error(project, "scout", exc)
                continue
            if self._start_scout(project, int(request["id"])):
                spawned += 1
        from helmraiser.loop.scout_lenses import scout_lens_settings
        from helmraiser.loop.scout_state import scout_order_key

        settings = scout_lens_settings(config, self.ledger)
        candidates = []
        for repo in configured_focus_projects(config):
            for lens, values in settings.items():
                if not values["auto"]:
                    continue
                try:
                    due, last_lens_success = scout_order_key(repo, self.ledger, config, lens=lens)
                    candidates.append((due, str(repo), last_lens_success, lens))
                except Exception as exc:
                    self._project_error(str(repo), "scout", exc)
        for _, project, _, lens in sorted(candidates):
            repo = Path(project)
            if not self._may_start():
                break
            project = str(repo)
            in_flight = {child.project for child in self.children}
            if project in in_flight or project in self._backing_off(set(self.backoff)):
                continue
            if not self.scope.matches(project):
                continue
            try:
                scout_gate(
                    repo,
                    self.ledger,
                    config,
                    self.wall_clock(),
                    refresh=False,
                    lens=lens,
                    automatic=True,
                )
            except ScoutError:
                continue
            except Exception as exc:
                self._project_error(project, "scout", exc)
                continue
            if self._start_scout(project, None, lens):
                spawned += 1
        return spawned + self._fill_idle_scouts(config)

    def _fill_idle_scouts(self, config: dict[str, Any]) -> int:
        previous = self._idle_last_seen
        self._idle_last_seen = {}
        try:
            settings = idle_settings(config)
        except ScoutError as exc:
            text = str(exc)
            if text != self._last_idle_settings_error:
                self._say({"idle_scout_error": text}, f"idle scout settings: {text}")
                self._last_idle_settings_error = text
            return 0
        self._last_idle_settings_error = None
        if not settings.enabled:
            return 0

        spawned = 0
        observed = False
        paused_projects = set(configured_paused_projects(config))
        for repo in configured_focus_projects(config):
            project = str(repo)
            if (
                repo in paused_projects
                or not self.scope.matches(project)
                or (settings.projects and repo not in settings.projects)
            ):
                continue
            # Keep observing even while all slots are occupied.
            try:
                head = head_commit(repo)
                now = self.wall_clock()
                self.ledger.observe_head(project, head, now)
                if project_idle(self.ledger, repo, now, settings):
                    if project in previous:
                        seconds = min(now - previous[project], max(120.0, 2 * self.poll_s))
                        if seconds > 0:
                            self.ledger.add_idle_seconds(project, now, seconds)
                    self._idle_last_seen[project] = now
            except Exception as exc:
                self._project_error(project, "scout", exc)
                continue
            observed = True
            if (
                not self._may_start()
                or any(child.project == project for child in self.children)
                or project in self._backing_off(set(self.backoff))
            ):
                continue
            try:
                # A direct scout has a ledger row but no supervised child.
                if any(row["outcome"] == "running" for row in self.ledger.list_scouts(project)):
                    continue
                lens = pick_idle_lens(repo, self.ledger, config, now, settings, current_head=head)
                scout_gate(
                    repo,
                    self.ledger,
                    config,
                    now,
                    refresh=False,
                    lens=lens,
                    idle=True,
                    current_head=head,
                )
            except ScoutError:
                continue
            except Exception as exc:
                self._project_error(project, "scout", exc)
                continue
            if self._start_scout(project, None, lens, idle=True):
                spawned += 1
        if observed:
            self._publish(scouts_only=True)
        return spawned

    def _backing_off(self, projects: set[str]) -> set[str]:
        now = self.clock()
        return {project for project in projects if self.backoff.get(project, 0.0) > now}

    def _next_task(
        self,
        scope: ProjectScope,
        skips: dict[str, tuple[dict[str, Any], str]],
        batch_errors: set[str],
    ) -> tuple[Literal["task", "batch"], dict[str, Any]] | None:
        excluded = set(skips)
        batches_enabled = self._batches_enabled()
        if batches_enabled:
            now = self.clock()
            self.batch_backoff = {
                job_id: until for job_id, until in self.batch_backoff.items() if until > now
            }
            excluded.update(self.batch_backoff)
            excluded.update(batch_errors)
            excluded.update(
                c.job_id for c in self.children if c.kind == "batch" and c.job_id is not None
            )
        decision = self.decide(scope, excluded)
        for project in decision.checked_projects:
            self._clear_error(project, "task")
        for error in decision.errors:
            self._project_error(error.project, "task", error.error)
        for skip in decision.skips:
            skips[skip.task_id] = (dict(skip.payload), skip.text)
        if batches_enabled:
            for skip in decision.batch_skips:
                if skip.kind == "batch_error":
                    batch_errors.add(skip.task_id)
                    self._batch_check_error(skip.task_id, "admission", str(skip.payload["error"]))
            if decision.next_batch is not None:
                return "batch", decision.next_batch
        if decision.next_task is not None:
            return "task", decision.next_task
        return None

    def _report_skips(self, skips: dict[str, tuple[dict[str, Any], str]]) -> None:
        """Say each skip once, and again only when its reason changes."""
        for task_id, (payload, text) in skips.items():
            if self.reported_skips.get(task_id) != text:
                self._say({"skipped": task_id, **payload}, f"skipped {task_id}: {text}")
        current = {task_id: text for task_id, (_payload, text) in skips.items()}
        changed = current != self.reported_skips
        self.reported_skips = current
        self.result.skipped = set(skips)
        if changed:
            self._publish()

    def _report_leeboard_holds(self, rows: list[dict[str, Any]]) -> None:
        if rows == self.leeboard_holds and not self._leeboard_holds_pending:
            return
        self.leeboard_holds = rows
        self._leeboard_holds_pending = True
        try:
            self._publish()
        except Exception as exc:
            self._say(
                {"leeboard_survey_publish_error": str(exc)},
                f"Leeboard survey publish failed: {exc}",
            )

    def _start(self, project: str, run_id: str | None) -> bool:
        output = self.data_dir / "worker-children" / f"{uuid.uuid4().hex}.jsonl"
        output.parent.mkdir(parents=True, exist_ok=True)
        try:
            process = self.spawn(project, output)
        except Exception as exc:
            output.unlink(missing_ok=True)
            self._project_error(project, "start", exc)
            return False
        self._clear_error(project, "start")
        stat = _read_child_stat(process.pid)
        child = Child(
            project,
            process,
            output,
            self.wall_clock(),
            run_id,
            start_token=stat[1] if stat else None,
            code_commit=os.environ.get("HELMRAISER_CODE_SNAPSHOT"),
        )
        self.children.append(child)
        self.started += 1
        text = f"started {project} (pid {process.pid})"
        if run_id is not None:
            text += f", resuming run {run_id}"
        self._say({"started": child.as_dict()}, text)
        self._publish()
        return True

    def _start_batch(self, job: dict[str, Any]) -> bool:
        assert self.spawn_batch is not None
        job_id = str(job["job_id"])
        output = self.data_dir / "worker-children" / f"{uuid.uuid4().hex}.jsonl"
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
            process = self.spawn_batch(job_id, output)
        except Exception as exc:
            try:
                output.unlink(missing_ok=True)
            except OSError:
                pass  # Cleanup must not hide the start error or skip backoff.
            self.batch_backoff[job_id] = self.clock() + BATCH_RETRY_BACKOFF_S
            self._say(
                {"batch_start_error": {"job_id": job_id, "error": str(exc)}},
                f"batch start failed {job_id}: {exc}",
            )
            return False
        stat = _read_child_stat(process.pid)
        child = Child(
            f"batch:{job_id}",
            process,
            output,
            self.wall_clock(),
            kind="batch",
            job_id=job_id,
            start_token=stat[1] if stat else None,
            code_commit=os.environ.get("HELMRAISER_CODE_SNAPSHOT"),
        )
        self.children.append(child)
        self._say({"batch_started": child.as_dict()}, f"batch started {job_id}")
        self._publish()
        return True

    def _start_drafts(self, project: str) -> bool:
        from helmraiser.cli.commands import WorkerTerminated

        assert self.spawn_drafts is not None
        output = self.data_dir / "worker-children" / f"{uuid.uuid4().hex}.jsonl"
        try:
            output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            process = self.spawn_drafts(project, output)
        except Exception as exc:
            with suppress(OSError):
                output.unlink(missing_ok=True)
            if isinstance(exc, WorkerTerminated):
                raise
            self._drafts_error(project, "start", str(exc))
            return False
        stat = _read_child_stat(process.pid)
        child = Child(
            project,
            process,
            output,
            self.wall_clock(),
            kind="drafts",
            start_token=stat[1] if stat else None,
            code_commit=os.environ.get("HELMRAISER_CODE_SNAPSHOT"),
        )
        self.children.append(child)
        event = {"drafts_started": child.as_dict()}
        self._say(event, _event_text(event))
        self._publish()
        return True

    def _start_scout(
        self, project: str, request_id: int | None, lens: str = "state", *, idle: bool = False
    ) -> bool:
        assert self.spawn_scout is not None
        request = self.ledger.get_scout_request(request_id) if request_id is not None else None
        lens = request["lens"] if request else lens
        scout_id = str(uuid.uuid4())
        # The child consumes the request atomically with its scout record. Until
        # then it stays pending, including if this worker dies before spawning.
        output = self.data_dir / "worker-children" / f"{uuid.uuid4().hex}.jsonl"
        marked = False
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
            if idle:
                observation = self.ledger.head_observation(project)
                if observation is None:
                    raise ScoutError("no HEAD observation for idle scout")
                self.ledger.mark_idle_scout(
                    scout_id, project, observation["head"], self.wall_clock()
                )
                marked = True
                process = self.spawn_scout(project, output, scout_id, request_id, lens, idle=True)
            else:
                process = self.spawn_scout(project, output, scout_id, request_id, lens)
        except Exception as exc:
            if marked:
                self._clear_idle_scout_mark(scout_id)
            output.unlink(missing_ok=True)
            self._project_error(project, "scout", exc)
            return False
        stat = _read_child_stat(process.pid)
        child = Child(
            project,
            process,
            output,
            self.wall_clock(),
            start_token=stat[1] if stat else None,
            code_commit=os.environ.get("HELMRAISER_CODE_SNAPSHOT"),
            kind="scout",
            scout_id=scout_id,
            request_id=request_id,
            lens=lens,
        )
        self.children.append(child)
        self._say(
            {"scout_started": child.as_dict()},
            f"scout started {project} lens={lens} (pid {process.pid})",
        )
        self._publish()
        return True

    def _reconcile(self, scope: ProjectScope, *, dead_worker_pids: set[int] | None = None) -> None:
        """Reconcile phantom runs one project at a time, so that one project's broken
        state cannot keep the other projects' phantoms open."""
        scope = scope.without(
            {c.project for c in self.children if c.kind == "run" and c.run_id is None}
        )
        protected = {c.run_id for c in self.children if c.run_id is not None}
        projects = sorted(
            {
                str(run["project"])
                for run in self.ledger.list_runs()
                if str(run["status"]) not in TERMINAL_RUN_STATUSES
                and str(run["status"]) not in IDLE_RUN_STATUSES
                and scope.matches(str(run["project"]))
            }
        )
        for project in projects:
            try:
                project_scope = ProjectScope(frozenset({project}))
                phantoms = find_phantom_runs(
                    self.ledger,
                    project_scope,
                    dead_worker_pids=dead_worker_pids,
                    exclude_run_ids=protected,
                )
                reconciled = reconcile(self.ledger, phantoms, self.controller)
            except Exception as exc:
                self._project_error(project, "reconcile", exc)
                continue
            self._clear_error(project, "reconcile")
            if reconciled:
                self._say(
                    {"reconciled": reconciled},
                    "\n".join(
                        f"reconciled {item['run_id']}: {item['reason']}" for item in reconciled
                    ),
                )

    # ── project errors ────────────────────────────────────────────────

    def _project_error(self, project: str, stage: str, error: BaseException | str) -> None:
        """Report an error in one project's work, keep the project out for
        ``PROJECT_ERROR_BACKOFF_S``, and notify once per distinct error."""
        text = error if isinstance(error, str) else f"{type(error).__name__}: {error}"
        self.backoff[project] = self.clock() + PROJECT_ERROR_BACKOFF_S
        previous = self.errors.get(project)
        now = self.wall_clock()
        self.error_times[project] = now
        entry = {
            "project": project,
            "stage": stage,
            "error": text,
            "since": previous["since"] if previous else now,
            "retry_at": now + PROJECT_ERROR_BACKOFF_S,
        }
        self.errors[project] = entry
        self._say(
            {"project_error": entry},
            f"{project}: {stage} error: {text}; "
            f"not tried again for {PROJECT_ERROR_BACKOFF_S / 60:g} min",
        )
        if (project, text) not in self.alerted:
            self.alerted.add((project, text))
            if isinstance(error, BaseException):  # the traceback once, for the log
                traceback.print_exception(error, file=sys.stderr)
            self.alert(f"{Path(project).name}: {text}")
        self._publish()

    def _drafts_error(self, project: str | None, stage: str, error: str) -> None:
        event = {"drafts_error": {"project": project, "stage": stage, "error": error}}
        self._say(event, _event_text(event))
        if project is not None:
            self._alert_drafts_error(project, error)

    def _alert_drafts_error(self, project: str, error: str) -> None:
        if (project, error) not in self._drafts_alerted:
            self._drafts_alerted.add((project, error))
            self.alert(f"{Path(project).name}: draft pass: {error}")

    def _clear_error(self, project: str, stage: str, started_at: float | None = None) -> None:
        """Only a later attempt can clear an infrastructure error from a sibling."""
        if started_at is not None and started_at <= self.error_times.get(project, float("-inf")):
            return
        if self.errors.get(project, {}).get("stage") == stage:
            del self.errors[project]
            self.error_times.pop(project, None)
            self._publish()

    # ── finished children ─────────────────────────────────────────────

    def _reap(self) -> bool:
        done = []
        for child in self.children:
            exit_code = child.process.poll()
            if exit_code is not None:
                done.append((child, exit_code))
        for child, exit_code in done:
            self.children.remove(child)
            self._finish(child, exit_code)
            self.registered.discard(child.process.pid)
            if child.kind == "run":
                self._identify_children()
                self._reconcile(
                    ProjectScope(frozenset({child.project})),
                    dead_worker_pids={child.process.pid},
                )
        if done:
            self._publish()
        return bool(done)

    def _finish(self, child: Child, exit_code: int) -> None:
        if child.kind == "drafts":
            self._finish_drafts(child, exit_code)
            return
        if child.kind == "scout":
            self._finish_scout(child, exit_code)
            return
        if child.kind == "batch":
            self._finish_batch(child, exit_code)
            return
        try:
            lines = child.output.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        child.output.unlink(missing_ok=True)
        outcomes: list[dict[str, Any]] = []
        other: list[Any] = []
        for line in lines:
            if not line.strip():
                continue
            try:
                data: Any = json.loads(line)
            except ValueError:
                data = line
            if is_outcome(data):
                outcomes.append(data)
            elif not (isinstance(data, dict) and "runs" in data):  # the child's own summary
                other.append(data)
        self.result.outcomes.extend(outcomes)
        if outcomes:
            self._clear_error(child.project, "run", child.started_at)
        else:
            self.backoff[child.project] = self.clock() + NO_RUN_BACKOFF_S
        finished = {
            **child.as_dict(),
            "exit_code": exit_code,
            "runs": outcomes,
            "output": other,
        }
        if self.as_json:
            typer.echo(json.dumps({"finished": finished}))
        else:
            for outcome in outcomes:
                for text in outcome_text(outcome):
                    typer.echo(text)
            for item in other:
                if isinstance(item, dict) and item.get("error"):
                    typer.echo(f"{child.project}: error: {item['error']}")
            if not outcomes:
                typer.echo(
                    f"{child.project}: pid {child.process.pid} exited ({exit_code}) without a run;"
                    f" not tried again for {NO_RUN_BACKOFF_S / 60:g} min"
                )
        for outcome in outcomes:
            self.notify(outcome)
        if not outcomes and exit_code not in (0, EXIT_PAUSED):
            errors = [str(i["error"]) for i in other if isinstance(i, dict) and i.get("error")]
            self._project_error(
                child.project,
                "run",
                errors[-1] if errors else f"exited ({exit_code}) without a run; see the log",
            )

    def _pause_lost_batch(self, job_id: str, pid: Any, reason: str) -> None:
        # Hold the batch run invocation lock across the PID check and transition.
        # A new invocation cannot claim the job between the two ledger calls.
        try:
            with (self.data_dir / f".{job_id}.run.lock").open("ab") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return
                job = self.ledger.get_batch_job(job_id)
                if job is not None and job["status"] == "running" and job["pid"] == pid:
                    self.ledger.move_batch_job(
                        job_id,
                        "paused",
                        from_=["running"],
                        pause_kind="system",
                        pause_reason=reason,
                    )
        except OSError as exc:
            self._batch_check_error(job_id, "reconcile", str(exc))

    def _finish_batch(self, child: Child, exit_code: int) -> None:
        try:
            lines = child.output.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        child.output.unlink(missing_ok=True)
        job_id = child.job_id
        if job_id is None:
            return
        if exit_code == 5:
            self.batch_backoff[job_id] = self.clock() + BATCH_RETRY_BACKOFF_S
            return

        outcomes = []
        child_error = None
        for line in lines:
            try:
                data: Any = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(data, dict):
                if BATCH_OUTCOME_KEYS <= data.keys():
                    outcomes.append(data)
                elif isinstance(data.get("error"), str) and data["error"]:
                    child_error = data["error"]
        if len(outcomes) == 1 and outcomes[0]["job_id"] == job_id:
            outcome = outcomes[0]
            try:
                text = (
                    f"batch finished {job_id}: {outcome['outcome']}, "
                    f"{outcome['items_done']} item(s), ${outcome['cost_usd']:.6f}"
                )
            except (TypeError, ValueError, OverflowError):
                pass  # Malformed outcome; use the exit code and ledger claim below.
            else:
                self._say(
                    {"batch_finished": {**outcome, **child.as_dict(), "exit_code": exit_code}}, text
                )
                if outcome["outcome"] in ("done", "failed", "paused"):
                    self.alert(text)
                return
        if exit_code != 0:
            reason = f"child exited ({exit_code}) without an outcome"
            text = f"child exited ({exit_code}): {child_error}" if child_error else reason
            self._say(
                {
                    "batch_child_error": {
                        **child.as_dict(),
                        "exit_code": exit_code,
                        "error": child_error or reason,
                    }
                },
                f"batch {job_id}: {text}",
            )
            job = self.ledger.get_batch_job(job_id)
            if job is not None and job["status"] == "queued":
                self.batch_backoff[job_id] = self.clock() + BATCH_RETRY_BACKOFF_S
            elif job is not None and job["status"] == "running" and job["pid"] == child.process.pid:
                self._pause_lost_batch(job_id, child.process.pid, reason)

    def _finish_drafts(self, child: Child, exit_code: int) -> None:
        self._drafts_last_look[child.project] = self.clock()
        reason = None
        results: list[dict[str, Any]] = []
        valid = 0
        cli_error = None
        try:
            with child.output.open("rb") as output:
                for line in output:
                    try:
                        data = json.loads(line.decode("utf-8"))
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(data, dict):
                        continue
                    if isinstance(data.get("error"), str) and data["error"]:
                        cli_error = data["error"]
                    rows = data.get("results")
                    if (
                        data.get("project") == child.project
                        and "reason" in data
                        and (data["reason"] is None or isinstance(data["reason"], str))
                        and isinstance(rows, list)
                        and all(
                            isinstance(row, dict)
                            and isinstance(row.get("task_id"), str)
                            and isinstance(row.get("queued"), bool)
                            and isinstance(row.get("reason"), str)
                            for row in rows
                        )
                    ):
                        valid += 1
                        reason = data["reason"]
                        results = [
                            {key: row[key] for key in ("task_id", "queued", "reason")}
                            for row in rows
                        ]
        except OSError:
            valid = 0
        finally:
            with suppress(OSError):
                child.output.unlink(missing_ok=True)

        finished = {
            **child.as_dict(),
            "exit_code": exit_code,
            "reason": reason if valid == 1 else None,
            "results": results if valid == 1 else [],
        }
        error = None
        if exit_code != 0:
            error = cli_error or f"child exited ({exit_code})"
        elif valid != 1:
            error = "child returned no valid automatic queueing result"
        if error is not None:
            finished["error"] = error
        event = {"drafts_finished": finished}
        self._say(event, _event_text(event))
        if error is not None:
            self._alert_drafts_error(child.project, error)

    def _finish_scout(self, child: Child, exit_code: int) -> None:
        try:
            lines = child.output.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        child.output.unlink(missing_ok=True)
        outcomes: list[dict[str, Any]] = []
        other: list[Any] = []
        for line in lines:
            if not line.strip():
                continue
            try:
                data: Any = json.loads(line)
            except ValueError:
                data = line
            if is_scout_outcome(data):
                outcomes.append(data)
            else:
                other.append(data)
        outcome = outcomes[0] if len(outcomes) == 1 else None
        if outcome is not None and outcome.get("scout_id") != child.scout_id:
            other.append({"error": "scout outcome id does not match assigned id"})
            outcome = None
        drafts = list(outcome.get("written_task_ids") or []) if outcome is not None else []
        finished = {
            **child.as_dict(),
            "exit_code": exit_code,
            "scout_id": child.scout_id,
            "outcome": outcome.get("outcome") if outcome else None,
            "drafts": len(drafts),
            "report": outcome.get("report_path") if outcome else None,
            "output": other,
        }
        self._say(
            {"scout_finished": finished},
            f"scout finished {child.project} lens={child.lens} (pid {child.process.pid}, exit {exit_code}, "
            f"{finished['outcome'] or 'no outcome'}): {len(drafts)} draft(s)",
        )
        succeeded = exit_code == 0 and outcome is not None and outcome.get("outcome") == "succeeded"
        idle_number = next(
            (
                n
                for n, mark in enumerate(self.ledger.idle_scout_marks(child.project), 1)
                if mark["scout_id"] == child.scout_id
            ),
            None,
        )
        if idle_number is not None and idle_number <= 3:
            # Failures get only the project error, even if some drafts were written.
            if succeeded:
                self.alert(
                    f"idle scout {Path(child.project).name} ({child.lens}, {idle_number} of first 3): "
                    f"{len(drafts)} draft(s) — helmraiser drafts"
                )
        elif drafts:
            self.alert(f"{len(drafts)} drafts for {Path(child.project).name} — helmraiser drafts")
        if succeeded:
            self._clear_error(child.project, "scout")
            return
        if outcome is None and child.request_id is not None:
            request = self.ledger.get_scout_request(child.request_id)
            waiting = any(
                isinstance(item, dict) and item.get("scout_waiting") is True for item in other
            )
            if waiting or request is None or request["scout_id"] not in (None, child.scout_id):
                # A changed safety gate, cancellation, or competing child prevented
                # this scout from starting. Do not turn that into a failed scout.
                self._clear_error(child.project, "scout")
                return
        errors = [
            str(item["error"]) for item in other if isinstance(item, dict) and item.get("error")
        ]
        detail = outcome.get("error") if outcome is not None else None
        error = str(detail or (errors[-1] if errors else f"scout exited ({exit_code})"))
        if outcome is None and child.scout_id is not None:
            scout = self.ledger.get_scout(child.scout_id)
            report = RunDir(child.scout_id, self.data_dir).create().path / "scout.md"
            if not report.exists():
                report.write_text(
                    f"# Scout {child.scout_id}\n\nLens: {child.lens}\n\n## Failure\n\n{error}\n",
                    encoding="utf-8",
                )
            if scout is None:
                # The child never recorded a scout, so it did not spend the idle window.
                if idle_number is not None:
                    self._clear_idle_scout_mark(child.scout_id)
                scout_config = (self.scout_config or {}).get("routing", {}).get("scout", {})
                try:
                    self.ledger.create_scout(
                        {
                            "id": child.scout_id,
                            "project": child.project,
                            "model": str(scout_config.get("model") or "unknown"),
                            "request_id": child.request_id,
                            "lens": child.lens,
                            "started_at": child.started_at,
                            "ended_at": self.wall_clock(),
                            "outcome": "failed",
                            "error": error,
                            "report_path": str(report),
                        }
                    )
                except ScoutRequestUnavailable:
                    # Cancellation/another child can win even during failure handling.
                    self._clear_error(child.project, "scout")
                    return
            if scout is not None and scout["outcome"] == "running":
                self.ledger.finish_scout(
                    child.scout_id,
                    outcome="failed",
                    cost_usd=float(scout["cost_usd"] or 0.0),
                    tokens_in=int(scout["tokens_in"] or 0),
                    tokens_out=int(scout["tokens_out"] or 0),
                    drafts_written=list(scout["drafts_written"]),
                    error=error,
                )
        self._project_error(child.project, "scout", error)

    def _clear_idle_scout_mark(self, scout_id: str) -> None:
        try:
            self.ledger.clear_idle_scout(scout_id)
        except sqlite3.OperationalError as exc:
            if not is_busy(exc):
                raise
            self._pending_idle_mark_clears.add(scout_id)
            self._ledger_busy("tick", exc)

    # ── output ────────────────────────────────────────────────────────

    def _say(self, payload: dict[str, Any], text: str) -> None:
        typer.echo(json.dumps(payload) if self.as_json else text)

    def _publish(self, *, scouts_only: bool = False) -> None:
        """Scout-only polls refresh status on change and leave the active worker record alone."""
        record = None if scouts_only else read_record(self.data_dir)
        if record is not None and record.get("pid") == os.getpid():
            write_active(
                {
                    "pid": os.getpid(),
                    "max_parallel_runs": self.max_parallel,
                    "children": [child.as_dict() for child in self.children],
                    "errors": list(self.errors.values()),
                    "leeboard_holds": self.leeboard_holds,
                    "skips": [
                        {"task_id": task_id, "reason": reason}
                        for task_id, reason in self.reported_skips.items()
                    ],
                },
                self.data_dir,
            )
        try:
            if not scouts_only or scout_status_changed(self.ledger, self.data_dir):
                write_status(self.ledger, self.data_dir)
        except sqlite3.OperationalError as exc:
            if not is_busy(exc):
                raise
            self._ledger_busy("status", exc)
        else:
            if not scouts_only:
                self._leeboard_holds_pending = False

    def _ledger_busy(self, stage: str, exc: sqlite3.OperationalError) -> None:
        self._say(
            {"ledger_busy": {"stage": stage, "error": str(exc)}},
            f"ledger busy during {stage}: {exc}; trying again next tick",
        )
