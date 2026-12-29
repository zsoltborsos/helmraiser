"""Ledger — the central SQLite database for tasks, runs and the queue.

Lives at ``$HELMRAISER_DATA_DIR/helmraiser.db`` (default ``~/.helmraiser/helmraiser.db``).
Same threading / WAL / busy_timeout pattern as ``storage/state.py``; every write
runs under ``_write_lock`` inside ``BEGIN IMMEDIATE``.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import sqlite3
import threading
import time
import weakref
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from helmraiser.config import load_config
from helmraiser.task.model import PRIORITY_RANK, TaskSpec

# Bump on schema changes: a new ledger is created at this ``user_version``, a ledger at
# one of ``UPGRADABLE_SCHEMA_VERSIONS`` is upgraded on an upgrade-enabled writable open
# if no run is live (``Ledger._open_previous``), and a ledger at any other version is refused.
SCHEMA_VERSION = 14
PREVIOUS_SCHEMA_VERSION = 13
UPGRADABLE_SCHEMA_VERSIONS = (11, 12, 13)

# The tables of version 11.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  task_id TEXT PRIMARY KEY,
  id TEXT NOT NULL, project TEXT NOT NULL, title TEXT NOT NULL,
  priority INTEGER NOT NULL,
  status TEXT NOT NULL,
  policy TEXT, isolation TEXT NOT NULL DEFAULT 'none',
  source_path TEXT NOT NULL, snapshot TEXT NOT NULL,
  created_at REAL NOT NULL, updated_at REAL NOT NULL, queued_at REAL
);
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL REFERENCES tasks(task_id),
  project TEXT NOT NULL, worktree_path TEXT, branch_name TEXT,
  base_branch TEXT, base_commit TEXT, head_commit TEXT,
  status TEXT NOT NULL,
  stage TEXT,
  policy TEXT NOT NULL, isolation TEXT NOT NULL,
  delivery TEXT NOT NULL DEFAULT 'merge', pr_url TEXT,
  model_implement TEXT NOT NULL, model_fallback TEXT, model_review TEXT NOT NULL,
  model_plan TEXT, plan_cost_usd REAL NOT NULL DEFAULT 0,
  escalated INTEGER NOT NULL DEFAULT 0,
  pi_version TEXT NOT NULL,
  cost_usd REAL NOT NULL DEFAULT 0, tokens_in INTEGER NOT NULL DEFAULT 0,
  tokens_out INTEGER NOT NULL DEFAULT 0,
  verdict TEXT,
  failure_reason TEXT,
  started_at REAL NOT NULL, ended_at REAL
);
CREATE TABLE IF NOT EXISTS run_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  ts REAL NOT NULL, source TEXT NOT NULL,
  stage TEXT, session_id TEXT,
  type TEXT NOT NULL,
  payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS run_events_run ON run_events(run_id, id);
CREATE TABLE IF NOT EXISTS iterations (
  run_id TEXT NOT NULL REFERENCES runs(run_id), n INTEGER NOT NULL,
  session_id TEXT NOT NULL, model TEXT NOT NULL,
  started_at REAL NOT NULL, ended_at REAL,
  agent_ok INTEGER, commit_sha TEXT,
  verify_passed INTEGER, verify_results TEXT,
  cost_usd REAL NOT NULL DEFAULT 0,
  PRIMARY KEY (run_id, n)
);
CREATE TABLE IF NOT EXISTS evidence (
  run_id TEXT NOT NULL REFERENCES runs(run_id), name TEXT NOT NULL,
  ok INTEGER NOT NULL, exit_code INTEGER, artifacts TEXT NOT NULL,
  tail TEXT, PRIMARY KEY (run_id, name)
);
CREATE TABLE IF NOT EXISTS approvals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES runs(run_id),
  kind TEXT NOT NULL,
  decision TEXT NOT NULL,
  note TEXT, decided_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS queue_state (
  key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scout_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project TEXT NOT NULL,
  lens TEXT NOT NULL DEFAULT 'state',
  requested_at REAL NOT NULL,
  started_at REAL,
  scout_id TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS scout_requests_pending_project ON scout_requests(project, lens) WHERE started_at IS NULL;
CREATE TABLE IF NOT EXISTS scouts (
  id TEXT PRIMARY KEY,
  project TEXT NOT NULL,
  model TEXT NOT NULL,
  lens TEXT NOT NULL DEFAULT 'state',
  head_commit TEXT,
  request_id INTEGER REFERENCES scout_requests(id),
  started_at REAL NOT NULL,
  ended_at REAL,
  cost_usd REAL NOT NULL DEFAULT 0,
  tokens_in INTEGER NOT NULL DEFAULT 0,
  tokens_out INTEGER NOT NULL DEFAULT 0,
  outcome TEXT NOT NULL,
  drafts_written TEXT NOT NULL DEFAULT '[]',
  report_path TEXT NOT NULL,
  error TEXT
);
CREATE TABLE IF NOT EXISTS scout_drafts (
  task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
  scout_id TEXT NOT NULL REFERENCES scouts(id),
  candidate TEXT NOT NULL,
  intake_status TEXT NOT NULL,
  intake_error TEXT,
  intake_notes TEXT NOT NULL DEFAULT '[]',
  acceptance_scope_sha256 TEXT,
  proposal TEXT,
  preflight TEXT
);
"""
# Added in version 12: live experiments. ``arms`` (the definition, frozen at start) and
# ``exclude_projects`` are JSON. A pair's ``arm_x`` / ``arm_y`` are arm names; its
# ``run_x`` / ``run_y`` are set when each arm's run is recorded.
_EXPERIMENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS experiments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL UNIQUE,
  arms TEXT NOT NULL,
  end_pairs INTEGER, end_at REAL,
  quota_brake REAL NOT NULL,
  exclude_projects TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'active',
  started_at REAL NOT NULL, ended_at REAL, end_reason TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS experiments_one_active ON experiments(status) WHERE status = 'active';
CREATE TABLE IF NOT EXISTS pairs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  experiment_id INTEGER NOT NULL REFERENCES experiments(id),
  task_id TEXT NOT NULL REFERENCES tasks(task_id),
  arm_x TEXT NOT NULL, arm_y TEXT NOT NULL,
  run_x TEXT REFERENCES runs(run_id), run_y TEXT REFERENCES runs(run_id),
  created_at REAL NOT NULL,
  pick TEXT, decided_by TEXT, reason TEXT, judge TEXT, picked_at REAL,
  unblinded INTEGER NOT NULL DEFAULT 0,
  UNIQUE (experiment_id, task_id)
);
"""
# Added in version 13: batch jobs and their finished calls, without result text.
_BATCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS batch_jobs (
  job_id TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  priority INTEGER NOT NULL,
  model TEXT NOT NULL, provider TEXT NOT NULL,
  items_total INTEGER NOT NULL, concurrency INTEGER NOT NULL,
  expect TEXT,
  max_calls INTEGER, max_cost_usd REAL,
  estimate TEXT NOT NULL, options TEXT NOT NULL DEFAULT '{}',
  items_done INTEGER NOT NULL DEFAULT 0, items_failed INTEGER NOT NULL DEFAULT 0,
  pause_reason TEXT, pause_kind TEXT,
  error TEXT, pid INTEGER,
  queued_at REAL NOT NULL, started_at REAL, ended_at REAL
);
CREATE INDEX IF NOT EXISTS batch_jobs_status ON batch_jobs(status);
CREATE TABLE IF NOT EXISTS batch_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL REFERENCES batch_jobs(job_id), item_id TEXT NOT NULL,
  model TEXT NOT NULL, ts REAL NOT NULL, ok INTEGER NOT NULL,
  tokens_in INTEGER NOT NULL DEFAULT 0, tokens_out INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS batch_calls_job ON batch_calls(job_id);
CREATE INDEX IF NOT EXISTS batch_calls_ts ON batch_calls(ts);
"""
# Added in version 14: draft triage sessions and decisions. ``stale_files`` is a JSON
# list or SQL NULL when unknown.
_TRIAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS triage_sessions (
  id TEXT PRIMARY KEY,
  scout_id TEXT NOT NULL REFERENCES scouts(id),
  project TEXT NOT NULL,
  model TEXT NOT NULL,
  started_at REAL NOT NULL,
  ended_at REAL,
  cost_usd REAL NOT NULL DEFAULT 0,
  tokens_in INTEGER NOT NULL DEFAULT 0,
  tokens_out INTEGER NOT NULL DEFAULT 0,
  outcome TEXT NOT NULL,
  error TEXT
);
CREATE TABLE IF NOT EXISTS triage_decisions (
  task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
  session_id TEXT NOT NULL REFERENCES triage_sessions(id),
  decision TEXT NOT NULL,
  reason TEXT NOT NULL,
  stale_files TEXT,
  decided_at REAL NOT NULL
);
"""
BATCH_STATUSES = frozenset({"queued", "running", "paused", "done", "failed", "cancelled"})
BATCH_TERMINAL = frozenset({"done", "failed", "cancelled"})
# Pause kinds: owner (manual pause), quota (provider usage limit or hold), usage
# (stop_at), limit (max_calls or max_cost), system (child crash or worker lost).
# The intended worker policy is to resume quota and usage pauses automatically only.
BATCH_PAUSE_KINDS = frozenset({"owner", "quota", "usage", "limit", "system"})
BATCH_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"running", "paused", "cancelled"}),
    "running": frozenset({"paused", "done", "failed", "cancelled"}),
    "paused": frozenset({"queued", "cancelled"}),  # paused -> queued is resume
    "done": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}
PAIR_PICKS = frozenset({"X", "Y", "tie"})
PAIR_DECISIONS = frozenset({"judged", "failure", "tie"})
TERMINAL_RUN_STATUSES = frozenset({"landed", "failed", "aborted"})
PARKED_RUN_STATUSES = frozenset({"awaiting_approval"})
# A run handed back to the worker (plan approved, retry, or reviewer quota hold).
# It has no process; its ``stage`` is where the worker resumes it.
RESUMING_RUN_STATUS = "resuming"
# The stage of a pair's second run, which the claim of the first records as ``resuming``:
# it has not started, and the worker runs it as a fresh pipeline run, not a resume.
NEW_RUN_STAGE = "new"
# Runs that are not terminal but have no process: parked for the owner, or resuming.
IDLE_RUN_STATUSES = PARKED_RUN_STATUSES | {RESUMING_RUN_STATUS}
RUN_STATUSES = frozenset(
    {
        "starting",
        "running",
        "verifying",
        "reviewing",
        "awaiting_approval",
        RESUMING_RUN_STATUS,
        "landed",
        "failed",
        "aborting",
        "aborted",
    }
)
# Runs that a live ``work --once`` process is driving.
LIVE_RUN_STATUSES = RUN_STATUSES - TERMINAL_RUN_STATUSES - IDLE_RUN_STATUSES
# A task with two nonterminal runs (a pair) shows the first of these that either has.
_TASK_STATUS_PRECEDENCE = ("running", RESUMING_RUN_STATUS, "awaiting_approval")


def review_park(
    run: Mapping[str, Any], holds: Mapping[str, Mapping[str, Any]]
) -> dict[str, Any] | None:
    """The active quota hold that keeps this review from resuming, if any."""
    from helmraiser.loop.spend import provider

    if run["status"] == RESUMING_RUN_STATUS and run["stage"] == "review" and run["model_review"]:
        name = provider(run["model_review"])
        if name in holds:
            return {"provider": name, "until": float(holds[name]["until"])}
    return None


def pair_loser(pair: Mapping[str, Any], runs: Mapping[str, Mapping[str, Any]]) -> str | None:
    """The run of a picked pair that its pick did not choose. For ``X`` or ``Y`` that is
    the other label's run. A tie delivers one arm and the pair row does not say which:
    its loser is the run that ``pick`` rejected, when ``runs`` (run ID → row) shows
    exactly one. None for an unpicked pair, and for a tie that shows no single loser."""
    run_x: str | None = pair["run_x"]
    run_y: str | None = pair["run_y"]
    if pair["pick"] == "X":
        return run_y
    if pair["pick"] == "Y":
        return run_x
    if pair["pick"] != "tie":
        return None
    rejected = [
        run_id
        for run_id in (run_x, run_y)
        if run_id is not None
        and run_id in runs
        and runs[run_id]["status"] == "failed"
        and runs[run_id]["failure_reason"] == "rejected"
    ]
    return rejected[0] if len(rejected) == 1 else None


_SCOUT_COLUMNS = frozenset(
    {
        "lens",
        "id",
        "project",
        "model",
        "head_commit",
        "request_id",
        "started_at",
        "ended_at",
        "cost_usd",
        "tokens_in",
        "tokens_out",
        "outcome",
        "drafts_written",
        "report_path",
        "error",
    }
)
_SCOUT_OUTCOMES = frozenset({"running", "succeeded", "failed"})
_SCOUT_DRAFT_INTAKE_STATUSES = frozenset({"pending", "proposed", "intake_failed"})
_TRIAGE_SESSION_COLUMNS = frozenset(
    {
        "id",
        "scout_id",
        "project",
        "model",
        "started_at",
        "ended_at",
        "cost_usd",
        "tokens_in",
        "tokens_out",
        "outcome",
        "error",
    }
)
_TRIAGE_TERMINAL_OUTCOMES = ("succeeded", "failed")
_RUN_COLUMNS = frozenset(
    {
        "run_id",
        "task_id",
        "project",
        "worktree_path",
        "branch_name",
        "base_branch",
        "base_commit",
        "head_commit",
        "status",
        "stage",
        "policy",
        "isolation",
        "delivery",
        "pr_url",
        "model_implement",
        "model_fallback",
        "model_review",
        "model_plan",
        "plan_cost_usd",
        "escalated",
        "pi_version",
        "cost_usd",
        "tokens_in",
        "tokens_out",
        "verdict",
        "failure_reason",
        "started_at",
        "ended_at",
    }
)


def project_key(project: str | Path) -> str:
    """A project path as the ledger stores it: the task file's ``project`` with ``~``
    expanded (not resolved)."""
    return str(Path(project).expanduser())


@dataclass(frozen=True)
class ProjectScope:
    """The projects a ``work`` loop serves: ``include`` (``None``: every project)
    minus ``exclude``. Paths match as the ledger stores them (``project_key``)."""

    include: frozenset[str] | None = None
    exclude: frozenset[str] = frozenset()

    @classmethod
    def of(
        cls, include: Iterable[str | Path] | None = None, exclude: Iterable[str | Path] = ()
    ) -> ProjectScope:
        return cls(
            None if include is None else frozenset(project_key(p) for p in include),
            frozenset(project_key(p) for p in exclude),
        )

    def matches(self, project: str) -> bool:
        if self.include is not None and project not in self.include:
            return False
        return project not in self.exclude

    def without(self, projects: Iterable[str]) -> ProjectScope:
        return ProjectScope(self.include, self.exclude | frozenset(projects))

    def sql(self, column: str) -> tuple[str, list[Any]]:
        """An ``AND …`` filter on ``column`` and its parameters."""
        if self.include is not None and not self.include:
            return " AND 0", []
        sql = ""
        params: list[Any] = []
        if self.include is not None:
            sql += f" AND {column} IN ({', '.join('?' for _ in self.include)})"
            params.extend(sorted(self.include))
        if self.exclude:
            sql += f" AND {column} NOT IN ({', '.join('?' for _ in self.exclude)})"
            params.extend(sorted(self.exclude))
        return sql, params


def is_busy(exc: sqlite3.Error) -> bool:
    """SQLITE_BUSY or SQLITE_LOCKED: another connection held the lock past the busy
    timeout, so a later attempt can succeed."""
    code = getattr(exc, "sqlite_errorcode", None)
    return code is not None and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def default_data_dir() -> Path:
    """``$HELMRAISER_DATA_DIR`` (default ``~/.helmraiser``)."""
    return Path(os.environ.get("HELMRAISER_DATA_DIR", "~/.helmraiser")).expanduser()


def default_db_path(data_dir: Path | None = None) -> Path:
    return (data_dir or default_data_dir()) / "helmraiser.db"


class TaskActive(ValueError):
    """A nonterminal run owns the task's scheduling declarations."""


class RunUnavailable(ValueError):
    """Admission changed after selection; no run has been claimed."""

    def __init__(self, hold: dict[str, Any]):
        super().__init__(str(hold))
        self.hold = hold


class ScoutRequestUnavailable(ValueError):
    """The request cannot be claimed: it is gone, consumed, or waiting on safety gates."""

    def __init__(self, message: str, *, wait_reason: str | None = None) -> None:
        super().__init__(message)
        self.wait_reason = wait_reason


class Ledger:
    """Thread-safe SQLite ledger."""

    def __init__(
        self, db_path: Path | str | None = None, *, read_only: bool = False, upgrade: bool = True
    ):
        self.db_path = Path(db_path) if db_path is not None else default_db_path()
        self.read_only = read_only
        self._upgrade = upgrade
        if not read_only:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._write_lock = threading.Lock()
        # Why the ledger was left at an older schema version, if so.
        self.upgrade_pending: str | None = None
        try:
            self.schema_version = self._init_db()
        except Exception:
            self.close()
            raise

    def _get_conn(self) -> sqlite3.Connection:
        if not hasattr(self._local, "conn") or self._local.conn is None:
            target = (
                self.db_path.resolve().as_uri() + "?mode=ro"
                if self.read_only
                else str(self.db_path)
            )
            conn = sqlite3.connect(target, uri=self.read_only, timeout=30, check_same_thread=False)
            weakref.finalize(self, conn.close)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=30000")
            if self.read_only:
                conn.execute("PRAGMA query_only=ON")
            else:
                conn.execute("PRAGMA journal_mode=WAL")
                # A commit then writes the WAL without fsync; only checkpoints sync. An
                # fsync stall under heavy disk load no longer holds the write lock.
                conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return cast("sqlite3.Connection", self._local.conn)

    def close(self) -> None:
        """Close this thread's connection; the next call reopens it."""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
        self._local.conn = None

    def __enter__(self) -> Ledger:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _init_db(self) -> int:
        """Create or upgrade the schema if possible, and return the opened version.

        A ledger at ``SCHEMA_VERSION`` is only read, so opening it takes no write lock
        and never queues behind other writers. Creation runs under ``BEGIN IMMEDIATE``
        and checks the file again under that lock: another process may have created
        the schema meanwhile.
        """
        version = self._schema_version(self._get_conn())
        if version is None:
            if self.read_only:
                raise ValueError("ledger has no schema; cannot create it read-only")
            with self._write() as conn:
                version = self._schema_version(conn)
                if version is None:
                    self._execute_schema(
                        conn, _SCHEMA + _EXPERIMENT_SCHEMA + _BATCH_SCHEMA + _TRIAGE_SCHEMA
                    )
                    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                    return SCHEMA_VERSION
        if version in UPGRADABLE_SCHEMA_VERSIONS:
            return self._open_previous()
        return version

    def _open_previous(self) -> int:
        """Upgrade a version 11–13 ledger to 14, or report why it was deferred.

        The background worker restarts onto new code when main moves, but its running
        ``work --once`` children stay on their old code snapshot, which cannot open a
        newer ledger. So upgrade only when no run is in a ``LIVE_RUN_STATUSES`` status;
        otherwise open at the old version and say why in ``upgrade_pending``.
        A later upgrade-enabled writable open can upgrade. The sibling file lock
        serializes upgrades from before the backup through migration. The backup is a
        consistent snapshot taken outside the SQLite write lock, so a multi-gigabyte
        copy does not block other writers.
        """
        conn = self._get_conn()
        with self.read_snapshot():
            version = self._schema_version(conn)
            assert version is not None  # _init_db already found the schema.
            if version == SCHEMA_VERSION:
                return version
            if self.read_only:
                self.upgrade_pending = (
                    f"ledger upgrade to version {SCHEMA_VERSION} pending: opened read-only"
                )
                return version
            if not self._upgrade:
                self.upgrade_pending = (
                    f"ledger upgrade to version {SCHEMA_VERSION} pending: "
                    "not upgraded by this command"
                )
                return version
            if self._defer_upgrade(conn):
                return version

        lock_path = self.db_path.with_name(f"{self.db_path.name}.upgrade.lock")
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            # The ledger may still be usable even if the directory has no free inodes.
            version = self._schema_version(conn)
            assert version is not None
            if version != SCHEMA_VERSION:
                self.upgrade_pending = (
                    f"ledger upgrade to version {SCHEMA_VERSION} pending: "
                    f"cannot open upgrade lock {lock_path}: {exc}"
                )
            return version
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                while True:
                    # Recheck after waiting, and again if a legacy upgrader raced us.
                    with self.read_snapshot():
                        version = self._schema_version(conn)
                        assert version is not None
                        if version == SCHEMA_VERSION or self._defer_upgrade(conn):
                            return version
                    opened_version = self._upgrade_if_unchanged(version)
                    if opened_version is not None:
                        return opened_version
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _upgrade_if_unchanged(self, version: int) -> int | None:
        """Back up under the file lock, then recheck and migrate under BEGIN IMMEDIATE.

        If a legacy upgrader changed the version, discard the unused backup and return
        None so the caller retries from a fresh snapshot.
        """
        now = datetime.now(UTC)
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        backup = self.db_path.with_name(f"{self.db_path.name}.v{version}-{stamp}.bak")
        reserved = False
        upgraded = False
        try:
            try:
                # Never overwrite or clean up another opener's backup, even if it
                # chose the same timestamp.
                while True:
                    try:
                        backup.touch(mode=0o600, exist_ok=False)
                    except FileExistsError:
                        if backup.is_dir():
                            raise
                        now += timedelta(microseconds=1)
                        stamp = now.strftime("%Y%m%dT%H%M%S.%fZ")
                        backup = self.db_path.with_name(
                            f"{self.db_path.name}.v{version}-{stamp}.bak"
                        )
                    else:
                        reserved = True
                        break
                with closing(sqlite3.connect(self.db_path, timeout=30)) as source:
                    with closing(sqlite3.connect(backup)) as target:
                        source.backup(target)
            except (OSError, sqlite3.Error) as exc:
                if self._schema_version(self._get_conn()) != version:
                    return None
                self.upgrade_pending = (
                    f"ledger upgrade to version {SCHEMA_VERSION} pending: "
                    f"backup to {backup} failed: {exc}"
                )
                return version

            with self._write() as conn:
                if self._schema_version(conn) != version:
                    # A legacy upgrader changed the version. Back up that version
                    # before migrating it, not our earlier snapshot.
                    return None
                if self._defer_upgrade(conn):
                    return version
                if version == 11:
                    self._execute_schema(conn, _EXPERIMENT_SCHEMA)
                if version in (11, 12):
                    self._execute_schema(conn, _BATCH_SCHEMA)
                self._execute_schema(conn, _TRIAGE_SCHEMA)
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            upgraded = True
            return SCHEMA_VERSION
        finally:
            if reserved and not upgraded:
                backup.unlink(missing_ok=True)

    def _defer_upgrade(self, conn: sqlite3.Connection) -> bool:
        """Set ``upgrade_pending`` and return True while runs are live."""
        statuses = sorted(LIVE_RUN_STATUSES)
        (live,) = conn.execute(
            f"SELECT COUNT(*) FROM runs WHERE status IN ({', '.join('?' for _ in statuses)})",
            statuses,
        ).fetchone()
        if not live:
            self.upgrade_pending = None
            return False
        self.upgrade_pending = (
            f"ledger upgrade to version {SCHEMA_VERSION} pending: "
            f"{live} run{'' if live == 1 else 's'} still running"
        )
        return True

    @staticmethod
    def _execute_schema(conn: sqlite3.Connection, schema: str) -> None:
        # Not ``executescript``: it would commit the open transaction first.
        for statement in schema.split(";"):
            if statement.strip():
                conn.execute(statement)

    def _schema_version(self, conn: sqlite3.Connection) -> int | None:
        """The current or an upgradable version, None for an empty file; otherwise raise.

        One statement reads both, so another process creating the schema in between
        cannot make a new file look like a ledger at version 0."""
        version, has_schema = conn.execute(
            "SELECT user_version, EXISTS (SELECT 1 FROM sqlite_master) FROM pragma_user_version"
        ).fetchone()
        if version == SCHEMA_VERSION or version in UPGRADABLE_SCHEMA_VERSIONS:
            return int(version)
        if version == 0 and not has_schema:
            return None
        raise ValueError(
            f"ledger {self.db_path} has schema version {version}; "
            f"this Helmraiser expects version {SCHEMA_VERSION}"
        )

    @property
    def experiments_available(self) -> bool:
        """Whether the opened schema includes the experiment tables."""
        return self.schema_version >= 12

    def _require_experiments(self) -> None:
        if not self.experiments_available:
            raise ValueError(self.upgrade_pending)

    @property
    def batches_available(self) -> bool:
        """Whether the opened schema includes the batch tables."""
        return self.schema_version >= 13

    def _require_batches(self) -> None:
        if not self.batches_available:
            raise ValueError(self.upgrade_pending)

    @property
    def triage_available(self) -> bool:
        """Whether the opened schema includes the triage tables."""
        return self.schema_version >= 14

    def _require_triage(self) -> None:
        if not self.triage_available:
            raise ValueError(self.upgrade_pending)

    @contextmanager
    def read_snapshot(self) -> Iterator[None]:
        """Read related rows consistently, releasing the snapshot before the next poll."""
        conn = self._get_conn()
        conn.execute("BEGIN")
        try:
            yield
        finally:
            conn.rollback()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        if self.read_only:
            raise ValueError("ledger is read-only")
        with self._write_lock:
            conn = self._get_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except Exception:
                conn.rollback()
                raise
            conn.commit()

    # ── Tasks ─────────────────────────────────────────────────────────

    def _snapshot_is_active(self, conn: sqlite3.Connection, task_id: str, snapshot: str) -> bool:
        """Freeze declarations inside the same transaction used to change them."""
        terminal = sorted(TERMINAL_RUN_STATUSES)
        row = conn.execute(
            "SELECT t.snapshot, r.run_id, r.status FROM tasks t "
            "JOIN runs r ON r.task_id = t.task_id WHERE t.task_id = ? "
            f"AND r.status NOT IN ({', '.join('?' for _ in terminal)}) "
            "ORDER BY r.started_at LIMIT 1",
            [task_id, *terminal],
        ).fetchone()
        if row is None:
            return False
        if row["snapshot"] != snapshot:
            raise TaskActive(
                f"task {task_id} has nonterminal run {row['run_id']} ({row['status']}); "
                "its snapshot cannot change until the run settles"
            )
        return True

    def upsert_task(self, spec: TaskSpec, snapshot: str) -> str:
        """Insert or refresh a task; active runs freeze its snapshot and task state."""
        now = time.time()
        task_id = spec.task_id
        with self._write() as conn:
            if self._snapshot_is_active(conn, task_id, snapshot):
                return task_id  # An identical re-intake must not requeue an active task.
            row = conn.execute(
                "SELECT queued_at FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            queued_at = row["queued_at"] if row else None
            if spec.status == "queued" and queued_at is None:
                queued_at = now
            elif spec.status != "queued":
                queued_at = None
            conn.execute(
                "INSERT INTO tasks (task_id, id, project, title, priority, status, policy, "
                "isolation, source_path, snapshot, created_at, updated_at, queued_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(task_id) DO UPDATE SET "
                "title = excluded.title, priority = excluded.priority, "
                "status = excluded.status, policy = excluded.policy, "
                "isolation = excluded.isolation, source_path = excluded.source_path, "
                "snapshot = excluded.snapshot, updated_at = excluded.updated_at, "
                "queued_at = excluded.queued_at",
                (
                    task_id,
                    spec.id,
                    str(spec.project),
                    spec.title,
                    PRIORITY_RANK.get(spec.priority, PRIORITY_RANK["normal"]),
                    spec.status,
                    spec.policy,
                    spec.isolation,
                    str(spec.source_path),
                    snapshot,
                    now,
                    now,
                    queued_at,
                ),
            )
        return task_id

    def _task_status(self, conn: sqlite3.Connection, task_id: str, status: str, run_id: str) -> str:
        """The status to write on a task when its run ``run_id`` moves to ``status``.

        A pair's task has two runs. While the task's other run is not terminal, the
        task shows the strongest of running, resuming and awaiting_approval among that
        run and ``status``. Without such a run it shows ``status``: an unpaired task
        never has two nonterminal runs.
        """
        terminal = sorted(TERMINAL_RUN_STATUSES)
        others = conn.execute(
            "SELECT DISTINCT status FROM runs WHERE task_id = ? AND run_id != ? "
            f"AND status NOT IN ({', '.join('?' for _ in terminal)})",
            [task_id, run_id, *terminal],
        ).fetchall()
        if not others:
            return status
        present = {status} | {
            row["status"] if row["status"] in IDLE_RUN_STATUSES else "running" for row in others
        }
        return next(s for s in _TASK_STATUS_PRECEDENCE if s in present)

    def set_task_status(self, task_id: str, status: str, *, run_id: str | None = None) -> bool:
        """Write a task's status. ``run_id``: the run whose change this reports; the
        task's other nonterminal run, if any, then takes part (see ``_task_status``)."""
        now = time.time()
        with self._write() as conn:
            return self._set_task_status(conn, task_id, status, now, run_id=run_id)

    def _set_task_status(
        self,
        conn: sqlite3.Connection,
        task_id: str,
        status: str,
        now: float,
        *,
        run_id: str | None = None,
    ) -> bool:
        if run_id is not None:
            status = self._task_status(conn, task_id, status, run_id)
        cursor = conn.execute(
            "UPDATE tasks SET status = ?, updated_at = ?, "
            "queued_at = CASE WHEN ? = 'queued' THEN COALESCE(queued_at, ?) ELSE queued_at END "
            "WHERE task_id = ?",
            (status, now, status, now, task_id),
        )
        return cursor.rowcount == 1

    def dequeue_task(self, task_id: str) -> bool:
        """``queued`` → ``draft`` in one statement; False if the task was not queued."""
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE tasks SET status = 'draft', updated_at = ?, queued_at = NULL "
                "WHERE task_id = ? AND status = 'queued'",
                (time.time(), task_id),
            )
            return cursor.rowcount == 1

    def set_task_snapshot(
        self, task_id: str, snapshot: str, *, parked_run: str | None = None
    ) -> bool:
        """Replace retry text only while no nonterminal run owns its declarations.

        ``parked_run``: rework's run, which may own them while it awaits approval. The
        other run of its pair may own them beside it: the two share the task, and a
        scope approval of one changes the snapshot for both.
        """
        with self._write() as conn:
            terminal = sorted(TERMINAL_RUN_STATUSES)
            owners = conn.execute(
                "SELECT run_id, status FROM runs WHERE task_id = ? "
                f"AND status NOT IN ({', '.join('?' for _ in terminal)})",
                [task_id, *terminal],
            ).fetchall()
            states = {r["run_id"]: r["status"] for r in owners}
            parked = states.get(parked_run) == "awaiting_approval" and all(
                self._paired(conn, str(parked_run), run_id)
                for run_id in states
                if run_id != parked_run
            )
            if not parked and self._snapshot_is_active(conn, task_id, snapshot):
                return True
            cursor = conn.execute(
                "UPDATE tasks SET snapshot = ?, updated_at = ? WHERE task_id = ?",
                (snapshot, time.time(), task_id),
            )
            return cursor.rowcount == 1

    def _paired(self, conn: sqlite3.Connection, run_a: str, run_b: str) -> bool:
        """``run_a`` and ``run_b`` are the two runs of one pair."""
        return (
            self.experiments_available
            and conn.execute(
                "SELECT 1 FROM pairs WHERE (run_x = ? AND run_y = ?) OR (run_x = ? AND run_y = ?)",
                (run_a, run_b, run_b, run_a),
            ).fetchone()
            is not None
        )

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        row = (
            self._get_conn().execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        )
        return dict(row) if row else None

    def list_tasks(
        self, status: str | None = None, *, project: str | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if project is not None:
            clauses.append("project = ?")
            params.append(project)
        sql = "SELECT * FROM tasks"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        if status is None:
            sql += " ORDER BY status, priority, queued_at, created_at"
        else:
            sql += " ORDER BY priority, queued_at, created_at"
        rows = self._get_conn().execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def next_queued(
        self,
        project: str | None = None,
        exclude: Collection[str] = (),
        *,
        scope: ProjectScope | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """The queued task ``work`` would pick next.

        Priority asc, then queued_at asc; explicitly excluded task IDs, tasks outside
        ``scope`` and held tasks are skipped. Default-limit projects are exclusive;
        higher limits admit only safe disjoint siblings (see ``held_tasks``).
        """
        conn = self._get_conn()
        params: list[Any] = []
        sql = "SELECT t.* FROM tasks t WHERE t.status = 'queued'"
        if project is not None:
            sql += " AND t.project = ?"
            params.append(project)
        if scope is not None:
            scope_sql, scope_params = scope.sql("t.project")
            sql += scope_sql
            params.extend(scope_params)
        excluded = tuple(exclude)
        if excluded:
            sql += f" AND t.task_id NOT IN ({', '.join('?' for _ in excluded)})"
            params.extend(excluded)
        sql += " ORDER BY t.priority ASC, t.queued_at ASC, t.created_at ASC"
        held = self.held_tasks(project=project, scope=scope, config=config)
        return next(
            (
                dict(row)
                for row in conn.execute(sql, params).fetchall()
                if row["task_id"] not in held
            ),
            None,
        )

    def held_tasks(
        self,
        project: str | None = None,
        *,
        scope: ProjectScope | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Queued tasks held by a nonterminal project run or unmet dependencies.

        Run holds retain ``{run_id, status, pending}`` of the oldest holder;
        dependency holds add ``{reason: depends_on, unmet}``. Holds are dynamic,
        never a stored task status.
        """
        from helmraiser.ledger.dependencies import dependency_holds
        from helmraiser.ledger.scheduling import project_hold

        config = load_config() if config is None else config
        held: dict[str, dict[str, Any]] = {}

        candidates: dict[str, list[dict[str, Any]]] = {}
        for task in self.list_tasks(status="queued", project=project):
            if scope is None or scope.matches(str(task["project"])):
                candidates.setdefault(str(task["project"]), []).append(task)
        for candidate_project, rows in candidates.items():
            tasks = self.list_tasks(project=candidate_project)
            runs = self._with_pairs(self.list_runs(project=candidate_project))
            for run in runs:
                approval = self.pending_approval(run["run_id"])
                run["pending"] = approval["kind"] if approval else None
            for row in rows:
                hold = project_hold(row, tasks, runs, config)
                if hold:
                    held[row["task_id"]] = hold
            dependencies = dependency_holds(tasks, runs, candidates=rows)
            for task_id, hold in dependencies.items():
                held.setdefault(task_id, {}).update(hold)
        return held

    def resume_holds(self, *, config: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
        """Project-admission holds on resuming runs, keyed by run ID."""
        from helmraiser.ledger.scheduling import project_hold

        config = load_config() if config is None else config
        held: dict[str, dict[str, Any]] = {}
        candidates: dict[str, list[dict[str, Any]]] = {}
        for run in self.list_runs(status=RESUMING_RUN_STATUS):
            candidates.setdefault(str(run["project"]), []).append(run)
        for candidate_project, rows in candidates.items():
            tasks = self.list_tasks(project=candidate_project)
            runs = self._with_pairs(self.list_runs(project=candidate_project))
            for run in runs:
                approval = self.pending_approval(run["run_id"])
                run["pending"] = approval["kind"] if approval else None
            for row in rows:
                task = self.get_task(row["task_id"])
                if task is None:
                    continue
                hold = project_hold(task, tasks, runs, config, resume_id=row["run_id"])
                if hold is not None:
                    held[row["run_id"]] = hold
        return held

    # ── Scouts ────────────────────────────────────────────────────────

    @staticmethod
    def _unique_projects(projects: Iterable[str | Path]) -> list[str]:
        return list(dict.fromkeys(project_key(project) for project in projects))

    def request_scouts(
        self,
        projects: Iterable[str | Path],
        requested_at: float | None = None,
        *,
        lens: str = "state",
    ) -> tuple[list[str], list[str]]:
        """Create at most one pending request per project, preserving input order."""
        requested: list[str] = []
        already_pending: list[str] = []
        timestamp = time.time() if requested_at is None else requested_at
        with self._write() as conn:
            for project in self._unique_projects(projects):
                pending = conn.execute(
                    "SELECT 1 FROM scout_requests "
                    "WHERE project = ? AND lens = ? AND started_at IS NULL",
                    (project, lens),
                ).fetchone()
                if pending is not None:
                    already_pending.append(project)
                    continue
                conn.execute(
                    "INSERT INTO scout_requests (project, requested_at, lens) VALUES (?, ?, ?)",
                    (project, timestamp, lens),
                )
                requested.append(project)
        return requested, already_pending

    def cancel_scout_requests(
        self, projects: Iterable[str | Path], *, lens: str | None = None
    ) -> tuple[list[str], list[str]]:
        """Delete pending requests, preserving input order in both result lists."""
        cancelled: list[str] = []
        not_pending: list[str] = []
        with self._write() as conn:
            for project in self._unique_projects(projects):
                cursor = conn.execute(
                    "DELETE FROM scout_requests WHERE project = ? AND started_at IS NULL"
                    + (" AND lens = ?" if lens is not None else ""),
                    (project, lens) if lens is not None else (project,),
                )
                (cancelled if cursor.rowcount else not_pending).append(project)
        return cancelled, not_pending

    def list_scout_requests(self, *, pending_only: bool = True) -> list[dict[str, Any]]:
        sql = "SELECT * FROM scout_requests"
        if pending_only:
            sql += " WHERE started_at IS NULL"
        sql += " ORDER BY requested_at ASC, id ASC"
        return [dict(row) for row in self._get_conn().execute(sql).fetchall()]

    def get_scout_request(self, request_id: int) -> dict[str, Any] | None:
        row = (
            self._get_conn()
            .execute("SELECT * FROM scout_requests WHERE id = ?", (request_id,))
            .fetchone()
        )
        return dict(row) if row else None

    def create_scout(self, scout: dict[str, Any], *, force: bool = False) -> str:
        """Persist a scout and consume its request atomically, if it has one.

        Do this in the child, not before spawning: worker death must never leave
        a consumed request without a scout. Competing children cannot both start.
        Recheck pause and project work under the write lock before claiming, unless
        explicitly forced. Unrequested scouts retain their caller's gate policy.
        """
        record = {"lens": "state", "outcome": "running", "started_at": time.time(), **scout}
        unknown = set(record) - _SCOUT_COLUMNS
        if unknown:
            raise ValueError(f"unknown scout columns: {', '.join(sorted(unknown))}")
        if record["outcome"] not in _SCOUT_OUTCOMES:
            raise ValueError(f"invalid scout outcome: {record['outcome']}")
        if isinstance(record.get("drafts_written"), list):
            record["drafts_written"] = json.dumps(record["drafts_written"])
        columns = list(record)
        with self._write() as conn:
            if record.get("request_id") is not None:
                project = project_key(record["project"])
                if not force:
                    # is_paused reads this connection, inside BEGIN IMMEDIATE.
                    if self.is_paused() is not None:
                        raise ScoutRequestUnavailable("queue is paused", wait_reason="queue paused")
                    queued = conn.execute(
                        "SELECT 1 FROM tasks WHERE project = ? AND status = 'queued' LIMIT 1",
                        (project,),
                    ).fetchone()
                    if queued is not None:
                        raise ScoutRequestUnavailable(
                            "project has queued work", wait_reason="project busy"
                        )
                    terminal = sorted(TERMINAL_RUN_STATUSES)
                    active = conn.execute(
                        "SELECT status FROM runs WHERE project = ? "
                        f"AND status NOT IN ({', '.join('?' for _ in terminal)}) LIMIT 1",
                        (project, *terminal),
                    ).fetchone()
                    if active is not None:
                        raise ScoutRequestUnavailable(
                            f"project has a non-terminal run: {active['status']}",
                            wait_reason="project busy",
                        )
                cursor = conn.execute(
                    "UPDATE scout_requests SET started_at = ?, scout_id = ? "
                    "WHERE id = ? AND project = ? AND lens = ? AND started_at IS NULL",
                    (
                        record["started_at"],
                        record["id"],
                        record["request_id"],
                        project,
                        record["lens"],
                    ),
                )
                if cursor.rowcount != 1:
                    raise ScoutRequestUnavailable("scout request is no longer pending")
            conn.execute(
                f"INSERT INTO scouts ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                [record[column] for column in columns],
            )
        return str(record["id"])

    def finish_scout(
        self,
        scout_id: str,
        *,
        outcome: str,
        cost_usd: float,
        tokens_in: int,
        tokens_out: int,
        drafts_written: list[str],
        ended_at: float | None = None,
        error: str | None = None,
    ) -> bool:
        if outcome not in _SCOUT_OUTCOMES - {"running"}:
            raise ValueError(f"invalid scout outcome: {outcome}")
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE scouts SET outcome = ?, cost_usd = ?, tokens_in = ?, tokens_out = ?, "
                "drafts_written = ?, ended_at = ?, error = ? WHERE id = ?",
                (
                    outcome,
                    cost_usd,
                    tokens_in,
                    tokens_out,
                    json.dumps(drafts_written),
                    time.time() if ended_at is None else ended_at,
                    error,
                    scout_id,
                ),
            )
            return cursor.rowcount == 1

    def fail_running_scout(self, scout_id: str, *, ended_at: float, error: str) -> bool:
        """Settle a dead scout without replacing recorded usage or a terminal result."""
        with self._write() as conn:
            drafts = conn.execute(
                "SELECT task_id FROM scout_drafts WHERE scout_id = ? ORDER BY task_id", (scout_id,)
            ).fetchall()
            cursor = conn.execute(
                "UPDATE scouts SET outcome = 'failed', ended_at = ?, error = ?, drafts_written = ? "
                "WHERE id = ? AND outcome = 'running'",
                (ended_at, error, json.dumps([row["task_id"] for row in drafts]), scout_id),
            )
            return cursor.rowcount == 1

    @staticmethod
    def _decode_scout(row: sqlite3.Row) -> dict[str, Any]:
        decoded = dict(row)
        decoded["drafts_written"] = json.loads(decoded["drafts_written"])
        return decoded

    def get_scout(self, scout_id: str) -> dict[str, Any] | None:
        row = self._get_conn().execute("SELECT * FROM scouts WHERE id = ?", (scout_id,)).fetchone()
        return self._decode_scout(row) if row else None

    def list_scouts(self, project: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM scouts"
        params: list[Any] = []
        if project is not None:
            sql += " WHERE project = ?"
            params.append(project)
        sql += " ORDER BY started_at DESC"
        return [self._decode_scout(row) for row in self._get_conn().execute(sql, params).fetchall()]

    def list_running_scouts(self) -> list[dict[str, Any]]:
        rows = (
            self._get_conn()
            .execute(
                "SELECT id, project FROM scouts WHERE outcome = 'running' ORDER BY started_at DESC, id"
            )
            .fetchall()
        )
        return [dict(row) for row in rows]

    def stats_iterations(self, project: str | None = None) -> list[dict[str, Any]]:
        return self._stats_rows(
            "SELECT i.run_id, COUNT(*) AS count, SUM(i.cost_usd) AS cost "
            "FROM iterations i JOIN runs r ON r.run_id = i.run_id WHERE 1=1",
            project,
            " GROUP BY i.run_id",
        )

    def _stats_rows(self, sql: str, project: str | None, suffix: str = "") -> list[dict[str, Any]]:
        params = () if project is None else (project,)
        if project is not None:
            sql += " AND r.project = ?"
        return [dict(row) for row in self._get_conn().execute(sql + suffix, params)]

    def stats_session_costs(self, project: str | None, since: float | None) -> list[dict[str, Any]]:
        sql = (
            "SELECT e.run_id, e.session_id, "
            "COALESCE(SUM(json_extract(e.payload, '$.message.usage.cost.total')), 0.0) AS cost_usd "
            "FROM run_events e JOIN runs r ON r.run_id = e.run_id "
            "WHERE e.type IN ('message_end') AND e.stage = 'review'"
        )
        params: list[Any] = []
        if project is not None:
            sql += " AND r.project = ?"
            params.append(project)
        if since is not None:
            sql += " AND r.started_at >= ?"
            params.append(since)
        sql += " GROUP BY e.run_id, e.session_id"
        return [dict(row) for row in self._get_conn().execute(sql, params)]

    def stats_first_reviews(self, project: str | None = None) -> list[dict[str, Any]]:
        """Read each run's first review verdict in event order, regardless of date."""
        return self._stats_rows(
            "WITH first_reviews AS ("
            "SELECT MIN(e.id) AS id FROM run_events e JOIN runs r ON r.run_id = e.run_id "
            "WHERE e.type IN ('review_verdict')",
            project,
            " GROUP BY e.run_id) "
            "SELECT e.run_id, json_extract(e.payload, '$.verdict') AS verdict "
            "FROM first_reviews f JOIN run_events e ON e.id = f.id",
        )

    def stats_history(self, project: str | None = None) -> dict[str, list[dict[str, Any]]]:
        approvals = self._stats_rows(
            "SELECT a.* FROM approvals a JOIN runs r ON r.run_id=a.run_id WHERE 1=1", project
        )
        events = self._stats_rows(
            "SELECT e.* FROM run_events e JOIN runs r ON r.run_id=e.run_id "
            "WHERE e.type IN ('run_end', 'scope_requested', 'review_verdict', 'review_feedback', "
            "'escalated', 'rework_requested', 'review_round_abandoned', "
            "'host_batch', 'host_fallback', 'host_drop_failed')",
            project,
        )
        for event in events:
            event["payload"] = json.loads(event["payload"])
        pairs = (
            self._stats_rows(
                "SELECT p.run_x, p.run_y, p.pick FROM pairs p "
                "JOIN runs r ON r.run_id = p.run_x WHERE 1=1",
                project,
            )
            if self.experiments_available
            else []
        )
        return {"approvals": approvals, "events": events, "pairs": pairs}

    def stats_drafts(self, project: str | None = None) -> list[dict[str, Any]]:
        return self._stats_rows(
            "SELECT d.*, r.snapshot, r.status, r.queued_at FROM scout_drafts d "
            "JOIN tasks r ON r.task_id=d.task_id WHERE 1=1",
            project,
        )

    def set_scout_draft_hash(self, task_id: str, value: str) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE scout_drafts SET acceptance_scope_sha256=? WHERE task_id=?",
                (value, task_id),
            )

    def create_scout_draft(
        self,
        task_id: str,
        scout_id: str,
        candidate: dict[str, Any],
        *,
        acceptance_scope_sha256: str | None = None,
    ) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO scout_drafts "
                "(task_id, scout_id, candidate, intake_status, acceptance_scope_sha256) VALUES (?, ?, ?, 'pending', ?)",
                (task_id, scout_id, json.dumps(candidate), acceptance_scope_sha256),
            )

    def set_scout_draft_intake(
        self,
        task_id: str,
        *,
        status: str,
        proposal: dict[str, Any] | None,
        error: str | None,
        notes: list[str] | None = None,
    ) -> bool:
        if status not in _SCOUT_DRAFT_INTAKE_STATUSES:
            raise ValueError(f"invalid scout draft intake status: {status}")
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE scout_drafts SET intake_status = ?, proposal = ?, intake_error = ?, "
                "intake_notes = ? WHERE task_id = ?",
                (
                    status,
                    json.dumps(proposal) if proposal is not None else None,
                    error,
                    json.dumps(notes or []),
                    task_id,
                ),
            )
            return cursor.rowcount == 1

    def set_scout_draft_preflight(self, task_id: str, preflight: dict[str, Any]) -> bool:
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE scout_drafts SET preflight = ? WHERE task_id = ?",
                (json.dumps(preflight), task_id),
            )
            return cursor.rowcount == 1

    def get_scout_draft(self, task_id: str) -> dict[str, Any] | None:
        row = (
            self._get_conn()
            .execute("SELECT * FROM scout_drafts WHERE task_id = ?", (task_id,))
            .fetchone()
        )
        if row is None:
            return None
        decoded = dict(row)
        for field in ("candidate", "proposal", "preflight", "intake_notes"):
            if decoded[field] is not None:
                decoded[field] = json.loads(decoded[field])
        return decoded

    # ── Triage ────────────────────────────────────────────────────────

    def create_triage_session(self, row: dict[str, Any]) -> None:
        """Insert a triage session, running unless an outcome is supplied."""
        self._require_triage()
        record = {"started_at": time.time(), "outcome": "running", **row}
        unknown = set(record) - _TRIAGE_SESSION_COLUMNS
        if unknown:
            raise ValueError(f"unknown triage session columns: {', '.join(sorted(unknown))}")
        if record["outcome"] not in ("running", *_TRIAGE_TERMINAL_OUTCOMES):
            raise ValueError(f"invalid triage outcome: {record['outcome']}")
        columns = list(record)
        with self._write() as conn:
            conn.execute(
                f"INSERT INTO triage_sessions ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                [record[column] for column in columns],
            )

    def finish_triage_session(
        self,
        session_id: str,
        *,
        outcome: str,
        cost_usd: float,
        tokens_in: int,
        tokens_out: int,
        error: str | None,
        decisions: list[dict[str, Any]] | None = None,
    ) -> None:
        """Finish the session, optionally committing its successful verdict in the same write."""
        self._require_triage()
        if outcome not in _TRIAGE_TERMINAL_OUTCOMES:
            raise ValueError(f"invalid triage outcome: {outcome}")
        if decisions is not None and outcome != "succeeded":
            raise ValueError("triage decisions require a succeeded session")
        rows = self._triage_decision_rows(session_id, decisions or [])
        with self._write() as conn:
            conn.execute(
                "UPDATE triage_sessions SET outcome = ?, cost_usd = ?, tokens_in = ?, "
                "tokens_out = ?, error = ?, ended_at = ? WHERE id = ?",
                (outcome, cost_usd, tokens_in, tokens_out, error, time.time(), session_id),
            )
            if rows:
                self._upsert_triage_decisions(conn, rows)

    def get_triage_session(self, session_id: str) -> dict[str, Any] | None:
        if not self.triage_available:
            return None
        row = (
            self._get_conn()
            .execute("SELECT * FROM triage_sessions WHERE id = ?", (session_id,))
            .fetchone()
        )
        return dict(row) if row is not None else None

    def record_triage_decisions(self, session_id: str, decisions: list[dict[str, Any]]) -> None:
        """Atomically record the latest decision for each draft without changing the draft."""
        self._require_triage()
        rows = self._triage_decision_rows(session_id, decisions)
        if rows:
            with self._write() as conn:
                self._upsert_triage_decisions(conn, rows)

    @staticmethod
    def _triage_decision_rows(
        session_id: str, decisions: list[dict[str, Any]]
    ) -> list[tuple[Any, ...]]:
        rows = []
        for row in decisions:
            decision = row["decision"]
            if decision not in ("queue", "report", "drop"):
                raise ValueError(f"invalid triage decision: {decision}")
            stale_files = row["stale_files"]
            if stale_files is not None and not isinstance(stale_files, list):
                raise ValueError("stale_files must be a list or None")
            rows.append(
                (
                    row["task_id"],
                    session_id,
                    decision,
                    row["reason"],
                    json.dumps(stale_files) if stale_files is not None else None,
                    row["decided_at"],
                )
            )
        return rows

    @staticmethod
    def _upsert_triage_decisions(conn: sqlite3.Connection, rows: list[tuple[Any, ...]]) -> None:
        conn.executemany(
            "INSERT INTO triage_decisions "
            "(task_id, session_id, decision, reason, stale_files, decided_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(task_id) DO UPDATE SET "
            "session_id = excluded.session_id, decision = excluded.decision, "
            "reason = excluded.reason, stale_files = excluded.stale_files, "
            "decided_at = excluded.decided_at",
            rows,
        )

    def triage_decisions(self, *, project: str | None = None) -> list[dict[str, Any]]:
        """Read decisions and their session metadata, newest first."""
        if not self.triage_available:
            return []
        sql = (
            "SELECT d.*, s.scout_id, s.project, s.model FROM triage_decisions d "
            "JOIN triage_sessions s ON d.session_id = s.id"
        )
        params = () if project is None else (project,)
        if project is not None:
            sql += " WHERE s.project = ?"
        sql += " ORDER BY d.decided_at DESC, d.task_id"
        rows = [dict(row) for row in self._get_conn().execute(sql, params)]
        for row in rows:
            if row["stale_files"] is not None:
                row["stale_files"] = json.loads(row["stale_files"])
        return rows

    # ── Runs ──────────────────────────────────────────────────────────

    def create_run(self, run: dict[str, Any]) -> str:
        """Insert a run row from a dict of column values (see ``runs`` DDL)."""
        record = {"status": "starting", "started_at": time.time(), **run}
        unknown = set(record) - _RUN_COLUMNS
        if unknown:
            raise ValueError(f"unknown run columns: {', '.join(sorted(unknown))}")
        columns = list(record)
        with self._write() as conn:
            conn.execute(
                f"INSERT INTO runs ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                [record[c] for c in columns],
            )
        return str(record["run_id"])

    def claim_queued_run(
        self,
        run: dict[str, Any],
        *,
        snapshot: str,
        config: dict[str, Any],
        pair: dict[str, Any] | None = None,
    ) -> str:
        """Recheck admission and publish ownership in one serialized transaction.

        ``pair`` (``{experiment_id, arm_x, arm_y, run, events}``) claims the task as a
        pair of the active experiment: ``run`` is run X, and the same transaction
        records run Y (``pair["run"]``, as ``resuming`` at stage ``new``), the pair row
        and Y's first events (``pair["events"]``, a list of ``(type, payload)``).
        Refused with ``experiment_changed`` when that experiment is no longer active.
        A pair the experiment already has for the task is claimed again (a retried
        pair): its row keeps its arms and gets the two new runs. That is refused with
        ``experiment_changed`` when the pair is picked, has other arms behind X and Y,
        or has a run that is not over.
        """
        now = time.time()
        record = {"status": "starting", "started_at": now, **run}
        records = [record]
        if pair is not None:
            self._require_experiments()
            records.append(
                {
                    "started_at": record["started_at"],
                    **pair["run"],
                    "status": RESUMING_RUN_STATUS,
                    "stage": NEW_RUN_STAGE,
                }
            )
        for row in records:
            unknown = set(row) - _RUN_COLUMNS
            if unknown:
                raise ValueError(f"unknown run columns: {', '.join(sorted(unknown))}")
        with self._write() as conn:
            task = self.get_task(record["task_id"])
            if not task or task["status"] != "queued" or task["snapshot"] != snapshot:
                raise RunUnavailable({"reason": "task_changed"})
            if task["project"] != record["project"]:
                raise RunUnavailable({"reason": "project_changed"})
            if self.is_paused():
                raise RunUnavailable({"reason": "queue_paused"})
            hold = self.held_tasks(project=task["project"], config=config).get(task["task_id"])
            if hold:
                raise RunUnavailable(hold)
            existing = None
            if pair is not None:
                existing = conn.execute(
                    "SELECT * FROM pairs WHERE experiment_id = ? AND task_id = ?",
                    (pair["experiment_id"], task["task_id"]),
                ).fetchone()
                active = conn.execute(
                    "SELECT 1 FROM experiments WHERE id = ? AND status = 'active'",
                    (pair["experiment_id"],),
                ).fetchone()
                if active is None or (
                    existing is not None
                    and not (
                        existing["pick"] is None
                        and (existing["arm_x"], existing["arm_y"]) == (pair["arm_x"], pair["arm_y"])
                        and self._runs_over(conn, existing["run_x"], existing["run_y"])
                    )
                ):
                    raise RunUnavailable({"reason": "experiment_changed"})
            for row in records:
                columns = list(row)
                conn.execute(
                    f"INSERT INTO runs ({', '.join(columns)}) "
                    f"VALUES ({', '.join('?' for _ in columns)})",
                    [row[c] for c in columns],
                )
            if pair is not None:
                # Raw SQL: ``create_pair`` and ``append_event`` take the write lock,
                # which this transaction holds and which is not reentrant.
                run_y = records[1]["run_id"]
                if existing is not None:
                    conn.execute(
                        "UPDATE pairs SET run_x = ?, run_y = ? WHERE id = ?",
                        (record["run_id"], run_y, existing["id"]),
                    )
                else:
                    conn.execute(
                        "INSERT INTO pairs (experiment_id, task_id, arm_x, arm_y, run_x, "
                        "run_y, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            pair["experiment_id"],
                            task["task_id"],
                            pair["arm_x"],
                            pair["arm_y"],
                            record["run_id"],
                            run_y,
                            now,
                        ),
                    )
                for event_type, payload in pair["events"]:
                    conn.execute(
                        "INSERT INTO run_events (run_id, ts, source, type, payload) "
                        "VALUES (?, ?, 'helmraiser', ?, ?)",
                        (run_y, now, event_type, json.dumps(payload, default=str)),
                    )
            conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE task_id = ?",
                (
                    self._task_status(conn, task["task_id"], "running", str(record["run_id"])),
                    now,
                    task["task_id"],
                ),
            )
        return str(record["run_id"])

    @staticmethod
    def _runs_over(conn: sqlite3.Connection, *run_ids: str | None) -> bool:
        """Every one of ``run_ids`` is a run that ended as failed or aborted."""
        for run_id in run_ids:
            row = conn.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None or row["status"] not in ("failed", "aborted"):
                return False
        return True

    def update_run(self, run_id: str, **fields: Any) -> bool:
        if not fields:
            return False
        unknown = set(fields) - _RUN_COLUMNS
        if unknown:
            raise ValueError(f"unknown run columns: {', '.join(sorted(unknown))}")
        assignments = ", ".join(f"{col} = ?" for col in fields)
        with self._write() as conn:
            cursor = conn.execute(
                f"UPDATE runs SET {assignments} WHERE run_id = ?",
                [*fields.values(), run_id],
            )
            return cursor.rowcount == 1

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        row = self._get_conn().execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def list_runs(
        self,
        since: float | None = None,
        status: str | None = None,
        project: str | None = None,
        *,
        task_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if since is not None:
            clauses.append("started_at >= ?")
            params.append(since)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if project is not None:
            clauses.append("project = ?")
            params.append(project)
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        sql = "SELECT * FROM runs"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY started_at DESC"
        rows = self._get_conn().execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def hand_back(
        self,
        run_id: str,
        stage: str,
        *,
        rework: dict[str, Any] | None = None,
        reopen_pr: dict[str, Any] | None = None,
        retry: bool = False,
    ) -> bool:
        """Mark a run (and its task) ``resuming`` at ``stage`` for the worker to pick up."""
        if retry and rework is not None:
            return False
        if reopen_pr is not None and (rework is None or stage != "implement"):
            return False
        now = time.time()
        with self._write() as conn:
            if rework is not None:
                run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
                approval = conn.execute(
                    "SELECT id, kind FROM approvals WHERE run_id = ? AND decision = 'pending' "
                    "ORDER BY id DESC LIMIT 1",
                    (run_id,),
                ).fetchone()
                if reopen_pr is not None:
                    if (
                        run is None
                        or run["status"] != "landed"
                        or run["delivery"] != "pr"
                        or not run["pr_url"]
                        or run["pr_url"] != reopen_pr["pr_url"]
                        or approval is not None
                        or rework["approval_id"] is not None
                    ):
                        return False
                    terminal = sorted(TERMINAL_RUN_STATUSES)
                    if conn.execute(
                        "SELECT 1 FROM runs WHERE task_id = ? AND run_id != ? "
                        f"AND status NOT IN ({', '.join('?' for _ in terminal)}) LIMIT 1",
                        (run["task_id"], run_id, *terminal),
                    ).fetchone():
                        return False
                elif (
                    stage != "implement"
                    or run is None
                    or run["status"] != "awaiting_approval"
                    or approval is None
                    or approval["kind"] != "merge"
                    or approval["id"] != rework["approval_id"]
                ):
                    return False
                rounds = conn.execute(
                    "SELECT COUNT(*) FROM run_events WHERE run_id = ? AND type = 'rework_requested'",
                    (run_id,),
                ).fetchone()[0]
                iterations = conn.execute(
                    "SELECT COALESCE(MAX(n), 0) FROM iterations WHERE run_id = ?",
                    (run_id,),
                ).fetchone()[0]
                payload = {**rework, "round": rounds + 1, "iterations_before": iterations}
                if reopen_pr is not None:
                    conn.execute(
                        "UPDATE runs SET head_commit = NULL, worktree_path = ?, base_commit = ? "
                        "WHERE run_id = ?",
                        (reopen_pr["worktree_path"], reopen_pr["base_commit"], run_id),
                    )
                    conn.execute(
                        "INSERT INTO run_events (run_id, ts, source, stage, type, payload) "
                        "VALUES (?, ?, 'helmraiser', 'implement', 'rework_reopened', ?)",
                        (run_id, now, json.dumps(reopen_pr)),
                    )
                else:
                    conn.execute(
                        "UPDATE approvals SET decision = 'rework', note = ?, decided_at = ? WHERE id = ?",
                        (rework["note"], now, approval["id"]),
                    )
                conn.execute(
                    "INSERT INTO run_events (run_id, ts, source, stage, type, payload) "
                    "VALUES (?, ?, 'helmraiser', 'implement', 'rework_requested', ?)",
                    (run_id, now, json.dumps(payload)),
                )
            sql = "UPDATE runs SET status = ?, stage = ? WHERE run_id = ?"
            if retry:
                sql += " AND status = 'failed'"
            cursor = conn.execute(sql, (RESUMING_RUN_STATUS, stage, run_id))
            if cursor.rowcount != 1:
                return False
            handed = conn.execute(
                "SELECT task_id, cost_usd FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if rework is not None or retry:
                conn.execute(
                    "INSERT INTO run_events (run_id, ts, source, stage, type, payload) "
                    "VALUES (?, ?, 'helmraiser', ?, 'run_cost_reset', ?)",
                    (
                        run_id,
                        now,
                        stage,
                        json.dumps({"cost_before_usd": float(handed["cost_usd"] or 0.0)}),
                    ),
                )
            conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE task_id = ?",
                (
                    self._task_status(conn, handed["task_id"], RESUMING_RUN_STATUS, run_id),
                    now,
                    handed["task_id"],
                ),
            )
            return True

    def next_resumable(
        self,
        project: str | None = None,
        *,
        scope: ProjectScope | None = None,
        config: dict[str, Any] | None = None,
        exclude: Collection[str] = (),
    ) -> dict[str, Any] | None:
        """The oldest ``resuming`` run ``work`` would resume next.

        At limit 1 a run waits while another is neither terminal nor resuming.
        Higher limits allow safe siblings using the candidate's existing slot.
        A review waits for its recorded reviewer's provider hold to clear."""
        from helmraiser.ledger.scheduling import project_hold

        config = load_config() if config is None else config
        params: list[Any] = [RESUMING_RUN_STATUS]
        sql = "SELECT r.* FROM runs r WHERE r.status = ?"
        if project is not None:
            sql += " AND r.project = ?"
            params.append(project)
        if scope is not None:
            scope_sql, scope_params = scope.sql("r.project")
            sql += scope_sql
            params.extend(scope_params)
        sql += " ORDER BY r.started_at ASC"
        holds = None
        for row in self._get_conn().execute(sql, params).fetchall():
            if row["run_id"] in exclude:
                continue
            run = dict(row)
            if run["stage"] == "review":
                if holds is None:
                    holds = self.provider_holds(time.time(), prune_expired=False)
                if review_park(run, holds) is not None:
                    continue
            task = self.get_task(row["task_id"])
            if (
                task
                and project_hold(
                    task,
                    self.list_tasks(project=row["project"]),
                    self._with_pairs(self.list_runs(project=row["project"])),
                    config,
                    resume_id=row["run_id"],
                )
                is None
            ):
                return run
        return None

    def claim_resumable(
        self, run_id: str, *, checked: bool = False, config: dict[str, Any] | None = None
    ) -> bool:
        """``resuming`` → ``running`` in one statement; False if another worker (or a
        ``reject``) got there first."""
        with self._write() as conn:
            if checked:
                run = self.get_run(run_id)
                if not run or self.is_paused():
                    return False
                # Exclude other candidates, not other holders, to check this run only.
                others = {
                    r["run_id"]
                    for r in self.list_runs(project=run["project"])
                    if r["run_id"] != run_id
                }
                if (
                    self.next_resumable(project=run["project"], config=config, exclude=others)
                    is None
                ):
                    return False
            cursor = conn.execute(
                "UPDATE runs SET status = 'running' WHERE run_id = ? AND status = ?",
                (run_id, RESUMING_RUN_STATUS),
            )
            return cursor.rowcount == 1

    def finish_run(
        self,
        run_id: str,
        status: str,
        failure_reason: str | None = None,
        *,
        ended_at: float | None = None,
    ) -> bool:
        """``ended_at`` defaults to now; pass the run's earlier end to keep it."""
        with self._write() as conn:
            return self._finish_run(conn, run_id, status, failure_reason, ended_at)

    @staticmethod
    def _finish_run(
        conn: sqlite3.Connection,
        run_id: str,
        status: str,
        failure_reason: str | None,
        ended_at: float | None,
    ) -> bool:
        cursor = conn.execute(
            "UPDATE runs SET status = ?, failure_reason = ?, ended_at = ? WHERE run_id = ?",
            (status, failure_reason, time.time() if ended_at is None else ended_at, run_id),
        )
        return cursor.rowcount == 1

    def close_run(
        self,
        run_id: str,
        status: str,
        failure_reason: str | None = None,
        *,
        ended_at: float | None = None,
    ) -> bool:
        """Write a run's outcome and its task's status together; False if the run is missing."""
        with self._write() as conn:
            row = conn.execute("SELECT task_id FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                return False
            self._finish_run(conn, run_id, status, failure_reason, ended_at)
            self._set_task_status(conn, str(row["task_id"]), status, time.time(), run_id=run_id)
            return True

    # ── Experiments ───────────────────────────────────────────────────
    # Each method raises ``ValueError(upgrade_pending)`` on a ledger left at version 11.

    def start_experiment(
        self,
        name: str,
        arms: dict[str, Any],
        *,
        quota_brake: float,
        end_pairs: int | None = None,
        end_at: float | None = None,
        exclude_projects: Iterable[str] = (),
    ) -> int:
        """Record an active experiment with a frozen copy of its arms. Refused while
        another experiment is active or when the name is taken."""
        self._require_experiments()
        with self._write() as conn:
            active = conn.execute("SELECT name FROM experiments WHERE status = 'active'").fetchone()
            if active is not None:
                raise ValueError(f"experiment {active['name']} is already active")
            if conn.execute("SELECT 1 FROM experiments WHERE name = ?", (name,)).fetchone():
                raise ValueError(f"experiment {name} already exists")
            cursor = conn.execute(
                "INSERT INTO experiments (name, arms, end_pairs, end_at, quota_brake, "
                "exclude_projects, started_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    name,
                    json.dumps(arms),
                    end_pairs,
                    end_at,
                    quota_brake,
                    json.dumps(list(exclude_projects)),
                    time.time(),
                ),
            )
            return int(cursor.lastrowid or 0)

    def end_experiment(self, experiment_id: int, reason: str) -> bool:
        """End an active experiment; False when it is not active."""
        self._require_experiments()
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE experiments SET status = 'ended', ended_at = ?, end_reason = ? "
                "WHERE id = ? AND status = 'active'",
                (time.time(), reason, experiment_id),
            )
            return cursor.rowcount == 1

    def get_experiment(self, name: str) -> dict[str, Any] | None:
        self._require_experiments()
        row = (
            self._get_conn().execute("SELECT * FROM experiments WHERE name = ?", (name,)).fetchone()
        )
        return self._decode_experiment(row) if row else None

    def experiment_by_id(self, experiment_id: int) -> dict[str, Any] | None:
        self._require_experiments()
        row = (
            self._get_conn()
            .execute("SELECT * FROM experiments WHERE id = ?", (experiment_id,))
            .fetchone()
        )
        return self._decode_experiment(row) if row else None

    def active_experiment(self) -> dict[str, Any] | None:
        self._require_experiments()
        row = (
            self._get_conn().execute("SELECT * FROM experiments WHERE status = 'active'").fetchone()
        )
        return self._decode_experiment(row) if row else None

    @staticmethod
    def _decode_experiment(row: sqlite3.Row) -> dict[str, Any]:
        decoded = dict(row)
        decoded["arms"] = json.loads(decoded["arms"])
        decoded["exclude_projects"] = json.loads(decoded["exclude_projects"])
        return decoded

    def create_pair(self, experiment_id: int, task_id: str, arm_x: str, arm_y: str) -> int:
        """Record a task's pair: ``arm_x`` and ``arm_y`` are the arm names behind X and Y."""
        self._require_experiments()
        with self._write() as conn:
            cursor = conn.execute(
                "INSERT INTO pairs (experiment_id, task_id, arm_x, arm_y, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (experiment_id, task_id, arm_x, arm_y, time.time()),
            )
            return int(cursor.lastrowid or 0)

    def get_pair(self, experiment_id: int, task_id: str) -> dict[str, Any] | None:
        self._require_experiments()
        row = (
            self._get_conn()
            .execute(
                "SELECT * FROM pairs WHERE experiment_id = ? AND task_id = ?",
                (experiment_id, task_id),
            )
            .fetchone()
        )
        if row is None:
            return None
        decoded = dict(row)
        decoded["unblinded"] = bool(decoded["unblinded"])
        return decoded

    def pair_for_run(self, run_id: str) -> dict[str, Any] | None:
        """The pair that ``run_id`` is run X or run Y of. None for an unpaired run, and
        on a ledger left at version 11, which has no pairs."""
        if not self.experiments_available:
            return None
        row = (
            self._get_conn()
            .execute("SELECT * FROM pairs WHERE run_x = ? OR run_y = ?", (run_id, run_id))
            .fetchone()
        )
        if row is None:
            return None
        decoded = dict(row)
        decoded["unblinded"] = bool(decoded["unblinded"])
        return decoded

    @staticmethod
    def _decode_pair(row: sqlite3.Row) -> dict[str, Any]:
        decoded = dict(row)
        decoded["unblinded"] = bool(decoded["unblinded"])
        return decoded

    def pair_for_task(self, task_id: str) -> dict[str, Any] | None:
        """The task's pair, the newest when it has one in several experiments. None
        without one, and on a ledger left at version 11."""
        if not self.experiments_available:
            return None
        row = (
            self._get_conn()
            .execute("SELECT * FROM pairs WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,))
            .fetchone()
        )
        return self._decode_pair(row) if row else None

    def experiment_pairs(self, experiment_id: int) -> list[dict[str, Any]]:
        """Every pair of the experiment, in the order they were made."""
        self._require_experiments()
        rows = self._get_conn().execute(
            "SELECT * FROM pairs WHERE experiment_id = ? ORDER BY id", (experiment_id,)
        )
        return [self._decode_pair(row) for row in rows.fetchall()]

    def unpicked_pairs(self) -> list[dict[str, Any]]:
        """Every pair without a pick; none on a ledger left at version 11."""
        if not self.experiments_available:
            return []
        rows = self._get_conn().execute("SELECT * FROM pairs WHERE pick IS NULL ORDER BY id")
        return [self._decode_pair(row) for row in rows.fetchall()]

    def _with_pairs(self, runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Set ``pair`` on each run, for ``project_hold``: its pair's id, None when it
        is unpaired. And ``pair_lost``, for ``dependency_holds``: whether the run is
        the one its pair's pick did not choose (``pair_loser``)."""
        pairs: dict[str, int] = {}
        lost: set[str] = set()
        if self.experiments_available:
            by_id = {run["run_id"]: run for run in runs}
            for row in self._get_conn().execute("SELECT id, run_x, run_y, pick FROM pairs"):
                pairs[row["run_x"]] = pairs[row["run_y"]] = row["id"]
                loser = pair_loser(dict(row), by_id)
                if loser is not None:
                    lost.add(loser)
        for run in runs:
            run["pair"] = pairs.get(run["run_id"])
            run["pair_lost"] = run["run_id"] in lost
        return runs

    def experiment_pair_counts(self, experiment_id: int) -> dict[str, Any]:
        """Count picks using the actual blind-label arm assignments."""
        self._require_experiments()
        counts: dict[str, Any] = {
            "total": 0,
            "picked": 0,
            "judged_wins": {"A": 0, "B": 0},
            "failure_wins": {"A": 0, "B": 0},
            "ties": 0,
            "unpicked": 0,
        }
        rows = (
            self._get_conn()
            .execute(
                "SELECT arm_x, arm_y, pick, decided_by, COUNT(*) AS n FROM pairs "
                "WHERE experiment_id = ? GROUP BY arm_x, arm_y, pick, decided_by",
                (experiment_id,),
            )
            .fetchall()
        )
        for row in rows:
            n = row["n"]
            counts["total"] += n
            if row["pick"] is None:
                counts["unpicked"] += n
                continue
            counts["picked"] += n
            if row["decided_by"] == "tie":
                counts["ties"] += n
            elif row["decided_by"] in {"judged", "failure"}:
                arm = row["arm_x"] if row["pick"] == "X" else row["arm_y"]
                counts[f"{row['decided_by']}_wins"][arm] += n
        return counts

    def set_pair_pick(
        self,
        pair_id: int,
        pick: str,
        *,
        decided_by: str,
        reason: str | None = None,
        judge: str | None = None,
    ) -> bool:
        """Record a pair's pick once: False when the pair has a pick already (or does
        not exist). ``pick`` is ``tie`` exactly when ``decided_by`` is."""
        if pick not in PAIR_PICKS:
            raise ValueError(f"invalid pick: {pick}")
        if decided_by not in PAIR_DECISIONS:
            raise ValueError(f"invalid pick decision: {decided_by}")
        if (pick == "tie") != (decided_by == "tie"):
            raise ValueError(f"pick {pick} cannot be decided by {decided_by}")
        self._require_experiments()
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE pairs SET pick = ?, decided_by = ?, reason = ?, judge = ?, "
                "picked_at = ? WHERE id = ? AND pick IS NULL",
                (pick, decided_by, reason, judge, time.time(), pair_id),
            )
            return cursor.rowcount == 1

    def set_pair_unblinded(self, pair_id: int) -> bool:
        """Mark a pair whose setups were shown before its pick (``--reveal``). False
        when it was marked already, or has a pick: a picked pair's setups are no
        secret."""
        self._require_experiments()
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE pairs SET unblinded = 1 WHERE id = ? AND unblinded = 0 AND pick IS NULL",
                (pair_id,),
            )
            return cursor.rowcount == 1

    # ── Batch jobs ────────────────────────────────────────────────────

    def create_batch_job(self, job: Mapping[str, Any]) -> None:
        self._require_batches()
        with self._write() as conn:
            conn.execute(
                "INSERT INTO batch_jobs (job_id, status, priority, model, provider, "
                "items_total, concurrency, expect, max_calls, max_cost_usd, estimate, "
                "options, queued_at) VALUES (?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    job["job_id"],
                    job["priority"],
                    job["model"],
                    job["provider"],
                    job["items_total"],
                    job["concurrency"],
                    job.get("expect"),
                    job.get("max_calls"),
                    job.get("max_cost_usd"),
                    json.dumps(job["estimate"]),
                    json.dumps(job["options"]),
                    time.time(),
                ),
            )

    @staticmethod
    def _decode_batch_job(row: sqlite3.Row) -> dict[str, Any]:
        decoded = dict(row)
        decoded["estimate"] = json.loads(decoded["estimate"])
        decoded["options"] = json.loads(decoded["options"])
        return decoded

    def get_batch_job(self, job_id: str) -> dict[str, Any] | None:
        if not self.batches_available:
            return None
        row = (
            self._get_conn()
            .execute("SELECT * FROM batch_jobs WHERE job_id = ?", (job_id,))
            .fetchone()
        )
        return self._decode_batch_job(row) if row else None

    def list_batch_jobs(self, status: str | Collection[str] | None = None) -> list[dict[str, Any]]:
        if not self.batches_available:
            return []
        sql = "SELECT * FROM batch_jobs"
        params: tuple[str, ...] = ()
        if status is not None:
            params = (status,) if isinstance(status, str) else tuple(status)
            if not params:
                return []
            sql += f" WHERE status IN ({', '.join('?' for _ in params)})"
        rows = self._get_conn().execute(sql + " ORDER BY priority, queued_at, job_id", params)
        return [self._decode_batch_job(row) for row in rows]

    def claim_batch_job(self, job_id: str, pid: int) -> bool:
        """Claim a queued job, preserving the timestamp of its first claim."""
        self._require_batches()
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE batch_jobs SET status = 'running', pid = ?, "
                "started_at = COALESCE(started_at, ?) WHERE job_id = ? AND status = 'queued'",
                (pid, time.time(), job_id),
            )
            return cursor.rowcount == 1

    def move_batch_job(
        self,
        job_id: str,
        to: str,
        *,
        from_: Collection[str] | None = None,
        pause_reason: str | None = None,
        pause_kind: str | None = None,
        error: str | None = None,
    ) -> bool:
        """Move a job only if its current status allows it and matches ``from_``."""
        self._require_batches()
        if to == "paused" and pause_kind not in BATCH_PAUSE_KINDS:
            raise ValueError(f"invalid batch pause_kind: {pause_kind!r}")
        if isinstance(from_, str):
            from_ = (from_,)
        sources = [
            status
            for status, targets in BATCH_TRANSITIONS.items()
            if to in targets and (from_ is None or status in from_)
        ]
        if not sources:
            return False
        placeholders = ", ".join("?" for _ in sources)
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE batch_jobs SET status = ?, pause_reason = ?, pause_kind = ?, "
                "error = ?, ended_at = COALESCE(?, ended_at) "
                f"WHERE job_id = ? AND status IN ({placeholders})",
                (
                    to,
                    pause_reason if to == "paused" else None,
                    pause_kind if to == "paused" else None,
                    error,
                    time.time() if to in BATCH_TERMINAL else None,
                    job_id,
                    *sources,
                ),
            )
            return cursor.rowcount == 1

    def set_batch_limits(
        self, job_id: str, *, max_calls: int | None = None, max_cost_usd: float | None = None
    ) -> bool:
        """Replace the supplied limits; ``None`` leaves that limit unchanged."""
        self._require_batches()
        assignments = []
        values: list[int | float] = []
        if max_calls is not None:
            assignments.append("max_calls = ?")
            values.append(max_calls)
        if max_cost_usd is not None:
            assignments.append("max_cost_usd = ?")
            values.append(max_cost_usd)
        if not assignments:
            return False
        placeholders = ", ".join("?" for _ in BATCH_TERMINAL)
        with self._write() as conn:
            cursor = conn.execute(
                f"UPDATE batch_jobs SET {', '.join(assignments)} "
                f"WHERE job_id = ? AND status NOT IN ({placeholders})",
                (*values, job_id, *BATCH_TERMINAL),
            )
            return cursor.rowcount == 1

    def set_batch_items(self, job_id: str, done: int, failed: int) -> None:
        self._require_batches()
        with self._write() as conn:
            conn.execute(
                "UPDATE batch_jobs SET items_done = ?, items_failed = ? WHERE job_id = ?",
                (done, failed, job_id),
            )

    def record_batch_call(
        self,
        job_id: str,
        item_id: str,
        model: str,
        *,
        tokens_in: int,
        tokens_out: int,
        cost_usd: float,
        ok: bool,
        ts: float | None = None,
    ) -> None:
        """Record a finished call, including failures and retries of the same item."""
        self._require_batches()
        with self._write() as conn:
            conn.execute(
                "INSERT INTO batch_calls (job_id, item_id, model, ts, ok, tokens_in, "
                "tokens_out, cost_usd) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    job_id,
                    item_id,
                    model,
                    time.time() if ts is None else ts,
                    int(ok),
                    tokens_in,
                    tokens_out,
                    cost_usd,
                ),
            )

    def batch_progress(self, job_id: str) -> dict[str, int | float]:
        if not self.batches_available:
            return {"calls": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0}
        row = (
            self._get_conn()
            .execute(
                "SELECT COUNT(*) AS calls, COALESCE(SUM(tokens_in), 0) AS tokens_in, "
                "COALESCE(SUM(tokens_out), 0) AS tokens_out, COALESCE(SUM(cost_usd), 0.0) AS cost_usd "
                "FROM batch_calls WHERE job_id = ?",
                (job_id,),
            )
            .fetchone()
        )
        return dict(row)

    def batch_spend_rows(self, since: float) -> list[dict[str, Any]]:
        if not self.batches_available:
            return []
        rows = self._get_conn().execute(
            "SELECT ts, model, cost_usd FROM batch_calls WHERE ts >= ? ORDER BY ts, id",
            (since,),
        )
        return [dict(row) for row in rows]

    # ── Events ────────────────────────────────────────────────────────

    def append_event(
        self,
        run_id: str,
        source: str,
        type: str,
        payload: dict[str, Any],
        stage: str | None = None,
        session_id: str | None = None,
    ) -> int:
        with self._write() as conn:
            cursor = conn.execute(
                "INSERT INTO run_events (run_id, ts, source, stage, session_id, type, payload) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    time.time(),
                    source,
                    stage,
                    session_id,
                    type,
                    json.dumps(payload, default=str),
                ),
            )
            return int(cursor.lastrowid or 0)

    def reworks(self, run_id: str) -> list[dict[str, Any]]:
        """Ordered approver rework requests (not automatic review feedback)."""
        return [e["payload"] for e in self.events(run_id, types=("rework_requested",))]

    def events(
        self,
        run_id: str,
        since_id: int = 0,
        types: tuple[str, ...] = (),
        exclude_sources: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        """A run's events in order, filtered by type and source before decoding payloads."""
        sql = "SELECT * FROM run_events WHERE run_id = ? AND id > ?"
        if types:
            sql += f" AND type IN ({', '.join('?' * len(types))})"
        if exclude_sources:
            sql += f" AND source NOT IN ({', '.join('?' * len(exclude_sources))})"
        params = (run_id, since_id, *types, *exclude_sources)
        rows = self._get_conn().execute(f"{sql} ORDER BY id", params).fetchall()
        result = []
        for row in rows:
            event = dict(row)
            event["payload"] = json.loads(event["payload"])
            result.append(event)
        return result

    # ── Iterations / evidence / approvals ─────────────────────────────

    def start_iteration(self, run_id: str, n: int, session_id: str, model: str) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO iterations (run_id, n, session_id, model, started_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (run_id, n, session_id, model, time.time()),
            )

    def finish_iteration(
        self,
        run_id: str,
        n: int,
        *,
        agent_ok: bool,
        commit_sha: str | None,
        verify_passed: bool | None,
        verify_results: list[dict[str, Any]],
        cost_usd: float = 0.0,
    ) -> bool:
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE iterations SET ended_at = ?, agent_ok = ?, commit_sha = ?, "
                "verify_passed = ?, verify_results = ?, cost_usd = ? WHERE run_id = ? AND n = ?",
                (
                    time.time(),
                    int(agent_ok),
                    commit_sha,
                    None if verify_passed is None else int(verify_passed),
                    json.dumps(verify_results, default=str),
                    cost_usd,
                    run_id,
                    n,
                ),
            )
            return cursor.rowcount == 1

    def record_verify(
        self,
        run_id: str,
        n: int,
        *,
        commit_sha: str | None,
        verify_passed: bool,
        verify_results: list[dict[str, Any]],
    ) -> bool:
        """Replace iteration ``n``'s verify outcome (a retried run re-verifies its last)."""
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE iterations SET commit_sha = ?, verify_passed = ?, verify_results = ? "
                "WHERE run_id = ? AND n = ?",
                (
                    commit_sha,
                    int(verify_passed),
                    json.dumps(verify_results, default=str),
                    run_id,
                    n,
                ),
            )
            return cursor.rowcount == 1

    def iterations(self, run_id: str) -> list[dict[str, Any]]:
        rows = (
            self._get_conn()
            .execute("SELECT * FROM iterations WHERE run_id = ? ORDER BY n", (run_id,))
            .fetchall()
        )
        result = []
        for row in rows:
            item = dict(row)
            if item["verify_results"] is not None:
                item["verify_results"] = json.loads(item["verify_results"])
            result.append(item)
        return result

    def spend_rows(self, since: float) -> list[dict[str, Any]]:
        """Runs and all their iterations relevant to spend since ``since``.

        A CTE first identifies relevant runs so attribution needs one query while
        still seeing old iterations when calculating each run's remainder.
        """
        rows = (
            self._get_conn()
            .execute(
                "WITH relevant AS ("
                " SELECT DISTINCT r.run_id FROM runs r LEFT JOIN iterations i ON i.run_id = r.run_id"
                " WHERE COALESCE(r.ended_at, r.started_at) >= ?"
                " OR COALESCE(i.ended_at, i.started_at) >= ?"
                ") SELECT r.run_id, r.model_review, r.model_plan, r.plan_cost_usd,"
                " r.cost_usd AS run_cost_usd,"
                " r.started_at AS run_started_at, r.ended_at AS run_ended_at,"
                " i.n, i.model, i.cost_usd AS iteration_cost_usd,"
                " i.started_at AS iteration_started_at, i.ended_at AS iteration_ended_at"
                " FROM relevant x JOIN runs r ON r.run_id = x.run_id"
                " LEFT JOIN iterations i ON i.run_id = r.run_id"
                " ORDER BY r.run_id, i.n",
                (since, since),
            )
            .fetchall()
        )
        return [dict(row) for row in rows]

    def record_evidence(
        self,
        run_id: str,
        name: str,
        *,
        ok: bool,
        exit_code: int | None,
        artifacts: list[str],
        tail: str | None = None,
    ) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO evidence (run_id, name, ok, exit_code, artifacts, tail) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, name, int(ok), exit_code, json.dumps(artifacts), tail),
            )

    def evidence(self, run_id: str) -> list[dict[str, Any]]:
        rows = (
            self._get_conn()
            .execute("SELECT * FROM evidence WHERE run_id = ? ORDER BY rowid", (run_id,))
            .fetchall()
        )
        result = []
        for row in rows:
            item = dict(row)
            item["artifacts"] = json.loads(item["artifacts"])
            result.append(item)
        return result

    def record_approval(
        self, run_id: str, kind: str, decision: str, note: str | None = None
    ) -> int:
        """Record ``approved``, ``declined``, ``rejected``, ``rework``, or a ``pending`` plan/merge
        approval that waits for the owner (resolved later by ``decide_approval``)."""
        with self._write() as conn:
            cursor = conn.execute(
                "INSERT INTO approvals (run_id, kind, decision, note, decided_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (run_id, kind, decision, note, time.time()),
            )
            return int(cursor.lastrowid or 0)

    def decide_approval(self, approval_id: int, decision: str, note: str | None = None) -> bool:
        with self._write() as conn:
            cursor = conn.execute(
                "UPDATE approvals SET decision = ?, note = ?, decided_at = ? WHERE id = ?",
                (decision, note, time.time(), approval_id),
            )
            return cursor.rowcount == 1

    def pending_approval(self, run_id: str) -> dict[str, Any] | None:
        row = (
            self._get_conn()
            .execute(
                "SELECT * FROM approvals WHERE run_id = ? AND decision = 'pending' "
                "ORDER BY id DESC LIMIT 1",
                (run_id,),
            )
            .fetchone()
        )
        return dict(row) if row else None

    def approvals(self, run_id: str) -> list[dict[str, Any]]:
        rows = (
            self._get_conn()
            .execute("SELECT * FROM approvals WHERE run_id = ? ORDER BY id", (run_id,))
            .fetchall()
        )
        return [dict(r) for r in rows]

    # ── Queue state ───────────────────────────────────────────────────

    def _get_state(self, conn: sqlite3.Connection, key: str) -> str | None:
        row = conn.execute("SELECT value FROM queue_state WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else None

    @staticmethod
    def _set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute("INSERT OR REPLACE INTO queue_state (key, value) VALUES (?, ?)", (key, value))

    def observe_head(self, project: str, head: str, now: float) -> float:
        """Return when this HEAD was first seen, resetting the time if HEAD moved."""
        key = f"idle_head:{project}"
        with self._write() as conn:
            raw = self._get_state(conn, key)
            if raw is not None:
                observation = json.loads(raw)
                if observation["head"] == head:
                    return float(observation["since"])
            self._set_state(conn, key, json.dumps({"head": head, "since": now}))
        return now

    def head_observation(self, project: str) -> dict[str, Any] | None:
        raw = self._get_state(self._get_conn(), f"idle_head:{project}")
        return cast(dict[str, Any], json.loads(raw)) if raw is not None else None

    def mark_idle_scout(self, scout_id: str, project: str, head: str, started_at: float) -> None:
        """Record a start before the child creates its scout row."""
        mark = {"scout_id": scout_id, "project": project, "head": head, "started_at": started_at}
        with self._write() as conn:
            self._set_state(conn, f"idle_scout:{scout_id}", json.dumps(mark))

    def clear_idle_scout(self, scout_id: str) -> None:
        with self._write() as conn:
            conn.execute("DELETE FROM queue_state WHERE key = ?", (f"idle_scout:{scout_id}",))

    def idle_scout_marks(self, project: str | None = None) -> list[dict[str, Any]]:
        rows = self._get_conn().execute(
            "SELECT value FROM queue_state WHERE key GLOB 'idle_scout:*'"
        )
        marks: list[dict[str, Any]] = [json.loads(row["value"]) for row in rows]
        return sorted(
            (mark for mark in marks if project is None or mark["project"] == project),
            key=lambda mark: (mark["started_at"], mark["scout_id"]),
        )

    def add_idle_seconds(self, project: str, now: float, seconds: float) -> None:
        hour = datetime.fromtimestamp(now, UTC).strftime("%Y%m%dT%H")
        key = f"idle_seconds:{hour}:{project}"
        with self._write() as conn:
            previous = float(self._get_state(conn, key) or 0.0)
            self._set_state(conn, key, str(previous + seconds))

    def idle_seconds(
        self, since: float | None, project: str | None = None, *, now: float | None = None
    ) -> dict[str, float]:
        """Sum whole UTC hour buckets, including the hours containing since and now."""
        now = time.time() if now is None else now
        if since is not None and since > now:
            return {}
        first = (
            datetime.fromtimestamp(since, UTC).strftime("%Y%m%dT%H") if since is not None else ""
        )
        last = datetime.fromtimestamp(now, UTC).strftime("%Y%m%dT%H")
        totals: dict[str, float] = {}
        rows = self._get_conn().execute(
            "SELECT key, value FROM queue_state WHERE key GLOB 'idle_seconds:*'"
        )
        for row in rows:
            _, hour, path = row["key"].split(":", 2)
            if first <= hour <= last and (project is None or path == project):
                totals[path] = totals.get(path, 0.0) + float(row["value"])
        return totals

    def pause_queue(self, reason: str, until: float | None = None) -> None:
        """Pause dispatch until ``until`` (epoch seconds; None = until resumed)."""
        with self._write() as conn:
            self._set_state(conn, "paused_until", "" if until is None else repr(float(until)))
            self._set_state(conn, "pause_reason", reason)

    def resume_queue(self) -> None:
        with self._write() as conn:
            conn.execute("DELETE FROM queue_state WHERE key IN ('paused_until', 'pause_reason')")
            rows = conn.execute(
                "SELECT key, value FROM queue_state WHERE key GLOB 'provider_hold:*'"
            ).fetchall()
            conn.executemany(
                "DELETE FROM queue_state WHERE key = ?",
                [
                    (row["key"],)
                    for row in rows
                    if json.loads(row["value"]).get("manual") is not True
                ],
            )

    def hold_provider(
        self, provider: str, until: float, detail: str | None, *, manual: bool = False
    ) -> None:
        key = f"provider_hold:{provider}"
        value: dict[str, Any] = {"until": float(until), "detail": detail}
        with self._write() as conn:
            if manual:
                value["manual"] = True
            else:
                raw = self._get_state(conn, key)
                if raw is not None:
                    old = json.loads(raw)
                    if old.get("manual") is True and float(old["until"]) > max(time.time(), until):
                        return
            self._set_state(conn, key, json.dumps(value))

    @staticmethod
    def _read_provider_holds(
        conn: sqlite3.Connection, now: float
    ) -> tuple[dict[str, dict[str, Any]], list[str]]:
        rows = conn.execute(
            "SELECT key, value FROM queue_state WHERE key LIKE 'provider_hold:%' ORDER BY key"
        ).fetchall()
        holds: dict[str, dict[str, Any]] = {}
        expired: list[str] = []
        for row in rows:
            value = json.loads(str(row["value"]))
            until = float(value["until"])
            if until <= now:
                expired.append(str(row["key"]))
                continue
            holds[str(row["key"]).split(":", 1)[1]] = {
                "until": until,
                "detail": value.get("detail"),
                "manual": value.get("manual") is True,
            }
        return holds, expired

    def provider_holds(
        self, now: float, *, prune_expired: bool = True
    ) -> dict[str, dict[str, Any]]:
        """Active provider holds; pass ``prune_expired=False`` for a read-only lookup."""
        if not prune_expired:
            holds, _ = self._read_provider_holds(self._get_conn(), now)
            return holds
        with self._write() as conn:
            holds, expired = self._read_provider_holds(conn, now)
            if expired:
                conn.executemany(
                    "DELETE FROM queue_state WHERE key = ?", [(key,) for key in expired]
                )
            return holds

    def clear_provider_hold(self, provider: str) -> bool:
        """Remove the provider's row, returning whether its hold was still active."""
        key = f"provider_hold:{provider}"
        with self._write() as conn:
            raw = self._get_state(conn, key)
            if raw is None:
                return False
            active = float(json.loads(raw)["until"]) > time.time()
            conn.execute("DELETE FROM queue_state WHERE key = ?", (key,))
            return active

    def is_paused(self) -> dict[str, Any] | None:
        """``{"reason", "until"}`` while paused, else None."""
        conn = self._get_conn()
        raw_until = self._get_state(conn, "paused_until")
        if raw_until is None:
            return None
        until = float(raw_until) if raw_until else None
        if until is not None and until <= time.time():
            return None
        return {"reason": self._get_state(conn, "pause_reason") or "", "until": until}

    def scout_lens_override(self, lens: str) -> dict[str, Any]:
        raw = self._get_state(self._get_conn(), f"scout_lens:{lens}")
        return json.loads(raw) if raw else {}

    def set_scout_lens_override(
        self, lens: str, *, auto: bool | None = None, cooldown_hours: float | None = None
    ) -> None:
        from helmraiser.loop.scout_lenses import lens_text

        lens_text(lens)
        if auto is None and cooldown_hours is None:
            raise ValueError("provide auto or cooldown_hours")
        if auto is not None and not isinstance(auto, bool):
            raise ValueError("auto must be boolean")
        if cooldown_hours is not None and (
            isinstance(cooldown_hours, bool)
            or not isinstance(cooldown_hours, (int, float))
            or not math.isfinite(cooldown_hours)
            or cooldown_hours <= 0
        ):
            raise ValueError("cooldown_hours must be finite and positive")
        with self._write() as conn:
            key = f"scout_lens:{lens}"
            raw = self._get_state(conn, key)
            value = json.loads(raw) if raw else {}
            if auto is not None:
                value["auto"] = auto
            if cooldown_hours is not None:
                value["cooldown_hours"] = cooldown_hours
            self._set_state(conn, key, json.dumps(value))

    def reset_scout_lens_override(self, lens: str) -> None:
        with self._write() as conn:
            conn.execute("DELETE FROM queue_state WHERE key = ?", (f"scout_lens:{lens}",))

    def caps_switch(self) -> str | None:
        value = self._get_state(self._get_conn(), "caps_enforced")
        return value if value in ("on", "off") else None

    def set_caps_switch(self, value: str | None) -> None:
        if value not in (None, "on", "off"):
            raise ValueError("caps switch must be 'on', 'off', or None")
        with self._write() as conn:
            if value is None:
                conn.execute("DELETE FROM queue_state WHERE key = 'caps_enforced'")
            else:
                self._set_state(conn, "caps_enforced", value)
