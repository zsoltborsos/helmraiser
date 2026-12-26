"""The long-running ``work`` loop: ``work --watch`` / ``--max-parallel`` / ``worker start``.

Most tests drive ``Supervisor`` with fake children and a fake clock: a fake child
claims its project's next run from the ledger as ``work --once --project`` would,
and finishes after a few fake seconds. One test spawns real children
(``python -m helmraiser work --once``) through the fake pi.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Collection
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import helmraiser
from helmraiser import config as config_module
from helmraiser import leeboard
from helmraiser.cli import app, commands, scout_commands, supervisor, worker_commands
from helmraiser.cli.supervisor import (
    NO_RUN_BACKOFF_S,
    PROJECT_ERROR_BACKOFF_S,
    CodeVersion,
    Supervisor,
    SupervisorResult,
)
from helmraiser.cli.worker_commands import update_record
from helmraiser.config import save_config
from helmraiser.ledger.db import Ledger, ProjectScope
from helmraiser.loop import admission, progress_write, spend
from helmraiser.loop.batch import snapshot_items
from helmraiser.loop.progress import daily_progress_path
from helmraiser.loop.scout import report_draft
from helmraiser.pi.adapter import PiJsonAdapter
from helmraiser.storage.state import StateManager
from helmraiser.task.loader import render_task
from helmraiser.task.model import PRIORITY_RANK
from helmraiser.task.project import effective_run_limit
from helmraiser.utils import markdown
from helmraiser.utils.process import process_start_token
from tests.cli.test_held_base_sync import seed_pr_dependency_chain, stub_sync
from tests.conftest import FakePi, configured_test_config
from tests.ledger.test_db import busy_error, make_spec, run_row
from tests.loop.test_architecture import PART, _commit_map, _put
from tests.loop.test_progress import _append_event_at, _commit_at, _seed_run
from tests.loop.test_progress_overview import NOW, START, _task
from tests.loop.test_reconcile import FakeController
from tests.loop.test_scout_recovery import make_scout_lock, seed_scout
from tests.loop.test_scout_triage import seed_draft
from tests.loop.test_structure_note import SAMPLE

runner = CliRunner()


@pytest.fixture(autouse=True)
def runtime_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.delenv("HELMRAISER_RESTART_CHILDREN", raising=False)


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    path = tmp_path / "data"
    path.mkdir()
    return path


@pytest.fixture
def ledger(data_dir: Path) -> Ledger:
    return Ledger(data_dir / "helmraiser.db")


class FakeChild:
    def __init__(self, harness: Harness, pid: int, finish: Callable[[], int], project: str = ""):
        self.harness = harness
        self.pid = pid
        self.project = project
        self.finish_at = harness.now + harness.duration
        self.finish = finish
        self.code: int | None = None

    def poll(self) -> int | None:
        if self.code is None and self.harness.now >= self.finish_at:
            self.code = self.finish()
        return self.code


class FakeNotePass(FakeChild):
    def __init__(self, harness: Harness, pid: int, output: Path):
        super().__init__(harness, pid, lambda: 0)
        self.finish_at = float("inf")
        self.output = output
        self.calls: list[str | tuple[str, float | None]] = []
        self.ignore_term = False
        self.poll_error: OSError | None = None

    def poll(self) -> int | None:
        if self.poll_error is not None:
            raise self.poll_error
        return super().poll()

    def terminate(self) -> None:
        self.calls.append("terminate")
        if not self.ignore_term:
            self.code = -signal.SIGTERM

    def wait(self, timeout: float | None = None) -> int:
        self.calls.append(("wait", timeout))
        if self.code is None and timeout is not None:
            raise subprocess.TimeoutExpired("structure-note", timeout)
        assert self.code is not None
        return self.code

    def kill(self) -> None:
        self.calls.append("kill")
        self.code = -signal.SIGKILL


class TestAdoptedProcess:
    def test_stat_parses_last_parenthesis(self, tmp_path: Path):
        path = tmp_path / "123"
        path.mkdir()
        stat = path / "stat"
        stat.write_text("123 (a strange ) name) S " + "0 " * 18 + "456 0")
        assert supervisor._read_child_stat(123, tmp_path) == ("S", "456")
        stat.write_text("malformed")
        assert supervisor._read_child_stat(123, tmp_path) is None
        assert supervisor._read_child_stat(124, tmp_path) is None

    @pytest.mark.parametrize("status, expected", [(0, 0), (256, 1), (9, -9)])
    def test_wait_status_and_cached_completion(self, monkeypatch, status, expected):
        monkeypatch.setattr(supervisor, "_read_child_stat", lambda pid: ("S", "token"))
        calls = []
        monkeypatch.setattr(
            os, "waitpid", lambda pid, flags: calls.append((pid, flags)) or (pid, status)
        )
        process = supervisor.AdoptedProcess(123, "token")
        assert process.poll() == expected
        assert process.poll() == expected
        assert calls == [(123, os.WNOHANG)]

    @pytest.mark.parametrize(
        "identity, token", [(None, "token"), (("S", "new"), "old"), (("S", "token"), None)]
    )
    def test_missing_or_reused_identity_never_waits(self, monkeypatch, identity, token):
        monkeypatch.setattr(supervisor, "_read_child_stat", lambda pid: identity)
        monkeypatch.setattr(os, "waitpid", lambda *args: pytest.fail("unsafe wait"))
        assert supervisor.AdoptedProcess(123, token).poll() == 1
        assert supervisor.AdoptedProcess(1, token).poll() == 1

    @pytest.mark.parametrize("state, expected", [("S", None), ("Z", 1), ("X", 1)])
    def test_non_child_liveness(self, monkeypatch, state, expected):
        monkeypatch.setattr(supervisor, "_read_child_stat", lambda pid: (state, "token"))

        def wait(*args):
            raise ChildProcessError

        monkeypatch.setattr(os, "waitpid", wait)
        assert supervisor.AdoptedProcess(123, "token").poll() == expected

    def test_matching_child_is_live(self, monkeypatch):
        monkeypatch.setattr(supervisor, "_read_child_stat", lambda pid: ("S", "token"))
        monkeypatch.setattr(os, "waitpid", lambda *args: (0, 0))
        assert supervisor.AdoptedProcess(123, "token").poll() is None


class Harness:
    """Fake clock, sleep and children for ``Supervisor``."""

    def __init__(self, ledger: Ledger):
        self.ledger = ledger
        self.now = 0.0
        self.ticks = 0
        self.duration = 5.0
        self.hooks: dict[int, Callable[[], None]] = {}
        self.no_run: set[str] = set()
        self.children: list[FakeChild] = []
        self.note_passes: list[FakeNotePass] = []
        self.spawned: list[dict[str, Any]] = []
        self.scout_spawned: list[dict[str, Any]] = []
        self.batch_spawned: list[dict[str, Any]] = []
        self.batch_exit: dict[str, int] = {}
        self.scout_drafts: dict[str, int] = {}
        self.scout_fail: set[str] = set()
        self.max_alive = 0
        self.run_config: dict[str, Any] = {}

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.ticks += 1
        assert self.ticks < 5000, "the supervisor never exited"
        self.now += seconds
        hook = self.hooks.pop(self.ticks, None)
        if hook is not None:
            hook()

    def adopt_waits(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def waitpid(pid: int, flags: int) -> tuple[int, int]:
            assert flags == os.WNOHANG
            child = next(child for child in self.children if child.pid == pid)
            code = child.poll()
            return (0, 0) if code is None else (pid, code << 8)

        monkeypatch.setattr(os, "waitpid", waitpid)

    def alive(self) -> list[FakeChild]:
        return [child for child in self.children if child.code is None]

    def spawn_structure_notes(self, output: Path) -> FakeNotePass:
        assert output.parent.stat().st_mode & 0o777 == 0o700
        output.write_text('{"notes": []}')
        child = FakeNotePass(self, 2000 + len(self.note_passes), output)
        self.note_passes.append(child)
        return child

    def spawn(self, project: str, output: Path) -> FakeChild:
        """What ``work --once --json --project <project>`` does, in fake time."""
        running = [child.project for child in self.children if child.code is None]
        assert running.count(project) < effective_run_limit(Path(project), self.run_config)
        entry: dict[str, Any] = {"project": project, "at": self.now}
        run_id: str | None = None
        task_id: str | None = None
        resumable = self.ledger.next_resumable(project=project, config=self.run_config)
        if project in self.no_run:
            pass
        elif resumable is not None:
            run_id, task_id = str(resumable["run_id"]), str(resumable["task_id"])
            assert self.ledger.claim_resumable(run_id)
            entry["resumed"] = run_id
        else:
            row = self.ledger.next_queued(project=project, config=self.run_config)
            assert row is not None, f"nothing to run in {project}"
            task_id = str(row["task_id"])
            run_id = f"run-{len(self.spawned)}"
            self.ledger.create_run(run_row(run_id, task_id, project))
            self.ledger.set_task_status(task_id, "running")
            entry["task_id"] = task_id

        def finish() -> int:
            if run_id is None:
                output.write_text(json.dumps({"error": "nothing to run"}) + "\n")
                return 1
            StateManager(Path(project) / ".helmraiser/state.db").release_lock(run_id, task["id"])
            self.ledger.finish_run(run_id, "landed")
            self.ledger.set_task_status(str(task_id), "landed")
            outcome = {
                "run_id": run_id,
                "task_id": task_id,
                "status": "landed",
                "iterations": 1,
                "cost_usd": 0.25,
                "minutes": 1.0,
            }
            output.write_text(json.dumps(outcome) + "\n" + json.dumps({"runs": [outcome]}) + "\n")
            return 0

        child = FakeChild(self, 1000 + len(self.children), finish, project)
        if run_id:
            task = self.ledger.get_task(str(task_id))
            state = StateManager(Path(project) / ".helmraiser/state.db")
            assert state.acquire_lock(run_id, task["id"], child.pid)
        self.spawned.append(entry)
        self.children.append(child)
        self.max_alive = max(self.max_alive, len(self.alive()))
        return child

    def spawn_scout(
        self,
        project: str,
        output: Path,
        scout_id: str,
        request_id: int | None,
        lens: str = "state",
        *,
        idle: bool = False,
    ) -> FakeChild:
        """A model-free ``helmraiser scout --json`` child."""
        assert project not in [child.project for child in self.alive()]
        entry = {
            "project": project,
            "at": self.now,
            "scout_id": scout_id,
            "request_id": request_id,
            "lens": lens,
            "idle": idle,
        }
        request = self.ledger.get_scout_request(request_id) if request_id is not None else None
        idle_fields: dict[str, Any] = {}
        if idle:
            observation = self.ledger.head_observation(project)
            assert observation is not None
            idle_fields = {"head_commit": observation["head"], "started_at": self.now}
        self.ledger.create_scout(
            {
                "lens": request["lens"] if request else lens,
                "id": scout_id,
                "project": project,
                "model": "p/m",
                "request_id": request_id,
                "report_path": "/report",
                **idle_fields,
            }
        )

        def finish() -> int:
            failed = project in self.scout_fail
            count = self.scout_drafts.get(project, 0)
            outcome = "failed" if failed else "succeeded"
            drafts = [f"task-{number}" for number in range(count)]
            self.ledger.finish_scout(
                scout_id,
                outcome=outcome,
                cost_usd=0.0,
                tokens_in=0,
                tokens_out=0,
                drafts_written=drafts,
                ended_at=self.now if idle else None,
            )
            payload = {
                "scout_id": scout_id,
                "outcome": outcome,
                "written_task_ids": drafts,
                "written_paths": [],
                "rulings": [],
                "skipped_duplicates": [],
                "report_path": "/report",
                "usage": {},
                "error": "model failed" if failed else None,
            }
            output.write_text(json.dumps(payload) + "\n")
            return 1 if failed else 0

        child = FakeChild(self, 1000 + len(self.children), finish, project)
        self.scout_spawned.append(entry)
        self.children.append(child)
        self.max_alive = max(self.max_alive, len(self.alive()))
        return child

    def spawn_batch(self, job_id: str, output: Path) -> FakeChild:
        pid = 1000 + len(self.children)
        self.batch_spawned.append({"job_id": job_id, "at": self.now, "output": output})

        def finish() -> int:
            if exit_code := self.batch_exit.get(job_id, 0):
                return exit_code
            # Defer claiming until the child's fake time elapses.
            assert self.ledger.claim_batch_job(job_id, pid)
            assert self.ledger.move_batch_job(job_id, "done", from_=["running"])
            output.write_text(
                json.dumps(
                    {
                        "job_id": job_id,
                        "outcome": "done",
                        "items_done": 1,
                        "items_failed": 0,
                        "cost_usd": 0,
                        "results_path": str(output.parent / "results.jsonl"),
                    }
                )
                + "\n"
            )
            return 0

        child = FakeChild(self, pid, finish, f"batch:{job_id}")
        self.children.append(child)
        self.max_alive = max(self.max_alive, len(self.alive()))
        return child


@pytest.fixture
def harness(ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> Harness:
    monkeypatch.setattr(supervisor, "_read_child_stat", lambda pid: ("S", str(pid)))
    return Harness(ledger)


def walk(
    ledger: Ledger,
    skip: Callable[[dict[str, Any]], tuple[dict[str, Any], str] | None] = lambda row: None,
    *,
    config: dict[str, Any] | None = None,
) -> Callable[[ProjectScope, Collection[str]], admission.Decision]:
    """Walk synthetic snapshots without parsing them as tasks."""
    run_config = supervisor.load_config() if config is None else config

    def decide(scope: ProjectScope, exclude: Collection[str]) -> admission.Decision:
        excluded = set(exclude)
        skips: list[admission.Skip] = []
        errors: list[admission.TaskError] = []
        checked_projects: set[str] = set()
        while True:
            row = ledger.next_queued(scope=scope, exclude=excluded, config=run_config)
            if row is None:
                break
            task_id, project = str(row["task_id"]), str(row["project"])
            try:
                result = skip(row)
            except Exception as exc:
                errors.append(admission.TaskError(task_id, project, exc))
                scope = scope.without({project})
                continue
            checked_projects.add(project)
            if result is None:
                break
            payload, text = result
            skips.append(admission.Skip("provider", task_id, text, payload))
            excluded.add(task_id)
        return admission.Decision(
            next_task=row, skips=skips, errors=errors, checked_projects=frozenset(checked_projects)
        )

    return decide


def supervise(
    ledger: Ledger, data_dir: Path, harness: Harness, **overrides: Any
) -> tuple[SupervisorResult, list[dict[str, Any]]]:
    instance, notices = make_supervisor(ledger, data_dir, harness, **overrides)
    return instance.run(), notices


def make_supervisor(
    ledger: Ledger, data_dir: Path, harness: Harness, *, batches: bool = False, **overrides: Any
) -> tuple[Supervisor, list[dict[str, Any]]]:
    notices: list[dict[str, Any]] = []
    options: dict[str, Any] = {
        "scope": ProjectScope.of(),
        "max_parallel": 2,
        "watch": False,
        "max_runs": None,
        "poll_s": 30.0,
        "stop_file": data_dir / "worker.stop",
        "as_json": True,
        "spawn": harness.spawn,
        **overrides,
    }
    if batches:
        config = options.setdefault("run_config", configured_test_config())
        options.setdefault("spawn_batch", harness.spawn_batch)
        wall_clock = options.setdefault("wall_clock", harness.clock)
        options.setdefault(
            "decide",
            lambda scope, exclude: admission.decide(
                ledger,
                config,
                scope,
                exclude=exclude,
                batches=True,
                forks=False,
                now=wall_clock(),
                readings={},
                no_caps=options.get("no_caps", False),
            ),
        )
    harness.run_config = options.get("run_config", {})
    skip = options.pop("skip", lambda row: None)
    if "decide" not in options:
        options["decide"] = walk(ledger, skip, config=options.get("run_config"))
    instance = Supervisor(
        ledger=ledger,
        data_dir=data_dir,
        notify=notices.append,
        controller=FakeController(),
        sleep=harness.sleep,
        clock=harness.clock,
        **options,
    )
    return instance, notices


def events(output: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in output.splitlines() if line.startswith("{")]


def queue(ledger: Ledger, project: Path, task: str, priority: str = "normal") -> str:
    return ledger.upsert_task(make_spec(project, task, priority=priority), "")


def queue_batch(
    ledger: Ledger, number: int = 1, *, priority: str = "normal", provider: str = "a"
) -> str:
    job_id = f"batch-{number:08x}"
    snapshot_items(ledger.db_path.parent, job_id, [{"id": "one", "prompt": "Judge this"}], None)
    ledger.create_batch_job(
        {
            "job_id": job_id,
            "priority": PRIORITY_RANK[priority],
            "model": f"{provider}/model",
            "provider": provider,
            "items_total": 1,
            "concurrency": 1,
            "estimate": {},
            "options": {},
        }
    )
    return job_id


class TestLedgerBusy:
    """A ledger held past the busy timeout fails one tick, never the worker."""

    def test_a_busy_status_write_keeps_the_worker(
        self, ledger, data_dir, harness, tmp_path, monkeypatch, capsys
    ):
        queue(ledger, tmp_path / "a", "a1")
        error = busy_error(tmp_path)
        calls = []

        def write_status(*args: Any) -> None:
            calls.append(args)
            raise error

        monkeypatch.setattr(supervisor, "write_status", write_status)

        result, _ = supervise(ledger, data_dir, harness)

        assert [o["status"] for o in result.outcomes] == ["landed"] and len(calls) > 1
        busy = [e["ledger_busy"] for e in events(capsys.readouterr().out) if "ledger_busy" in e]
        assert busy and {b["stage"] for b in busy} == {"status"}

    def test_a_busy_tick_is_tried_again(
        self, ledger, data_dir, harness, tmp_path, monkeypatch, capsys
    ):
        queue(ledger, tmp_path / "a", "a1")
        error = busy_error(tmp_path)
        real = ledger.is_paused
        failures = iter([error, error])

        def is_paused() -> Any:
            failure = next(failures, None)
            if failure is not None:
                raise failure
            return real()

        monkeypatch.setattr(ledger, "is_paused", is_paused)

        result, _ = supervise(ledger, data_dir, harness)

        assert [o["status"] for o in result.outcomes] == ["landed"]
        busy = [e["ledger_busy"] for e in events(capsys.readouterr().out) if "ledger_busy" in e]
        # ``is_paused`` is read by the status write too; each failure costs one attempt.
        assert len(busy) == 2 and "tick" in {b["stage"] for b in busy}

    def test_any_other_ledger_error_still_stops_the_worker(
        self, ledger, data_dir, harness, tmp_path, monkeypatch
    ):
        queue(ledger, tmp_path / "a", "a1")

        def is_paused() -> Any:
            raise sqlite3.OperationalError("no such table: queue_state")

        monkeypatch.setattr(ledger, "is_paused", is_paused)

        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            supervise(ledger, data_dir, harness)


class TestSlots:
    def test_check_slot_counts_against_max_parallel(self, ledger, data_dir, harness, tmp_path):
        queue(ledger, tmp_path / "a", "a1")
        queue(ledger, tmp_path / "b", "b1")
        active = data_dir / "preflight.active.json"

        def spawn(project, output):
            child = harness.spawn(project, output)
            if len(harness.spawned) == 1:
                active.write_text(
                    json.dumps(
                        {
                            "pid": os.getpid(),
                            "process_start_token": process_start_token(os.getpid()),
                            "repo": str(tmp_path / "checking"),
                            "started_at": time.time(),
                        }
                    )
                )
            return child

        def release_check():
            assert len(harness.spawned) == 1
            assert harness.children[0].poll() is None
            active.unlink()

        harness.hooks[2] = release_check
        result, _ = supervise(ledger, data_dir, harness, max_parallel=2, poll_s=2, spawn=spawn)

        first, second = harness.spawned
        assert first["at"] == 0
        assert 2 <= second["at"] < harness.children[0].finish_at
        assert [outcome["status"] for outcome in result.outcomes] == ["landed", "landed"]

    def test_preflight_cap_two_checks_count_against_max_parallel(
        self, ledger, data_dir, harness, tmp_path
    ):
        queue(ledger, tmp_path / "a", "a1")
        queue(ledger, tmp_path / "b", "b1")
        record = {
            "pid": os.getpid(),
            "process_start_token": process_start_token(os.getpid()),
            "repo": str(tmp_path / "checking-one"),
            "started_at": time.time(),
            "task": None,
        }
        active = data_dir / "preflight.active.1.json"
        remaining = data_dir / "preflight.active.2.json"
        active.write_text(json.dumps(record))
        remaining.write_text(json.dumps(dict(record, repo=str(tmp_path / "checking-two"))))

        def release_check():
            assert harness.spawned == []
            active.unlink()

        harness.hooks[1] = release_check
        result, _ = supervise(
            ledger, data_dir, harness, watch=True, max_parallel=2, max_runs=2, poll_s=1
        )

        first, second = harness.spawned
        assert first["at"] > 0
        assert second["at"] >= harness.children[0].finish_at
        assert harness.max_alive == 1 and remaining.is_file()
        assert [outcome["status"] for outcome in result.outcomes] == ["landed", "landed"]

    def test_disjoint_siblings_fill_two_slots(self, ledger, data_dir, harness, tmp_path):
        for id in ("a", "b", "c"):
            spec = make_spec(tmp_path, id, paths=(f"{id}/**",))
            ledger.upsert_task(spec, render_task(spec))
        result, notices = supervise(
            ledger, data_dir, harness, max_parallel=3, run_config={"max_runs_per_project": 2}
        )
        assert [entry["at"] for entry in harness.spawned] == [0, 0, 5]
        assert harness.max_alive == 2
        assert len(result.outcomes) == len(notices) == 3

    def test_fills_slots_with_different_projects_never_two_of_one(
        self, ledger: Ledger, data_dir: Path, harness: Harness, tmp_path: Path
    ):
        a, b, c = (str(tmp_path / name) for name in "abc")
        queue(ledger, Path(a), "a1", "critical")
        queue(ledger, Path(a), "a2")
        queue(ledger, Path(b), "b1")
        queue(ledger, Path(c), "c1")

        result, notices = supervise(ledger, data_dir, harness)

        assert [entry["project"] for entry in harness.spawned] == [a, b, a, c]
        assert harness.max_alive == 2
        assert [o["status"] for o in result.outcomes] == ["landed"] * 4
        assert len(notices) == 4
        assert ledger.list_tasks(status="queued") == []
        assert not result.stopped and result.paused is None

    def test_resumable_runs_go_first(
        self, ledger: Ledger, data_dir: Path, harness: Harness, tmp_path: Path
    ):
        a, b = str(tmp_path / "a"), str(tmp_path / "b")
        back = queue(ledger, Path(a), "back")
        ledger.create_run(run_row("r-a", back, a, status="awaiting_approval"))
        ledger.hand_back("r-a", "implement")
        queue(ledger, Path(b), "b1", "critical")

        result, _ = supervise(ledger, data_dir, harness, max_parallel=1)

        assert harness.spawned[0] == {"project": a, "at": 0.0, "resumed": "r-a"}
        assert harness.spawned[1]["project"] == b
        assert [o["run_id"] for o in result.outcomes][0] == "r-a"

    def test_started_event_names_the_resumed_run(
        self,
        ledger: Ledger,
        data_dir: Path,
        harness: Harness,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        a = str(tmp_path / "a")
        back = queue(ledger, Path(a), "back")
        ledger.create_run(run_row("r-a", back, a, status="failed"))
        ledger.hand_back("r-a", "verify")

        supervise(ledger, data_dir, harness)

        started = [e["started"] for e in events(capsys.readouterr().out) if "started" in e]
        assert [(s["project"], s["run_id"], s["pid"]) for s in started] == [(a, "r-a", 1000)]

    @pytest.mark.parametrize(
        ("scope", "expected"),
        [
            (lambda a, b, c: ProjectScope.of([a, b]), "ab"),
            (lambda a, b, c: ProjectScope.of(None, [a]), "bc"),
        ],
    )
    def test_serves_only_its_scope(
        self,
        ledger: Ledger,
        data_dir: Path,
        harness: Harness,
        tmp_path: Path,
        scope: Callable[..., ProjectScope],
        expected: str,
    ):
        projects = {name: str(tmp_path / name) for name in "abc"}
        for name, project in projects.items():
            queue(ledger, Path(project), f"{name}1")

        supervise(ledger, data_dir, harness, scope=scope(*projects.values()), max_parallel=3)

        assert sorted(entry["project"] for entry in harness.spawned) == [
            projects[name] for name in expected
        ]
        left = {task["project"] for task in ledger.list_tasks(status="queued")}
        assert left == {projects[name] for name in "abc" if name not in expected}

    def test_max_runs_limits_the_children_even_when_watching(
        self, ledger: Ledger, data_dir: Path, harness: Harness, tmp_path: Path
    ):
        queue(ledger, tmp_path / "a", "a1")
        queue(ledger, tmp_path / "b", "b1")

        result, _ = supervise(ledger, data_dir, harness, watch=True, max_runs=1)

        assert len(harness.spawned) == 1 and len(result.outcomes) == 1


def pair_spawn(harness: Harness, experiment_id: int) -> Callable[[str, Path], FakeChild]:
    """Children of an active experiment: one claims a queued task as a pair and runs X;
    another starts Y as a resumable run. Each run locks a topic of its own."""
    ledger = harness.ledger

    def spawn(project: str, output: Path) -> FakeChild:
        config = harness.run_config
        pid = 1000 + len(harness.children)
        state = StateManager(Path(project) / ".helmraiser/state.db")
        entry: dict[str, Any] = {"project": project, "at": harness.now}
        resumable = ledger.next_resumable(project=project, config=config)
        if resumable is not None:
            run_id, task_id = str(resumable["run_id"]), str(resumable["task_id"])
            topic = f"{task_id}/{run_id}"
            assert state.acquire_lock(run_id, topic, pid)
            assert ledger.claim_resumable(run_id, checked=True, config=config)
            entry["resumed"] = run_id
        else:
            row = ledger.next_queued(project=project, config=config)
            assert row is not None, f"nothing to run in {project}"
            task_id, name = str(row["task_id"]), str(row["id"])
            run_id, topic = f"x-{name}", f"{task_id}/x-{name}"
            assert state.acquire_lock(run_id, topic, pid)
            ledger.claim_queued_run(
                run_row(run_id, task_id, project, "starting"),
                snapshot=str(row["snapshot"]),
                config=config,
                pair={
                    "experiment_id": experiment_id,
                    "arm_x": "A",
                    "arm_y": "B",
                    "run": run_row(f"y-{name}", task_id, project),
                    "events": [],
                },
            )
            entry["task_id"] = task_id

        def finish() -> int:
            state.release_lock(run_id, topic)
            ledger.finish_run(run_id, "landed")
            ledger.set_task_status(task_id, "landed", run_id=run_id)
            outcome = {
                "run_id": run_id,
                "task_id": task_id,
                "status": "landed",
                "iterations": 1,
                "cost_usd": 0.25,
                "minutes": 1.0,
            }
            output.write_text(json.dumps(outcome) + "\n")
            return 0

        child = FakeChild(harness, pid, finish, project)
        harness.spawned.append(entry)
        harness.children.append(child)
        harness.max_alive = max(harness.max_alive, len(harness.alive()))
        return child

    return spawn


class TestPairSlots:
    """Both runs of a pair take one ``max_runs_per_project`` slot and one
    ``max_parallel_runs`` slot each."""

    @pytest.fixture
    def experiment(self, ledger: Ledger) -> int:
        return ledger.start_experiment("e", {"A": {}, "B": {}}, quota_brake=0.85)

    def test_second_run_starts_beside_the_first_at_limit_one(
        self, ledger: Ledger, data_dir: Path, harness: Harness, tmp_path: Path, experiment: int
    ):
        first = queue(ledger, tmp_path, "first", "critical")
        queue(ledger, tmp_path, "second")

        result, _ = supervise(
            ledger, data_dir, harness, max_parallel=4, spawn=pair_spawn(harness, experiment)
        )

        project = str(tmp_path)
        assert harness.spawned == [
            {"project": project, "at": 0.0, "task_id": first},
            {"project": project, "at": 0.0, "resumed": "y-first"},
            # The project's other task waits for both runs of the pair.
            {"project": project, "at": 5.0, "task_id": harness.spawned[2]["task_id"]},
            {"project": project, "at": 5.0, "resumed": "y-second"},
        ]
        assert harness.max_alive == 2
        assert sorted(o["run_id"] for o in result.outcomes) == [
            "x-first",
            "x-second",
            "y-first",
            "y-second",
        ]
        assert {t["status"] for t in ledger.list_tasks()} == {"landed"}

    def test_each_run_takes_a_parallel_slot(
        self, ledger: Ledger, data_dir: Path, harness: Harness, tmp_path: Path, experiment: int
    ):
        queue(ledger, tmp_path, "only")

        supervise(ledger, data_dir, harness, max_parallel=1, spawn=pair_spawn(harness, experiment))

        assert [(e["at"], e.get("resumed")) for e in harness.spawned] == [
            (0.0, None),
            (5.0, "y-only"),
        ]
        assert harness.max_alive == 1

    def test_two_pairs_fill_two_project_slots(
        self, ledger: Ledger, data_dir: Path, harness: Harness, tmp_path: Path, experiment: int
    ):
        for id in ("a", "b", "c"):
            spec = make_spec(tmp_path, id, paths=(f"{id}/**",))
            ledger.upsert_task(spec, render_task(spec))

        supervise(
            ledger,
            data_dir,
            harness,
            max_parallel=8,
            run_config={"max_runs_per_project": 2},
            spawn=pair_spawn(harness, experiment),
        )

        assert [entry["at"] for entry in harness.spawned] == [0, 0, 0, 0, 5, 5]
        assert harness.max_alive == 4


class TestIdle:
    @pytest.mark.parametrize("stage", ["implement", "verify"])
    def test_waits_while_held_and_picks_up_a_handed_back_run(
        self, ledger: Ledger, data_dir: Path, harness: Harness, tmp_path: Path, stage: str
    ):
        a = str(tmp_path / "a")
        parked = queue(ledger, Path(a), "parked")
        ledger.set_task_status(parked, "awaiting_approval")
        ledger.create_run(run_row("r1", parked, a, status="awaiting_approval"))
        held = queue(ledger, Path(a), "held")
        # approve (a plan) or retry hands the run back at tick 40; stop at tick 200.
        harness.hooks[40] = lambda: ledger.hand_back("r1", stage)
        harness.hooks[200] = lambda: (data_dir / "worker.stop").write_text("stop\n")

        result, _ = supervise(ledger, data_dir, harness, watch=True)

        assert harness.ticks == 200  # it waited instead of exiting
        first, second = harness.spawned
        assert first["resumed"] == "r1" and 40 <= first["at"] <= 71
        assert second["task_id"] == held
        assert result.stopped and not (data_dir / "worker.stop").exists()

    def test_drain_mode_exits_when_only_held_tasks_remain(
        self, ledger: Ledger, data_dir: Path, harness: Harness, tmp_path: Path
    ):
        a = str(tmp_path / "a")
        parked = queue(ledger, Path(a), "parked")
        ledger.create_run(run_row("r1", parked, a, status="awaiting_approval"))
        queue(ledger, Path(a), "held")

        result, _ = supervise(ledger, data_dir, harness)

        assert harness.spawned == [] and harness.ticks == 0
        assert result.outcomes == []

    def test_paused_queue_starts_nothing_until_resumed(
        self,
        ledger: Ledger,
        data_dir: Path,
        harness: Harness,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        queue(ledger, tmp_path / "a", "a1")
        ledger.pause_queue("quota")
        harness.hooks[100] = ledger.resume_queue
        harness.hooks[200] = lambda: (data_dir / "worker.stop").write_text("stop\n")

        supervise(ledger, data_dir, harness, watch=True)

        assert len(harness.spawned) == 1 and harness.spawned[0]["at"] >= 100
        paused = [e for e in events(capsys.readouterr().out) if "paused" in e]
        assert len(paused) == 1 and paused[0]["paused"]["reason"] == "quota"

    def test_skipped_task_is_reported_once_and_never_started(
        self,
        ledger: Ledger,
        data_dir: Path,
        harness: Harness,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        a1 = queue(ledger, tmp_path / "a", "a1", "critical")
        queue(ledger, tmp_path / "b", "b1")
        harness.hooks[120] = lambda: (data_dir / "worker.stop").write_text("stop\n")

        def skip(row: dict[str, Any]) -> tuple[dict[str, Any], str] | None:
            if row["task_id"] == a1:
                return {"reason": "quota:openai-codex", "until": 1.0}, "openai-codex out of quota"
            return None

        result, _ = supervise(ledger, data_dir, harness, watch=True, skip=skip)

        assert [entry["project"] for entry in harness.spawned] == [str(tmp_path / "b")]
        skipped = [e for e in events(capsys.readouterr().out) if "skipped" in e]
        assert skipped == [{"skipped": a1, "reason": "quota:openai-codex", "until": 1.0}]
        assert result.skipped == {a1}

    def test_a_child_without_a_run_backs_its_project_off(
        self, ledger: Ledger, data_dir: Path, harness: Harness, tmp_path: Path
    ):
        a = str(tmp_path / "a")
        queue(ledger, Path(a), "a1")
        harness.no_run.add(a)
        harness.hooks[400] = lambda: (data_dir / "worker.stop").write_text("stop\n")

        result, _ = supervise(ledger, data_dir, harness, watch=True)

        starts = [entry["at"] for entry in harness.spawned]
        assert len(starts) == 2 and starts[1] - starts[0] >= NO_RUN_BACKOFF_S
        assert result.outcomes == []


class TestReportedDraftSweep:
    def test_watch_closes_only_in_scope_on_periodic_sweep(
        self, ledger, data_dir, harness, tmp_path, monkeypatch, capsys
    ):
        now = 10 * 86_400
        broken, active, excluded = (
            tmp_path / name for name in ("a-broken", "b-active", "c-excluded")
        )
        edited = seed_draft(ledger, broken, None, "edited")
        boundary = seed_draft(ledger, active, None, "boundary")
        out_of_scope = seed_draft(ledger, excluded, None, "outside")
        report_draft(ledger, edited, "Later", now=0)
        report = report_draft(ledger, boundary, "Later", now=now - 2 * 86_400)
        report_draft(ledger, out_of_scope, "Later", now=0)
        unchanged = ledger.get_task(edited)
        path = Path(unchanged["source_path"])
        edited_bytes = path.read_bytes() + b"\nOwner edit\n"
        path.write_bytes(edited_bytes)
        assert ledger.list_runs() == []

        monkeypatch.setattr(supervisor, "WORKTREE_SWEEP_INTERVAL_S", 3)
        publications = []
        write_status = supervisor.write_status

        def publish(db, directory):
            publications.append((harness.now, db.get_task(boundary)["status"]))
            write_status(db, directory)

        monkeypatch.setattr(supervisor, "write_status", publish)

        def before_sweep():
            assert ledger.get_task(boundary)["status"] == "reported"
            assert publications == [(0, "reported")]

        def stop_after_sweep():
            assert ledger.get_task(boundary)["status"] == "dropped"
            assert publications == [(0, "reported"), (3, "dropped")]
            (data_dir / "worker.stop").touch()

        harness.hooks.update({1: before_sweep, 2: before_sweep, 4: stop_after_sweep})
        worker, _ = make_supervisor(
            ledger,
            data_dir,
            harness,
            watch=True,
            poll_s=1,
            scope=ProjectScope.of(exclude=[excluded]),
            run_config={"routing": {"scout": {"reported_close_days": 2}}},
            wall_clock=lambda: now + harness.now,
        )

        assert worker.run().stopped
        assert publications == [(0, "reported"), (3, "dropped"), (4, "dropped")]
        assert ledger.get_task(out_of_scope)["status"] == "reported"
        assert ledger.get_task(edited) == unchanged
        assert path.read_bytes() == edited_bytes
        assert worker.backoff == {} and worker.errors == {}
        assert not harness.children
        output = events(capsys.readouterr().out)
        assert [event for event in output if "closed_reported" in event] == [
            {
                "closed_reported": [
                    {
                        "task_id": boundary,
                        "title": "Task boundary",
                        "reported_at": report["reported_at"],
                        "action": "closed",
                    }
                ]
            }
        ]
        error = {
            "reported_close_error": f"draft file does not match ledger snapshot for {edited}",
            "project": str(broken),
            "task_id": edited,
        }
        assert [event for event in output if "reported_close_error" in event] == [error, error]
        assert output.index(error) < next(
            i for i, event in enumerate(output) if "closed_reported" in event
        )

    def test_non_watch_leaves_stale_report_alone(self, ledger, data_dir, harness, tmp_path):
        task_id = seed_draft(ledger, tmp_path / "project", None)
        report_draft(ledger, task_id, "Later", now=0)
        before = ledger.get_task(task_id)

        supervise(ledger, data_dir, harness, wall_clock=lambda: 31 * 86_400)

        assert ledger.get_task(task_id) == before
        assert Path(before["source_path"]).read_text() == before["snapshot"]

    @pytest.mark.parametrize("fail_at", ["discovery", "status"])
    def test_reported_sweep_failure_does_not_stop_worktree_cleanup(
        self, ledger, data_dir, harness, tmp_path, monkeypatch, capsys, fail_at
    ):
        project = tmp_path / "run-project"
        run_task = queue(ledger, project, "worked")
        ledger.create_run(run_row("r1", run_task, str(project), status="failed"))
        report = seed_draft(ledger, tmp_path / "report-project", None)
        report_draft(ledger, report, "Later", now=0)
        cleaned = []
        monkeypatch.setattr(
            supervisor,
            "clean_worktrees",
            lambda db, **kwargs: cleaned.append(kwargs["project"]) or [],
        )

        def fail(*args, **kwargs):
            raise OSError(f"{fail_at} failed")

        if fail_at == "discovery":
            monkeypatch.setattr(ledger, "list_tasks", fail)
        else:
            monkeypatch.setattr(supervisor, "write_status", fail)
        worker, _ = make_supervisor(
            ledger, data_dir, harness, watch=True, wall_clock=lambda: 31 * 86_400
        )
        worker._sweep_worktrees()

        assert cleaned == [project]
        assert ledger.get_task(report)["status"] == (
            "reported" if fail_at == "discovery" else "dropped"
        )
        (error,) = [
            event for event in events(capsys.readouterr().out) if "reported_close_error" in event
        ]
        assert error["reported_close_error"] == f"{fail_at} failed"


class TestDeadScoutSweep:
    def test_watch_recovers_in_scope_on_first_sweep_and_hourly(
        self, ledger, data_dir, harness, tmp_path, monkeypatch, capsys
    ):
        project, excluded = tmp_path / "included", tmp_path / "excluded"
        now = 10 * 86400 + 12 * 3600
        first, first_report = seed_scout(ledger, data_dir, project, now - 1)
        outside, outside_report = seed_scout(ledger, data_dir, excluded, now - 1)
        make_scout_lock(first_report)
        make_scout_lock(outside_report)
        published = []
        write_status = supervisor.write_status

        def publish(db, directory):
            snapshot = json.loads(write_status(db, directory).read_text(encoding="utf-8"))
            published.append(
                (harness.now, [row["scout_id"] for row in snapshot["scouts"]["running"]])
            )

        monkeypatch.setattr(supervisor, "write_status", publish)
        worker, notices = make_supervisor(
            ledger,
            data_dir,
            harness,
            watch=True,
            wall_clock=lambda: now + harness.now,
            scope=ProjectScope.of(exclude=[excluded]),
        )
        worker.backoff[str(project)] = 7200
        worker._sweep_worktrees()
        assert ledger.get_scout(first)["outcome"] == "failed"
        assert ledger.get_scout(first)["ended_at"] == now
        assert published == [(0, [outside])]

        second, second_report = seed_scout(ledger, data_dir, project, now + 1)
        make_scout_lock(second_report)
        harness.now = 3599
        worker._sweep_worktrees()
        assert ledger.get_scout(second)["outcome"] == "running"
        assert published == [(0, [outside])]

        harness.now = 3600
        worker._sweep_worktrees()
        assert ledger.get_scout(second)["outcome"] == "failed"
        assert ledger.get_scout(second)["ended_at"] == now + 3600
        assert ledger.get_scout(outside)["outcome"] == "running"
        assert published == [(0, [outside]), (3600, [outside])]
        assert worker.backoff == {str(project): 7200} and worker.errors == {} and not notices
        closed_first, closed_second = [
            {"closed_scouts": [{"scout_id": scout_id, "project": str(project), "action": "closed"}]}
            for scout_id in (first, second)
        ]
        assert events(capsys.readouterr().out) == [
            closed_first,
            {
                "project": None,
                "progress_written": [
                    str(data_dir / "reports/overview-1970-01-10.html"),
                    str(data_dir / "reports/index.html"),
                ],
            },
            closed_second,
        ]

    def test_non_watch_does_not_close_dead_scouts(self, ledger, data_dir, harness, tmp_path):
        scout_id, report = seed_scout(ledger, data_dir, tmp_path, 0)
        make_scout_lock(report)
        worker, _ = make_supervisor(ledger, data_dir, harness)

        worker._sweep_worktrees()

        assert ledger.get_scout(scout_id)["outcome"] == "running"
        assert not report.exists()
        assert not (data_dir / "status.json").exists()

    def test_per_scout_error_is_logged_without_publishing(
        self, ledger, data_dir, harness, tmp_path, monkeypatch, capsys
    ):
        scout_id, report = seed_scout(ledger, data_dir, tmp_path, 0)
        lock = report.with_name("scout.lock")
        lock.mkdir(parents=True)
        monkeypatch.setattr(
            supervisor, "write_status", lambda *a: pytest.fail("no scout was closed")
        )
        worker, notices = make_supervisor(
            ledger, data_dir, harness, watch=True, wall_clock=lambda: 86400.0
        )

        worker._sweep_worktrees()

        assert ledger.get_scout(scout_id)["outcome"] == "running"
        assert worker.backoff == {} and worker.errors == {} and not notices
        error, overview = events(capsys.readouterr().out)
        assert overview == {
            "project": None,
            "progress_written": [
                str(data_dir / "reports/overview-1970-01-01.html"),
                str(data_dir / "reports/index.html"),
            ],
        }
        assert error["scout_id"] == scout_id
        assert error["project"] == str(tmp_path)
        assert str(lock) in error["scout_recovery_error"]

    @pytest.mark.parametrize("fail_at", ["discovery", "status"])
    def test_recovery_failure_does_not_stop_worktree_cleanup(
        self, ledger, data_dir, harness, tmp_path, monkeypatch, capsys, fail_at
    ):
        project = tmp_path / "run-project"
        task = queue(ledger, project, "worked")
        ledger.create_run(run_row("r1", task, str(project), status="failed"))
        scout_id, report = seed_scout(ledger, data_dir, project, 0)
        make_scout_lock(report)
        cleaned = []
        monkeypatch.setattr(
            supervisor,
            "clean_worktrees",
            lambda db, **kwargs: cleaned.append(kwargs["project"]) or [],
        )

        def fail(*args):
            raise OSError(f"{fail_at} failed")

        if fail_at == "discovery":
            monkeypatch.setattr(ledger, "list_running_scouts", fail)
        else:
            monkeypatch.setattr(supervisor, "write_status", fail)
        worker, _ = make_supervisor(ledger, data_dir, harness, watch=True)
        worker._sweep_worktrees()

        assert cleaned == [project]
        assert ledger.get_scout(scout_id)["outcome"] == (
            "running" if fail_at == "discovery" else "failed"
        )
        error = {"scout_recovery_error": f"{fail_at} failed"}
        if fail_at == "status":
            error["stage"] = "status"
        assert [e for e in events(capsys.readouterr().out) if "scout_recovery_error" in e] == [
            error
        ]

    @pytest.mark.parametrize("stop_at", ["reread", "status"])
    def test_worker_termination_escapes(
        self, ledger, data_dir, harness, tmp_path, monkeypatch, capsys, stop_at
    ):
        scout_id, report = seed_scout(ledger, data_dir, tmp_path, 0)
        lock = make_scout_lock(report)
        termination = commands.WorkerTerminated(f"terminated during {stop_at}")

        def terminate(*args):
            raise termination

        target = (ledger, "get_scout") if stop_at == "reread" else (supervisor, "write_status")
        with monkeypatch.context() as patch:
            patch.setattr(*target, terminate)
            worker, _ = make_supervisor(ledger, data_dir, harness, watch=True)
            with pytest.raises(commands.WorkerTerminated) as caught:
                worker._sweep_worktrees()

        assert caught.value is termination
        assert "scout_recovery_error" not in capsys.readouterr().out
        assert ledger.get_scout(scout_id)["outcome"] == (
            "running" if stop_at == "reread" else "failed"
        )
        with lock.open("r+b") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_sigterm_during_queued_task_parse_unwinds_real_status_write(
        self, ledger, data_dir, harness, tmp_project, monkeypatch, capsys
    ):
        spec = make_spec(tmp_project, "terminate-during-status")
        ledger.upsert_task(spec, render_task(spec))
        scout_id, report = seed_scout(ledger, data_dir, tmp_project, 0)
        make_scout_lock(report)
        worker, _ = make_supervisor(ledger, data_dir, harness, watch=True)
        termination = commands.WorkerTerminated("terminated while building status")
        real_load = markdown.yaml.load
        sent = False

        def terminate(signum, frame):
            raise termination

        def load(snapshot, *args, **kwargs):
            nonlocal sent
            if not sent and "id: terminate-during-status\n" in snapshot:
                sent = True
                signal.raise_signal(signal.SIGTERM)
            return real_load(snapshot, *args, **kwargs)

        monkeypatch.setattr(markdown.yaml, "load", load)
        previous = signal.signal(signal.SIGTERM, terminate)
        try:
            with pytest.raises(commands.WorkerTerminated) as caught:
                worker._sweep_worktrees()
            assert caught.value is termination
            assert signal.getsignal(signal.SIGTERM) is terminate
        finally:
            signal.signal(signal.SIGTERM, previous)

        assert ledger.get_scout(scout_id)["outcome"] == "failed"
        assert worker.last_progress_date is None
        assert not (data_dir / "status.json").exists()
        assert "scout_recovery_error" not in capsys.readouterr().out


class TestProgressReportSweep:
    def test_watch_uses_hourly_gate_and_attempts_once_per_utc_date(
        self, ledger, data_dir, harness, tmp_path, monkeypatch, capsys
    ):
        project = str(tmp_path / "included")
        excluded = str(tmp_path / "excluded")
        wall = 10 * 86400 + 12 * 3600
        calls = []
        call_order = []
        caches = []
        written = [str(data_dir / "reports" / "daily.html")]
        overview_paths = [
            str(data_dir / "reports" / name) for name in ("overview.html", "index.html")
        ]

        def write(db, directory, *, now, scope, projects, structure_cache):
            assert db is ledger and directory == data_dir
            assert scope(project) and not scope(excluded)
            assert projects is None
            assert structure_cache == {}
            caches.append(structure_cache)
            calls.append(now)
            call_order.append(("project", now, scope))
            if len(calls) == 1:
                return [
                    {
                        "project": project,
                        "written": written,
                        "skipped": [],
                        "error": "weekly failed",
                    }
                ]
            return [{"project": project, "written": [], "skipped": written, "error": None}]

        def write_overview(db, directory, *, now, scope, projects, structure_cache):
            assert db is ledger and directory == data_dir
            assert scope(project) and not scope(excluded)
            assert projects == [project]
            assert structure_cache is caches[-1]
            assert call_order[-1] == ("project", now, scope)
            call_order.append(("overview", now, scope))
            if len(calls) == 1:
                return {"project": None, "written": overview_paths, "skipped": [], "error": None}
            return {"project": None, "written": [], "skipped": overview_paths, "error": None}

        monkeypatch.setattr(progress_write, "write_progress_reports", write)
        monkeypatch.setattr(progress_write, "write_progress_overview", write_overview)
        worker, _ = make_supervisor(
            ledger,
            data_dir,
            harness,
            watch=True,
            scope=ProjectScope.of([project, excluded], [excluded]),
            wall_clock=lambda: wall,
        )
        # Admission backoff does not narrow report scope.
        worker.backoff[project] = 100.0
        worker._sweep_worktrees()
        assert calls == [wall]
        harness.now = 3600
        worker._sweep_worktrees()
        assert calls == [wall]

        yesterday = wall
        wall = 11 * 86400
        harness.now = 7199
        worker._sweep_worktrees()
        assert calls == [yesterday]
        harness.now = 7200
        worker._sweep_worktrees()
        assert calls == [yesterday, wall]
        assert len(caches) == 2 and caches[0] is not caches[1]
        assert [(kind, now) for kind, now, _ in call_order] == [
            ("project", yesterday),
            ("overview", yesterday),
            ("project", wall),
            ("overview", wall),
        ]
        assert worker.backoff == {project: 100.0} and worker.errors == {}
        assert events(capsys.readouterr().out) == [
            {"progress_written": written, "project": project},
            {"progress_write_error": "weekly failed", "project": project},
            {"progress_written": overview_paths, "project": None},
        ]

    def test_non_watch_does_not_write(self, ledger, data_dir, harness, monkeypatch):
        def write(*args, **kwargs):
            pytest.fail("a non-watching worker must not write progress reports")

        monkeypatch.setattr(progress_write, "write_progress_reports", write)
        monkeypatch.setattr(progress_write, "write_progress_overview", write)
        worker, _ = make_supervisor(ledger, data_dir, harness)
        worker._sweep_worktrees()
        assert worker.last_progress_date is None

    def test_discovery_error_does_not_stop_cleanup_or_retry_that_day(
        self, ledger, data_dir, harness, tmp_path, monkeypatch, capsys
    ):
        project = tmp_path / "run-project"
        task = queue(ledger, project, "worked")
        with ledger._write() as conn:
            conn.execute("UPDATE tasks SET updated_at = 0 WHERE task_id = ?", (task,))
        ledger.create_run(run_row("r1", task, str(project), status="failed"))
        cleaned = []
        calls = []
        monkeypatch.setattr(
            supervisor,
            "clean_worktrees",
            lambda db, **kwargs: cleaned.append(kwargs["project"]) or [],
        )

        def write(*args, now, structure_cache, **kwargs):
            calls.append((now, structure_cache))
            raise sqlite3.OperationalError("project discovery failed")

        overview_calls = []
        real_overview = progress_write.write_progress_overview

        def write_overview(*args, now, projects, structure_cache, **kwargs):
            assert projects is None  # No project result list to reuse after the exception.
            assert structure_cache is calls[-1][1]
            overview_calls.append(now)
            return real_overview(
                *args, now=now, projects=projects, structure_cache=structure_cache, **kwargs
            )

        monkeypatch.setattr(progress_write, "write_progress_reports", write)
        monkeypatch.setattr(progress_write, "write_progress_overview", write_overview)
        worker, _ = make_supervisor(ledger, data_dir, harness, watch=True, wall_clock=lambda: 0.0)
        worker._sweep_worktrees()
        harness.now += 3600
        worker._sweep_worktrees()

        assert calls == [(0.0, {})]
        assert overview_calls == [0.0]
        assert cleaned == [project, project]
        dated = data_dir / "reports/overview-1969-12-31.html"
        index = data_dir / "reports/index.html"
        assert events(capsys.readouterr().out) == [
            {"progress_write_error": "project discovery failed"},
            {"progress_written": [str(dated), str(index)], "project": None},
        ]
        assert (
            f"Data unavailable: cannot use the primary Git checkout for {project}"
            in index.read_text()
        )

    @pytest.mark.parametrize("fail_overview", [False, True])
    def test_sweep_publishes_files_and_keeps_project_results_on_overview_error(
        self, ledger, data_dir, harness, tmp_project, monkeypatch, capsys, fail_overview
    ):
        task = queue(ledger, tmp_project, "work")
        now = datetime(2026, 12, 28, 12, tzinfo=UTC).timestamp()  # Monday
        with ledger._write() as conn:
            conn.execute("UPDATE tasks SET updated_at = ? WHERE task_id = ?", (now, task))
        _commit_at(tmp_project, "Work in both completed windows", now - 86400, amend=True)
        worker, _ = make_supervisor(ledger, data_dir, harness, watch=True, wall_clock=lambda: now)

        def fail(*args, **kwargs):
            raise RuntimeError("could not publish overview")

        if fail_overview:
            monkeypatch.setattr(progress_write, "write_progress_overview", fail)
        worker._sweep_worktrees()

        project_event, overview_event = events(capsys.readouterr().out)
        assert project_event["project"] == str(tmp_project)
        daily, weekly = map(Path, project_event["progress_written"])
        assert daily.is_file() and weekly.is_file()
        reports = data_dir / "reports"
        day = datetime.fromtimestamp(now, UTC).date() - timedelta(days=1)
        dated, index = reports / f"overview-{day}.html", reports / "index.html"
        if fail_overview:
            assert overview_event == {
                "project": None,
                "progress_write_error": "could not publish overview",
            }
            assert not dated.exists() and not index.exists()
        else:
            assert overview_event == {"project": None, "progress_written": [str(dated), str(index)]}
            assert dated.read_bytes() == index.read_bytes()
            assert f'href="{daily.relative_to(reports)}"' in index.read_text()

    @pytest.mark.parametrize("writer", ["write_progress_reports", "write_progress_overview"])
    def test_worker_termination_escapes(
        self, ledger, data_dir, harness, monkeypatch, capsys, writer
    ):
        def write(*args, **kwargs):
            raise commands.WorkerTerminated("stopping")

        monkeypatch.setattr(progress_write, writer, write)
        worker, _ = make_supervisor(ledger, data_dir, harness, watch=True)
        with pytest.raises(commands.WorkerTerminated, match="stopping"):
            worker._sweep_worktrees()
        assert "progress_write_error" not in capsys.readouterr().out

    def test_sigterm_during_yaml_load_unwinds_real_progress_sweep(
        self, ledger, data_dir, harness, tmp_project, monkeypatch, capsys
    ):
        seed_draft(ledger, tmp_project, None, "terminate-during-parse")
        worker, _ = make_supervisor(ledger, data_dir, harness, watch=True)
        termination = commands.WorkerTerminated("terminated while loading YAML")

        def terminate(signum, frame):
            raise termination

        real_load = markdown.yaml.load

        def load(snapshot, *args, **kwargs):
            if "id: terminate-during-parse\n" in snapshot:
                handler = signal.getsignal(signal.SIGTERM)
                assert callable(handler)
                handler(signal.SIGTERM, None)  # Simulate delivery from inside YAML loading.
            return real_load(snapshot, *args, **kwargs)

        monkeypatch.setattr(markdown.yaml, "load", load)
        previous = signal.signal(signal.SIGTERM, terminate)
        try:
            with pytest.raises(commands.WorkerTerminated) as exc:
                worker._sweep_worktrees()
            assert exc.value is termination
            assert signal.getsignal(signal.SIGTERM) is terminate
        finally:
            signal.signal(signal.SIGTERM, previous)
        assert not ledger._get_conn().in_transaction
        assert not (data_dir / "reports").exists()
        assert "progress_write_error" not in capsys.readouterr().out

    def test_sigterm_during_overview_publication_cleans_temp_file(
        self, ledger, data_dir, harness, monkeypatch, capsys
    ):
        worker, _ = make_supervisor(
            ledger, data_dir, harness, watch=True, wall_clock=lambda: 86400.0
        )
        termination = commands.WorkerTerminated("terminated while publishing index")
        reports = data_dir / "reports"
        index = reports / "index.html"
        dated = reports / "overview-1970-01-01.html"
        staged = []
        real_replace = Path.replace

        def terminate(signum, frame):
            raise termination

        def replace(src, dest):
            if dest == index:
                staged.append(src)
                assert src.is_file() and src.parent == reports and dated.is_file()
                handler = signal.getsignal(signal.SIGTERM)
                assert callable(handler) and handler is not terminate
                handler(signal.SIGTERM, None)
            return real_replace(src, dest)

        monkeypatch.setattr(Path, "replace", replace)
        previous = signal.signal(signal.SIGTERM, terminate)
        try:
            with pytest.raises(commands.WorkerTerminated) as caught:
                worker._sweep_worktrees()
            assert caught.value is termination
            assert signal.getsignal(signal.SIGTERM) is terminate
        finally:
            signal.signal(signal.SIGTERM, previous)
        assert len(staged) == 1 and not staged[0].exists()
        assert list(reports.iterdir()) == [dated]
        fd = os.open(reports, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        assert "progress_write_error" not in capsys.readouterr().out


@pytest.fixture
def report_writes(monkeypatch):
    calls = []

    def projects(*args, now, **kwargs):
        calls.append(("projects", now))
        return []

    def overview(*args, now, **kwargs):
        calls.append(("overview", now))
        return {"project": None, "written": [], "skipped": [], "error": None}

    monkeypatch.setattr(progress_write, "write_progress_reports", projects)
    monkeypatch.setattr(progress_write, "write_progress_overview", overview)
    return calls


def note_events(output):
    return [
        event for event in events(output) if any(k.startswith("structure_notes_") for k in event)
    ]


class TestProgressWithStructureNotes:
    def test_pages_keep_sweep_projects_when_dispatch_updates_the_only_task(
        self, ledger, data_dir, harness, tmp_project, tmp_path, monkeypatch
    ):
        _commit_at(tmp_project, "Yesterday's work", START + 10, amend=True)
        task = _task(ledger, tmp_project, "next", status="queued", queued_at=NOW - 1)
        excluded = tmp_path / "excluded"
        _task(ledger, excluded, "excluded")
        monkeypatch.setattr(time, "time", lambda: NOW + 1)
        worker, _ = make_supervisor(
            ledger,
            data_dir,
            harness,
            watch=True,
            scope=ProjectScope.of(exclude=[excluded]),
            wall_clock=lambda: NOW,
            spawn_structure_notes=harness.spawn_structure_notes,
        )

        def finish_notes():
            (child,) = harness.note_passes
            assert ledger.get_task(task)["status"] == "running"
            assert ledger.get_task(task)["updated_at"] > NOW
            child.code = 0

        harness.hooks[1] = finish_notes
        harness.hooks[2] = lambda: worker.stop_file.touch()
        worker.run()

        reports = data_dir / "reports"
        overview = (reports / "index.html").read_text()
        assert f'<strong title="{tmp_project}">' in overview
        assert str(excluded) not in overview
        yesterday = datetime.fromtimestamp(START, UTC).date()
        daily = daily_progress_path(reports, str(tmp_project), yesterday)
        assert daily.is_file()
        assert f'href="{daily.relative_to(reports)}"' in overview

    def test_waits_for_note_without_using_slots_or_blocking_projects(
        self, ledger, data_dir, harness, tmp_project, tmp_path, capsys
    ):
        base = _commit_map(tmp_project, PART, {"src/pkg/a.py": "pass\n"})
        _put(tmp_project, "pyproject.toml", '[project]\ndependencies = ["tiny-dep"]\n')
        tip = _commit_at(tmp_project, "Add a dependency", START + 10)
        _seed_run(
            ledger,
            tmp_project,
            "noted",
            _task(ledger, tmp_project, "Noted landing"),
            base_commit=base,
            head_commit=tip,
            ended_at=START + 11,
        )
        projects = {str(tmp_project), str(tmp_path / "other")}
        for project in projects:
            queue(ledger, Path(project), "next")
        worker, _ = make_supervisor(
            ledger,
            data_dir,
            harness,
            watch=True,
            wall_clock=lambda: NOW,
            spawn_structure_notes=harness.spawn_structure_notes,
        )
        reports = data_dir / "reports"

        def finish():
            assert not reports.exists()
            _append_event_at(
                ledger, "noted", NOW, "structure_note", outcome="succeeded", note=SAMPLE
            )
            child.output.write_text(
                json.dumps({"notes": [{"outcome": "succeeded", "note": SAMPLE}]})
            )
            return 0

        def before_completion():
            nonlocal child
            assert not reports.exists()
            (child,) = harness.note_passes
            assert child.code is None
            assert {c.project for c in worker.children} == projects
            assert all(c.process is not child for c in worker.children)
            child.finish = finish
            child.finish_at = 2.0

        def after_completion():
            # This is before the next admission check or ordinary child completion.
            assert harness.now == 3.0 and len(harness.alive()) == harness.max_alive == 2
            assert child.code == 0 and not child.output.parent.exists()
            assert len(list(reports.glob("overview-*.html"))) == 1

        child: FakeNotePass
        harness.hooks[1] = before_completion
        harness.hooks[3] = after_completion
        harness.hooks[6] = lambda: worker.stop_file.touch()
        worker.run()

        output = capsys.readouterr().out
        assert note_events(output) == [
            {"structure_notes_started": {"pid": child.pid}},
            {
                "structure_notes_finished": {
                    "pid": child.pid,
                    "exit_code": 0,
                    "written": 1,
                    "failed": 0,
                    "skipped": 0,
                    "errors": [],
                }
            },
        ]
        overview = (reports / "index.html").read_text()
        (daily,) = [
            Path(path).read_text()
            for event in events(output)
            if event.get("project") == str(tmp_project)
            for path in event.get("progress_written", [])
            if Path(path).name == "daily-2026-12-24.html"
        ]
        for page in (daily, overview):
            assert f'<p class="structure-note-title">{escape(SAMPLE["title"])}</p>' in page
            assert f'<p class="structure-note-text">{escape(SAMPLE["text"])}</p>' in page
        assert SAMPLE["title"] not in output and SAMPLE["text"] not in output

    @pytest.mark.parametrize(
        "stdout, counts, errors",
        [
            (
                json.dumps(
                    {
                        "notes": [
                            {"outcome": "succeeded", "note": SAMPLE},
                            {"outcome": "failed", "error": "failed attempt"},
                            {"error": "preparation failed"},
                            {"outcome": "skipped", "reason": "held"},
                            {"outcome": ["malformed"]},
                        ]
                    }
                ).encode(),
                (1, 2, 1),
                [
                    "failed attempt",
                    "preparation failed",
                    "invalid outcome in structure-note result 5",
                ],
            ),
            (b'{"error": "lock timed out"}', (0, 0, 0), ["lock timed out"]),
            (b"\xff", (0, 0, 0), ["structure-note output is not valid UTF-8 JSON"]),
            (b"not json", (0, 0, 0), ["structure-note output is not valid UTF-8 JSON"]),
            (b"[]", (0, 0, 0), ["structure-note output is not a JSON object"]),
        ],
    )
    def test_exit_errors_still_publish_once(
        self, ledger, data_dir, harness, report_writes, capsys, stdout, counts, errors
    ):
        worker, _ = make_supervisor(
            ledger,
            data_dir,
            harness,
            watch=True,
            wall_clock=lambda: NOW,
            spawn_structure_notes=harness.spawn_structure_notes,
        )
        worker._sweep_worktrees()
        assert report_writes == []
        (child,) = harness.note_passes
        child.output.write_bytes(stdout)
        child.code = 1
        worker._poll_structure_notes()
        harness.now = 3600.0
        worker._sweep_worktrees()
        worker._poll_structure_notes()

        assert report_writes == [("projects", NOW), ("overview", NOW)]
        assert harness.note_passes == [child] and not child.output.parent.exists()
        output = capsys.readouterr().out
        assert note_events(output) == [
            {"structure_notes_started": {"pid": child.pid}},
            {
                "structure_notes_finished": {
                    "pid": child.pid,
                    "exit_code": 1,
                    "written": counts[0],
                    "failed": counts[1],
                    "skipped": counts[2],
                    "errors": errors,
                }
            },
        ]
        assert SAMPLE["title"] not in output and SAMPLE["text"] not in output

    def test_failed_spawn_removes_partial_output_and_publishes_once(
        self, ledger, data_dir, harness, report_writes, capsys
    ):
        outputs = []

        def fail(output):
            outputs.append(output)
            output.write_text("partial output")
            raise OSError("cannot spawn child")

        worker, _ = make_supervisor(
            ledger,
            data_dir,
            harness,
            watch=True,
            wall_clock=lambda: NOW,
            spawn_structure_notes=fail,
        )
        worker._sweep_worktrees()
        assert report_writes == [("projects", NOW), ("overview", NOW)]
        harness.now = 3600.0
        worker._sweep_worktrees()
        worker._poll_structure_notes()

        (output,) = outputs
        assert not output.parent.exists()
        assert report_writes == [("projects", NOW), ("overview", NOW)]
        assert note_events(capsys.readouterr().out) == [
            {"structure_notes_start_error": "cannot spawn child"}
        ]

    def test_timeout_keeps_polling_without_signalling_or_starting_again(
        self, ledger, data_dir, harness, report_writes, capsys
    ):
        worker, _ = make_supervisor(
            ledger,
            data_dir,
            harness,
            watch=True,
            wall_clock=lambda: NOW,
            spawn_structure_notes=harness.spawn_structure_notes,
        )
        worker._sweep_worktrees()
        (child,) = harness.note_passes
        child.poll_error = OSError("poll hiccup")
        harness.now = 1199.0
        worker._poll_structure_notes()
        assert report_writes == []
        harness.now = 1200.0
        worker._poll_structure_notes()
        assert report_writes == [("projects", NOW), ("overview", NOW)]
        assert child.code is None and child.calls == [] and child.output.is_file()

        harness.now = 3600.0
        worker._sweep_worktrees()
        assert harness.note_passes == [child]
        child.poll_error = None
        child.code = 0
        worker._poll_structure_notes()
        assert not child.output.parent.exists() and child.calls == []
        assert report_writes == [("projects", NOW), ("overview", NOW)]
        started, finished = note_events(capsys.readouterr().out)
        assert started == {"structure_notes_started": {"pid": child.pid}}
        assert finished["structure_notes_finished"]["errors"] == ["poll failed: poll hiccup"]

    def test_crossing_midnight_keeps_original_timestamp(
        self, ledger, data_dir, harness, report_writes
    ):
        midnight = (int(NOW) // 86400 + 1) * 86400
        before = midnight - 60
        worker, _ = make_supervisor(
            ledger,
            data_dir,
            harness,
            watch=True,
            wall_clock=lambda: before + harness.now,
            spawn_structure_notes=harness.spawn_structure_notes,
        )
        worker._sweep_worktrees()
        (first,) = harness.note_passes
        harness.now = 90.0
        first.code = 0
        worker._poll_structure_notes()
        assert report_writes == [("projects", before), ("overview", before)]
        harness.now = 3600.0
        worker._sweep_worktrees()
        _, second = harness.note_passes
        second.code = 0
        worker._poll_structure_notes()
        assert report_writes == [
            ("projects", before),
            ("overview", before),
            ("projects", before + 3600),
            ("overview", before + 3600),
        ]

    @pytest.mark.parametrize("next_pass", ["start", "paused", "deadline"])
    def test_new_date_waits_for_old_pass_up_to_its_own_deadline(
        self, ledger, data_dir, harness, report_writes, monkeypatch, next_pass
    ):
        midnight = (int(NOW) // 86400 + 1) * 86400
        before = midnight - 60
        worker, _ = make_supervisor(
            ledger,
            data_dir,
            harness,
            watch=True,
            wall_clock=lambda: before + harness.now,
            spawn_structure_notes=harness.spawn_structure_notes,
        )
        worker._sweep_worktrees()
        (first,) = harness.note_passes
        harness.now = 1200.0
        worker._poll_structure_notes()
        harness.now = 3600.0
        worker._sweep_worktrees()
        assert harness.note_passes == [first]
        assert report_writes == [("projects", before), ("overview", before)]

        if next_pass == "start":
            harness.now = 4500.0
            first.code = 0
            worker._poll_structure_notes()
            _, second = harness.note_passes
            assert not first.output.parent.exists() and second.output.exists()
            assert report_writes == [("projects", before), ("overview", before)]
        elif next_pass == "paused":
            ledger.pause_queue("quota")
            first.code = 0
            worker._poll_structure_notes()
            assert harness.note_passes == [first] and not first.output.parent.exists()
        else:
            monkeypatch.setattr(
                ledger, "is_paused", lambda: pytest.fail("deadline precedes pause query")
            )
            harness.now = 4799.0
            worker._poll_structure_notes()
            assert report_writes == [("projects", before), ("overview", before)]

        harness.now = 4800.0
        worker._poll_structure_notes()
        expected = [
            ("projects", before),
            ("overview", before),
            ("projects", before + 3600),
            ("overview", before + 3600),
        ]
        assert report_writes == expected
        late = harness.note_passes[-1]
        if next_pass != "paused":
            assert late.code is None and late.calls == [] and late.output.is_file()
            late.code = 0
            worker._poll_structure_notes()
        assert not late.output.parent.exists() and report_writes == expected

    def test_pause_prevents_start_but_does_not_prevent_publication(
        self, ledger, data_dir, harness, report_writes
    ):
        worker, _ = make_supervisor(
            ledger,
            data_dir,
            harness,
            watch=True,
            poll_s=1,
            wall_clock=lambda: NOW,
            spawn_structure_notes=harness.spawn_structure_notes,
        )
        ledger.pause_queue("quota")

        def unpause():
            assert harness.note_passes == [] and report_writes == []
            ledger.resume_queue()

        def pause_and_finish():
            (child,) = harness.note_passes
            assert report_writes == []
            ledger.pause_queue("quota again")
            child.code = 0

        harness.hooks[1] = unpause
        harness.hooks[2] = pause_and_finish
        harness.hooks[3] = lambda: worker.stop_file.touch()
        result = worker.run()
        assert result.stopped and result.paused["reason"] == "quota again"
        assert len(harness.note_passes) == 1
        assert report_writes == [("projects", NOW), ("overview", NOW)]

    def test_non_watch_does_not_start_a_pass(self, ledger, data_dir, harness, report_writes):
        result, _ = supervise(
            ledger, data_dir, harness, spawn_structure_notes=harness.spawn_structure_notes
        )
        assert not result.stopped and harness.note_passes == [] and report_writes == []


class TestScoutSupervisor:
    def config(self, *projects: Path) -> dict[str, Any]:
        config = configured_test_config()
        config["routing"]["scout"].update(
            enabled=True,
            focus_projects=[str(project) for project in projects],
            paused_projects=[],
        )
        return config

    def test_scout_fallback_automatic_start_with_held_primary(
        self, ledger, data_dir, harness, tmp_project, monkeypatch, fake_pi
    ):
        config = self.config(tmp_project)
        fallback = "opencode-go/scout-backup:medium"
        config["routing"]["scout"]["fallback"] = fallback
        config["subscriptions"] = {
            name: {"live": False} for name in ("openai-codex", "opencode-go")
        }
        start = time.time()
        ledger.hold_provider("openai-codex", start + 3600, "quota")
        monkeypatch.setattr(
            spend,
            "live_for",
            lambda ledger, config, now, *, refresh: {
                name: {"week": {"fraction": 0.10, "resets_at": now + spend.WEEK_SECONDS / 2}}
                for name in config["subscriptions"]
            },
        )
        monkeypatch.setattr(scout_commands, "load_config", lambda: config)
        monkeypatch.setattr(
            scout_commands,
            "get_scout_adapter",
            lambda *args: PiJsonAdapter(pi_bin=str(fake_pi.bin)),
        )
        fake_pi.write_script({"sessions": {"*-scout": {"text": "[]"}}})

        def spawn_scout(project, output, scout_id, request_id, lens):
            argv = commands._scout_child_argv(
                project, data_dir=data_dir, scout_id=scout_id, request_id=request_id, lens=lens
            )

            def finish():
                result = runner.invoke(app, argv[3:], catch_exceptions=False)
                output.write_text(result.output, encoding="utf-8")
                return result.exit_code

            child = FakeChild(harness, 1000 + len(harness.children), finish, project)
            harness.children.append(child)
            return child

        stop_file = data_dir / "worker.stop"
        harness.hooks[6] = lambda: stop_file.write_text("stop\n")
        supervise(
            ledger,
            data_dir,
            harness,
            watch=True,
            poll_s=1,
            scout_config=config,
            spawn_scout=spawn_scout,
            wall_clock=lambda: start + harness.clock(),
        )

        (child,) = harness.children
        assert child.code == 0
        (row,) = ledger.list_scouts()
        assert (row["project"], row["outcome"], row["request_id"], row["model"]) == (
            str(tmp_project),
            "succeeded",
            None,
            fallback,
        )
        (call,) = fake_pi.calls()
        assert call["argv"][call["argv"].index("--model") + 1] == fallback

    def test_scout_uses_spare_slot_and_emits_events_and_notice(
        self,
        ledger: Ledger,
        data_dir: Path,
        harness: Harness,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ):
        run_project, scout_project = tmp_path / "run", tmp_path / "scout"
        queue(ledger, run_project, "task")
        harness.scout_drafts[str(scout_project)] = 2
        harness.hooks[2] = lambda: (data_dir / "worker.stop").write_text("stop\n")
        monkeypatch.setattr(supervisor, "scout_gate", lambda *args, **kwargs: None)
        alerts: list[str] = []

        result, _ = supervise(
            ledger,
            data_dir,
            harness,
            watch=True,
            scout_config=self.config(scout_project),
            spawn_scout=harness.spawn_scout,
            alert=alerts.append,
        )

        assert harness.spawned[0]["project"] == str(run_project)
        assert harness.scout_spawned[0]["project"] == str(scout_project)
        assert harness.max_alive == 2 and len(result.outcomes) == 1
        assert alerts == ["2 drafts for scout — helmraiser drafts"]
        lines = events(capsys.readouterr().out)
        assert len([line for line in lines if "scout_started" in line]) == 1
        finished = [line["scout_finished"] for line in lines if "scout_finished" in line]
        assert len(finished) == 1 and finished[0]["drafts"] == 2
        assert ledger.get_scout(harness.scout_spawned[0]["scout_id"])["outcome"] == "succeeded"

    def test_scout_is_watch_only(
        self,
        ledger: Ledger,
        data_dir: Path,
        harness: Harness,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setattr(supervisor, "scout_gate", lambda *args, **kwargs: None)
        supervise(
            ledger,
            data_dir,
            harness,
            watch=False,
            scout_config=self.config(tmp_path / "scout"),
            spawn_scout=harness.spawn_scout,
        )
        assert harness.scout_spawned == []

    def test_queue_pause_stops_scouts_until_resumed(
        self,
        ledger: Ledger,
        data_dir: Path,
        harness: Harness,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        project = tmp_path / "scout"
        ledger.pause_queue("production tunnel")
        harness.hooks[2] = ledger.resume_queue
        harness.hooks[4] = lambda: (data_dir / "worker.stop").write_text("stop\n")
        monkeypatch.setattr(supervisor, "scout_gate", lambda *args, **kwargs: None)

        supervise(
            ledger,
            data_dir,
            harness,
            watch=True,
            poll_s=1.0,
            scout_config=self.config(project),
            spawn_scout=harness.spawn_scout,
        )

        assert len(harness.scout_spawned) == 1
        assert harness.scout_spawned[0]["at"] >= 2

    def test_failed_scout_backs_off_its_project_then_retries_while_others_continue(
        self,
        ledger: Ledger,
        data_dir: Path,
        harness: Harness,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        bad, good = tmp_path / "bad", tmp_path / "good"
        harness.scout_fail.add(str(bad))
        harness.hooks[290] = lambda: harness.scout_fail.remove(str(bad))
        harness.hooks[340] = lambda: (data_dir / "worker.stop").write_text("stop\n")

        refresh_flags: list[bool] = []

        def gate(
            repo: Path,
            ledger: Ledger,
            config: dict[str, Any],
            now: float,
            *,
            refresh: bool,
            lens: str,
            automatic: bool,
        ) -> None:
            assert lens == "state" and automatic
            refresh_flags.append(refresh)
            if any(row["outcome"] == "succeeded" for row in ledger.list_scouts(str(repo))):
                raise supervisor.ScoutError("already succeeded")

        monkeypatch.setattr(supervisor, "scout_gate", gate)
        alerts: list[str] = []

        result, _ = supervise(
            ledger,
            data_dir,
            harness,
            watch=True,
            max_parallel=1,
            poll_s=10.0,
            scout_config=self.config(bad, good),
            spawn_scout=harness.spawn_scout,
            alert=alerts.append,
        )

        bad_starts = [
            entry["at"] for entry in harness.scout_spawned if entry["project"] == str(bad)
        ]
        assert len(bad_starts) == 2
        assert bad_starts[1] - bad_starts[0] >= PROJECT_ERROR_BACKOFF_S
        assert any(entry["project"] == str(good) for entry in harness.scout_spawned)
        assert result.stopped and result.outcomes == []
        assert ledger.get_scout(harness.scout_spawned[0]["scout_id"])["outcome"] == "failed"
        assert ledger.list_scouts(str(bad))[0]["outcome"] == "succeeded"
        assert any(message == "bad: model failed" for message in alerts)
        # The worker checks every tick from cached usage; only the scout refreshes.
        assert refresh_flags and not any(refresh_flags)


class TestBatchSupervisor:
    def child(self, data_dir, harness, job_id, *, exit_code=0, lines=()):
        output = data_dir / "worker-children" / f"{job_id}.jsonl"
        output.parent.mkdir(exist_ok=True)

        def finish():
            if lines:
                output.write_text("\n".join(lines) + "\n")
            return exit_code

        return supervisor.Child(
            f"batch:{job_id}",
            FakeChild(harness, 1000, finish),
            output,
            42.0,
            kind="batch",
            job_id=job_id,
        )

    @pytest.mark.parametrize("as_json", [False, True])
    @pytest.mark.parametrize("status", ["done", "failed", "paused", "cancelled"])
    def test_batch_job_outcome(self, ledger, data_dir, harness, capsys, as_json, status):
        job_id = queue_batch(ledger)
        outcome = {
            "job_id": job_id,
            "outcome": status,
            "items_done": 1,
            "items_failed": 0,
            "cost_usd": 0.25,
            "results_path": "/results.jsonl",
        }
        exit_code = int(status == "failed")
        child = self.child(
            data_dir,
            harness,
            job_id,
            exit_code=exit_code,
            lines=("not JSON", '{"progress":1}', json.dumps(outcome)),
        )
        alerts = []

        result, notices = supervise(
            ledger, data_dir, harness, children=[child], as_json=as_json, alert=alerts.append
        )

        text = f"batch finished {job_id}: {status}, 1 item(s), $0.250000"
        output = capsys.readouterr().out
        if as_json:
            assert events(output) == [
                {"batch_finished": {**child.as_dict(), "exit_code": exit_code, **outcome}}
            ]
        else:
            assert output.splitlines() == [text]
        assert alerts == ([] if status == "cancelled" else [text])
        assert result.outcomes == notices == ledger.list_runs() == []
        assert not child.output.exists()

    @pytest.mark.parametrize("output_kind", ["missing", "wrong-id", "multiple"])
    def test_batch_job_crash_pauses_running_job(
        self, ledger, data_dir, harness, output_kind, capsys
    ):
        job_id = queue_batch(ledger)
        line = json.dumps(
            {
                "job_id": "batch-ffffffff" if output_kind == "wrong-id" else job_id,
                "outcome": "done",
                "items_done": 1,
                "items_failed": 0,
                "cost_usd": 0,
                "results_path": "/results.jsonl",
            }
        )
        lines = {"missing": (), "wrong-id": (line,), "multiple": (line, line)}[output_kind]
        child = self.child(data_dir, harness, job_id, exit_code=7, lines=lines)
        assert ledger.claim_batch_job(job_id, child.process.pid)

        result, notices = supervise(ledger, data_dir, harness, children=[child])

        job = ledger.get_batch_job(job_id)
        assert (job["status"], job["pause_kind"], job["pause_reason"]) == (
            "paused",
            "system",
            "child exited (7) without an outcome",
        )
        assert events(capsys.readouterr().out) == [
            {
                "batch_child_error": {
                    **child.as_dict(),
                    "exit_code": 7,
                    "error": "child exited (7) without an outcome",
                }
            }
        ]
        assert result.outcomes == notices == ledger.list_runs() == []
        assert not child.output.exists()

    @pytest.mark.parametrize("exit_code,as_json", [(7, True), (7, False), (5, True)])
    def test_batch_job_child_error_is_reported_unless_refused(
        self, ledger, data_dir, harness, capsys, exit_code, as_json
    ):
        job_id = queue_batch(ledger)
        child = self.child(
            data_dir,
            harness,
            job_id,
            exit_code=exit_code,
            lines=("not JSON", '{"error": "cannot load batch adapter"}'),
        )
        before = ledger.get_batch_job(job_id)

        supervise(ledger, data_dir, harness, children=[child], as_json=as_json)

        output = capsys.readouterr().out
        if exit_code == 5:
            assert output == ""
        elif as_json:
            assert events(output) == [
                {
                    "batch_child_error": {
                        **child.as_dict(),
                        "exit_code": 7,
                        "error": "cannot load batch adapter",
                    }
                }
            ]
        else:
            assert output.strip() == f"batch {job_id}: child exited (7): cannot load batch adapter"
        assert ledger.get_batch_job(job_id) == before
        assert not child.output.exists()

    @pytest.mark.parametrize("status", ["running", "paused"])
    def test_batch_job_crash_does_not_overwrite_other_claim_or_owner(
        self, ledger, data_dir, harness, status
    ):
        job_id = queue_batch(ledger)
        child = self.child(data_dir, harness, job_id, exit_code=7)
        assert ledger.claim_batch_job(job_id, child.process.pid + 1)
        if status == "paused":
            assert ledger.move_batch_job(job_id, "paused", pause_kind="owner")
        before = ledger.get_batch_job(job_id)

        supervise(ledger, data_dir, harness, children=[child])

        assert ledger.get_batch_job(job_id) == before

    @pytest.mark.parametrize("slots", [1, 2])
    def test_batch_job_takes_one_slot_and_excludes_unclaimed_jobs(
        self, ledger, data_dir, harness, slots, capsys, monkeypatch
    ):
        first, second = queue_batch(ledger), queue_batch(ledger, 2)
        instance, _ = make_supervisor(ledger, data_dir, harness, batches=True, max_parallel=slots)
        monkeypatch.setenv("HELMRAISER_CODE_SNAPSHOT", OLD.commit)

        assert instance._fill() == slots
        assert ledger.get_batch_job(first)["status"] == "queued"
        assert instance._fill() == 0
        assert [entry["job_id"] for entry in harness.batch_spawned] == [first, second][:slots]
        assert all(child.code_commit == OLD.commit for child in instance.children)
        assert instance.started == 0
        harness.now = harness.duration
        assert instance._reap()
        assert instance._fill() == 2 - slots
        assert [entry["job_id"] for entry in harness.batch_spawned] == [first, second]
        assert harness.max_alive == slots
        started = [
            event["batch_started"]
            for event in events(capsys.readouterr().out)
            if "batch_started" in event
        ]
        assert [(child["kind"], child["job_id"], child["pid"]) for child in started] == [
            ("batch", first, 1000),
            ("batch", second, 1001),
        ]

    @pytest.mark.parametrize("priority", ["critical", "low"])
    def test_batch_job_mixed_queue_order(
        self, ledger, data_dir, harness, tmp_project, capsys, priority
    ):
        task = make_spec(tmp_project, "task")
        ledger.upsert_task(task, render_task(task))
        job_id = queue_batch(ledger, priority=priority)

        result, notices = supervise(ledger, data_dir, harness, batches=True, max_parallel=1)

        order = [
            key
            for event in events(capsys.readouterr().out)
            for key in event
            if key in {"started", "batch_started"}
        ]
        assert order == (
            ["batch_started", "started"] if priority == "critical" else ["started", "batch_started"]
        )
        assert [entry["job_id"] for entry in harness.batch_spawned] == [job_id]
        assert [run["task_id"] for run in result.outcomes] == [task.task_id]
        assert notices == result.outcomes

    @pytest.mark.parametrize("exit_code", [5, 7])
    def test_batch_job_retries_after_backoff(self, ledger, data_dir, harness, exit_code):
        job_id = queue_batch(ledger)
        harness.batch_exit[job_id] = exit_code
        instance, _ = make_supervisor(
            ledger, data_dir, harness, batches=True, alert=lambda msg: pytest.fail(msg)
        )
        queued = ledger.get_batch_job(job_id)
        assert instance._fill() == 1
        harness.now = harness.duration
        assert instance._reap()
        assert ledger.get_batch_job(job_id) == queued
        assert instance._fill() == 0
        harness.now += 59.9
        assert instance._fill() == 0
        harness.now = harness.duration + 60.0
        assert instance._fill() == 1
        assert [entry["job_id"] for entry in harness.batch_spawned] == [job_id, job_id]
        assert not instance.batch_backoff

    def test_batch_job_spawn_error_does_not_block_later_job(
        self, ledger, data_dir, harness, capsys
    ):
        first, second = queue_batch(ledger), queue_batch(ledger, 2)
        attempted = []

        def spawn(job_id, output):
            if job_id == first:
                attempted.append(output)
                output.write_text("partial output")
                raise OSError("spawn failed")
            return harness.spawn_batch(job_id, output)

        instance, _ = make_supervisor(ledger, data_dir, harness, batches=True, spawn_batch=spawn)
        assert instance._fill() == 1
        (output,) = attempted
        assert not output.exists()
        assert output.parent == data_dir / "worker-children"
        assert [entry["job_id"] for entry in harness.batch_spawned] == [second]
        assert ledger.get_batch_job(first)["status"] == "queued"
        assert {"batch_start_error": {"job_id": first, "error": "spawn failed"}} in events(
            capsys.readouterr().out
        )

    def test_batch_job_spawn_cleanup_failure_keeps_backoff(self, ledger, data_dir, harness, capsys):
        job_id = queue_batch(ledger)
        output_dir = data_dir / "worker-children"
        output_dir.write_text("not a directory")
        with pytest.raises(FileExistsError) as mkdir_error:
            output_dir.mkdir(exist_ok=True)
        instance, _ = make_supervisor(ledger, data_dir, harness, batches=True)

        assert instance._fill() == 0
        assert instance.batch_backoff == {job_id: 60.0}
        assert events(capsys.readouterr().out) == [
            {"batch_start_error": {"job_id": job_id, "error": str(mkdir_error.value)}}
        ]
        assert instance._fill() == 0
        assert capsys.readouterr().out == ""
        assert output_dir.read_text() == "not a directory"
        assert ledger.get_batch_job(job_id)["status"] == "queued"
        assert harness.batch_spawned == []

    def test_batch_job_orphan_pid_reused_by_local_batch(self, ledger, data_dir, harness):
        orphan, local = queue_batch(ledger), queue_batch(ledger, 2)
        child = self.child(data_dir, harness, local)
        for job_id in (orphan, local):
            assert ledger.claim_batch_job(job_id, child.process.pid)
        instance, _ = make_supervisor(ledger, data_dir, harness, batches=True, children=[child])

        assert instance._fill() == 0
        assert ledger.get_batch_job(orphan)["pause_reason"] == "worker lost"
        assert ledger.get_batch_job(local)["status"] == "running"

    def test_batch_job_orphan_run_lock_error_does_not_block_others(
        self, ledger, data_dir, harness, monkeypatch, capsys
    ):
        orphan, ready = queue_batch(ledger), queue_batch(ledger, 2)
        assert ledger.claim_batch_job(orphan, 800)
        before = ledger.get_batch_job(orphan)
        lock_path = data_dir / f".{orphan}.run.lock"
        lock_path.mkdir()  # Opening for append fails even if the suite runs as root.
        monkeypatch.setattr(supervisor, "batch_pid_alive", lambda pid, job_id: False)
        instance, _ = make_supervisor(ledger, data_dir, harness, batches=True)

        assert instance._fill() == 1
        assert ledger.get_batch_job(orphan) == before
        assert [entry["job_id"] for entry in harness.batch_spawned] == [ready]
        issue = events(capsys.readouterr().out)[0]["batch_check_error"]
        assert (issue["job_id"], issue["stage"]) == (orphan, "reconcile")
        assert str(lock_path) in issue["error"]

    def test_batch_job_orphan(self, ledger, data_dir, harness, monkeypatch):
        dead, live, local, reused, missing = (queue_batch(ledger, i) for i in range(1, 6))
        attached = self.child(data_dir, harness, local)
        for job_id, pid in [
            (dead, 800),
            (live, 801),
            (local, attached.process.pid),
            (reused, 803),
            (missing, None),
        ]:
            assert ledger.claim_batch_job(job_id, pid)
        quota = queue_batch(ledger, 6)
        assert ledger.move_batch_job(quota, "paused", pause_kind="quota")
        ledger.pause_queue("maintenance")
        probes = []

        def probe(pid, signal):
            assert signal == 0 and pid in (800, 801, 803)
            probes.append(pid)
            if pid == 800:
                raise ProcessLookupError

        def cmdline(path):
            assert str(path) in ("/proc/801/cmdline", "/proc/803/cmdline")
            return b"python\0-m\0helmraiser\0batch\0run\0" + live.encode() + b"\0--json\0"

        monkeypatch.setattr(os, "kill", probe)
        monkeypatch.setattr(Path, "read_bytes", cmdline)
        instance, _ = make_supervisor(
            ledger,
            data_dir,
            harness,
            batches=True,
            children=[attached],
            max_parallel=1,
        )

        assert instance._fill() == 0  # Reconcile even at capacity and while paused.
        assert probes == [800, 801, 803]
        assert [job["job_id"] for job in ledger.list_batch_jobs("running")] == [live, local]
        for job_id in (dead, reused, missing):
            job = ledger.get_batch_job(job_id)
            assert (job["status"], job["pause_kind"], job["pause_reason"]) == (
                "paused",
                "system",
                "worker lost",
            )
        assert ledger.get_batch_job(quota)["status"] == "paused"

    @pytest.mark.parametrize(
        "args,alive",
        [
            (b"--json\0batch-00000001\0", True),
            (b"--data-dir\0/a/data\0--no-caps\0batch-00000001\0--json\0", True),
            (b"--data-dir=/a/data\0batch-00000001\0", True),
            (b"--\0batch-00000001\0", True),
            (b"batch-000000010\0", False),
            (b"--data-dir\0batch-00000001\0batch-00000002\0", False),
        ],
    )
    def test_batch_job_pid_matches_manual_argv(self, monkeypatch, args, alive):
        def probe(pid, signal):
            assert (pid, signal) == (123, 0)

        def cmdline(path):
            assert str(path) == "/proc/123/cmdline"
            return b"/bin/helmraiser\0batch\0run\0" + args

        monkeypatch.setattr(os, "kill", probe)
        monkeypatch.setattr(Path, "read_bytes", cmdline)
        assert worker_commands.batch_pid_alive(123, "batch-00000001") is alive

    @pytest.mark.parametrize("denied", ["probe", "cmdline"])
    def test_batch_job_pid_permission_fallback(self, monkeypatch, denied):
        def probe(pid, signal):
            assert (pid, signal) == (123, 0)
            if denied == "probe":
                raise PermissionError

        def cmdline(path):
            assert denied == "cmdline" and str(path) == "/proc/123/cmdline"
            raise OSError("unreadable cmdline")

        monkeypatch.setattr(os, "kill", probe)
        monkeypatch.setattr(Path, "read_bytes", cmdline)
        assert worker_commands.batch_pid_alive(123, "batch-00000001")

    @pytest.mark.parametrize("filtered", [False, True])
    def test_batch_job_auto_resumes_only_expired_quota_without_project_filter(
        self, ledger, data_dir, harness, tmp_project, capsys, filtered
    ):
        quota = queue_batch(ledger, provider="held")
        owner = queue_batch(ledger, 2)
        ledger.hold_provider("held", 30.0, "quota")
        assert ledger.move_batch_job(
            quota, "paused", pause_kind="quota", pause_reason="provider quota"
        )
        assert ledger.move_batch_job(owner, "paused", pause_kind="owner")
        before = ledger.get_batch_job(quota)
        scope = ProjectScope.of([tmp_project]) if filtered else ProjectScope()
        instance, _ = make_supervisor(ledger, data_dir, harness, batches=True, scope=scope)

        assert instance._fill() == 0
        assert ledger.get_batch_job(quota) == before
        harness.now = 30.0
        assert instance._fill() == (0 if filtered else 1)

        after = ledger.get_batch_job(quota)
        assert after["queued_at"] == before["queued_at"]
        assert ledger.get_batch_job(owner)["status"] == "paused"
        output = events(capsys.readouterr().out)
        if filtered:
            assert after == before and harness.batch_spawned == [] and output == []
        else:
            assert after["status"] == "queued"  # The child has not claimed it yet.
            assert [entry["job_id"] for entry in harness.batch_spawned] == [quota]
            assert output[0] == {"batch_resumed": {"job_id": quota, "reason": "provider quota"}}
            assert output[1]["batch_started"]["job_id"] == quota

    def test_batch_job_auto_resume_uses_locked_ledger_transition(
        self, ledger, data_dir, harness, monkeypatch
    ):
        job_id = queue_batch(ledger)
        assert ledger.move_batch_job(job_id, "paused", pause_kind="quota")
        instance, _ = make_supervisor(ledger, data_dir, harness, batches=True)
        move = ledger.move_batch_job
        moved = []

        def locked_move(job_id, to, *, from_):
            with (data_dir / "batch-move.lock").open("ab") as second_fd:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(second_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            moved.append((job_id, to, list(from_)))
            return move(job_id, to, from_=from_)

        monkeypatch.setattr(ledger, "move_batch_job", locked_move)
        assert instance._fill() == 1
        assert moved == [(job_id, "queued", ["paused"])]
        assert ledger.get_batch_job(job_id)["status"] == "queued"

    def test_batch_job_config_read_error_defers_scheduling(self, ledger, data_dir, harness, capsys):
        paused, queued = queue_batch(ledger), queue_batch(ledger, 2)
        assert ledger.move_batch_job(paused, "paused", pause_kind="usage")

        def unreadable():
            raise PermissionError("cannot read config")

        instance, _ = make_supervisor(
            ledger, data_dir, harness, batches=True, begin_pass=unreadable
        )
        assert instance._fill() == 0
        assert ledger.get_batch_job(paused)["status"] == "paused"
        assert ledger.get_batch_job(queued)["status"] == "queued"
        assert harness.batch_spawned == []
        assert events(capsys.readouterr().out) == [{"scheduling_error": "cannot read config"}]

    def test_batch_job_usage_scan_does_not_override_new_owner_pause(
        self, ledger, data_dir, harness, monkeypatch, capsys
    ):
        job_id = queue_batch(ledger)
        assert ledger.move_batch_job(job_id, "paused", pause_kind="usage", pause_reason="stop_at")
        config = configured_test_config()
        config["subscriptions"]["a"] = {"stop_at": 0.9}
        monkeypatch.setattr(admission, "live_for", lambda *args: {})

        def read_usage(*args, **kwargs):
            for command in ("resume", "pause"):
                moved = runner.invoke(
                    app, ["batch", command, job_id, "--json", "--data-dir", str(data_dir)]
                )
                assert moved.exit_code == 0, moved.output
            return {"a": {"5h": {"fraction": 0.1}}}

        monkeypatch.setattr(admission, "usage", read_usage)
        instance, _ = make_supervisor(ledger, data_dir, harness, batches=True, run_config=config)

        assert instance._fill() == 0
        job = ledger.get_batch_job(job_id)
        assert (job["status"], job["pause_kind"], job["pause_reason"]) == (
            "paused",
            "owner",
            "owner",
        )
        assert harness.batch_spawned == []
        assert capsys.readouterr().out == ""

    def test_batch_job_reports_broken_caps_and_starts_later_job(
        self, ledger, data_dir, harness, monkeypatch, capsys
    ):
        paused = queue_batch(ledger, 1, provider="broken")
        queued = queue_batch(ledger, 2, provider="broken")
        ready = queue_batch(ledger, 3)
        for job_id in (paused, ready):
            assert ledger.move_batch_job(job_id, "paused", pause_kind="usage")
        config = configured_test_config()
        config["subscriptions"]["broken"] = {"stop_at": "bogus"}
        monkeypatch.setattr(admission, "live_for", lambda *args: {})
        monkeypatch.setattr(admission, "usage", lambda *args, **kwargs: {})
        instance, _ = make_supervisor(ledger, data_dir, harness, batches=True, run_config=config)

        assert instance._fill() == 1
        assert [row["job_id"] for row in harness.batch_spawned] == [ready]
        assert ledger.get_batch_job(paused)["status"] == "paused"
        assert ledger.get_batch_job(queued)["status"] == "queued"
        output = events(capsys.readouterr().out)
        assert not any("skipped" in event for event in output)
        failures = [event["batch_check_error"] for event in output if "batch_check_error" in event]
        assert [(issue["job_id"], issue["stage"]) for issue in failures] == [
            (paused, "resume"),
            (queued, "admission"),
        ]
        assert all("bogus" in issue["error"] for issue in failures)


class TestStop:
    def test_stop_lets_running_children_finish_and_starts_no_more(
        self,
        ledger: Ledger,
        data_dir: Path,
        harness: Harness,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        harness.duration = 50.0
        queue(ledger, tmp_path / "a", "a1")
        queue(ledger, tmp_path / "b", "b1")
        c1 = queue(ledger, tmp_path / "c", "c1")
        harness.hooks[3] = lambda: (data_dir / "worker.stop").write_text("stop\n")

        result, _ = supervise(ledger, data_dir, harness, watch=True)

        assert [entry["project"] for entry in harness.spawned] == [
            str(tmp_path / "a"),
            str(tmp_path / "b"),
        ]
        assert harness.now >= 50.0 and len(result.outcomes) == 2
        assert [t["task_id"] for t in ledger.list_tasks(status="queued")] == [c1]
        assert result.stopped and not (data_dir / "worker.stop").exists()
        stopping = [e for e in events(capsys.readouterr().out) if "stopping" in e]
        assert stopping == [{"stopping": True, "running": 2}]

    def test_a_pending_stop_starts_nothing(
        self, ledger: Ledger, data_dir: Path, harness: Harness, tmp_path: Path
    ):
        queue(ledger, tmp_path / "a", "a1")
        (data_dir / "worker.stop").write_text("stop\n")

        result, _ = supervise(ledger, data_dir, harness, watch=True)

        assert harness.spawned == [] and result.stopped

    def test_stop_requested_during_completion_prevents_dispatch(
        self, ledger, data_dir, harness, tmp_path, report_writes
    ):
        first = queue(ledger, tmp_path / "a", "a1", "critical")
        waiting = queue(ledger, tmp_path / "b", "b1")
        worker, _ = make_supervisor(
            ledger,
            data_dir,
            harness,
            watch=True,
            max_parallel=1,
            spawn_structure_notes=harness.spawn_structure_notes,
        )

        def request_stop(outcome):
            if outcome["task_id"] == first:
                worker.stop_file.touch()

        worker.notify = request_stop
        result = worker.run()

        assert result.stopped and harness.now == harness.duration
        assert [outcome["task_id"] for outcome in result.outcomes] == [first]
        assert [entry["task_id"] for entry in harness.spawned] == [first]
        assert ledger.get_task(waiting)["status"] == "queued"
        (child,) = harness.note_passes
        assert child.calls == ["terminate", ("wait", 10.0)]
        assert not child.output.parent.exists() and report_writes == []

    @pytest.mark.parametrize("ignore_term", [False, True])
    def test_stop_reaps_notes_and_drops_publication(
        self, ledger, data_dir, harness, report_writes, capsys, ignore_term
    ):
        worker, _ = make_supervisor(
            ledger,
            data_dir,
            harness,
            watch=True,
            spawn_structure_notes=harness.spawn_structure_notes,
        )

        def request_stop():
            (child,) = harness.note_passes
            child.ignore_term = ignore_term
            worker.stop_file.touch()

        harness.hooks[1] = request_stop
        result = worker.run()
        (child,) = harness.note_passes
        expected = ["terminate", ("wait", 10.0)]
        if ignore_term:
            expected += ["kill", ("wait", None)]
        assert child.calls == expected
        assert result.stopped and harness.now == 1.0 and report_writes == []
        assert not child.output.parent.exists()
        assert {"stopping": True, "running": 0} in events(capsys.readouterr().out)

    @pytest.mark.parametrize("during_spawn", [False, True])
    def test_sigterm_reaps_notes_and_propagates(
        self, ledger, data_dir, harness, report_writes, capsys, during_spawn
    ):
        termination = commands.WorkerTerminated("terminated while writing notes")

        def terminate(signum, frame):
            raise termination

        def deliver_term():
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler)
            assert (handler is not terminate) == during_spawn
            handler(signal.SIGTERM, None)

        def spawn(output):
            child = harness.spawn_structure_notes(output)
            if during_spawn:
                deliver_term()
            return child

        if not during_spawn:
            harness.hooks[1] = deliver_term
        worker, _ = make_supervisor(
            ledger, data_dir, harness, watch=True, spawn_structure_notes=spawn
        )
        previous = signal.signal(signal.SIGTERM, terminate)
        try:
            with pytest.raises(commands.WorkerTerminated) as caught:
                worker.run()
            assert caught.value is termination
            assert signal.getsignal(signal.SIGTERM) is terminate
        finally:
            signal.signal(signal.SIGTERM, previous)

        (child,) = harness.note_passes
        assert child.calls == ["terminate", ("wait", 10.0)]
        assert not child.output.parent.exists() and report_writes == []
        started, finished = note_events(capsys.readouterr().out)
        assert started == {"structure_notes_started": {"pid": child.pid}}
        assert finished["structure_notes_finished"]["exit_code"] == -signal.SIGTERM

    def test_worker_sigterm_reaps_a_real_child(
        self, ledger, data_dir, harness, report_writes, capsys
    ):
        children = []
        outputs = []

        def spawn(output):
            outputs.append(output)
            child = commands._spawn_child(
                [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(60)"],
                output,
            )
            children.append(child)
            return child

        def terminate(signum, frame):
            raise commands.WorkerTerminated("terminated")

        def wait_until_ready_then_terminate():
            (output,) = outputs
            deadline = time.monotonic() + 5.0
            while output.read_text() != "ready\n":
                assert time.monotonic() < deadline, "child did not start"
                time.sleep(0.01)
            signal.raise_signal(signal.SIGTERM)

        worker, _ = make_supervisor(
            ledger, data_dir, harness, watch=True, spawn_structure_notes=spawn
        )
        harness.hooks[1] = wait_until_ready_then_terminate
        previous = signal.signal(signal.SIGTERM, terminate)
        try:
            with pytest.raises(commands.WorkerTerminated, match="terminated"):
                worker.run()
            (child,) = children
            assert (
                child.returncode == -signal.SIGTERM
            )  # Set by the supervisor's wait, not our poll.
            with pytest.raises(ChildProcessError):
                os.waitpid(child.pid, os.WNOHANG)
        finally:
            signal.signal(signal.SIGTERM, previous)
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)

        (output,) = outputs
        assert not output.parent.exists() and report_writes == []
        assert "ready" not in capsys.readouterr().out


class TestAdoptedCompletion:
    @pytest.mark.parametrize("identity", [None, ("S", "reused"), ("S", "token")])
    @pytest.mark.parametrize("status", ["running", "landed", "awaiting_approval"])
    def test_reaps_once_and_reconciles_even_during_backoff(
        self, ledger, data_dir, harness, tmp_path, monkeypatch, capsys, identity, status
    ):
        from helmraiser.storage.state import StateManager

        project = tmp_path / "project"
        task_id = queue(ledger, project, "task")
        ledger.create_run(run_row("r", task_id, str(project), status=status))
        state = StateManager(project / ".helmraiser" / "state.db")
        state.acquire_lock("r", "task", 123)
        monkeypatch.setattr("helmraiser.storage.state.is_process_alive", lambda pid, token: True)
        monkeypatch.setattr(supervisor, "_read_child_stat", lambda pid: identity)
        monkeypatch.setattr(os, "waitpid", lambda pid, flags: (pid, 256))
        child = TestHandoff().child(data_dir, str(project))
        result, notices = supervise(ledger, data_dir, harness, children=[child])
        finished = [e["finished"] for e in events(capsys.readouterr().out) if "finished" in e]
        assert len(finished) == 1 and finished[0]["exit_code"] == 1
        assert finished[0]["started_at"] == 42.0
        assert result.outcomes == notices == []
        assert harness.spawned == []
        assert ledger.get_run("r")["status"] == ("failed" if status == "running" else status)
        assert not child.output.exists()

    def test_saved_output_and_notification_once(
        self, ledger, data_dir, harness, monkeypatch, capsys
    ):
        child = TestHandoff().child(data_dir)
        child.output.parent.mkdir()
        outcome = {"run_id": "r", "status": "landed", "iterations": 1, "cost_usd": 0.25}
        child.output.write_text(json.dumps(outcome) + "\n")
        monkeypatch.setattr(supervisor, "_read_child_stat", lambda pid: ("S", "token"))
        calls = []
        monkeypatch.setattr(os, "waitpid", lambda pid, flags: calls.append(pid) or (pid, 0))
        result, notices = supervise(ledger, data_dir, harness, children=[child])
        assert result.outcomes == notices == [outcome]
        assert calls == [123]
        assert len([e for e in events(capsys.readouterr().out) if "finished" in e]) == 1
        assert not child.output.exists()


class TestOutput:
    @pytest.mark.parametrize(
        "pending,count", [("merge", 2), ("merge", 1), ("plan", 2), ("merge", None)]
    )
    def test_rework_tripwire_outcome_text(self, pending, count):
        run_id = "0123abcd-0000-4000-8000-000000000001"
        child = {
            "run_id": run_id,
            "status": "awaiting_approval",
            "iterations": 3,
            "cost_usd": 0.25,
            "pending_approval": pending,
        }
        if count is not None:
            child["coordinator_reworks"] = count
        decoded = json.loads(json.dumps(child))
        assert supervisor.is_outcome(decoded)
        lines = supervisor.outcome_text(decoded)
        assert lines[1] == f"  next: helmraiser approve {run_id} (or reject)"
        if pending == "merge" and count == 2:
            assert lines[2].startswith("  next: reworked 2 times with feedback: rethink the task")
            assert f'helmraiser reject {run_id} --note "<why>"' in lines[2]
        else:
            assert len(lines) == 2

    def test_human_lines(
        self,
        ledger: Ledger,
        data_dir: Path,
        harness: Harness,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        a, b = str(tmp_path / "a"), str(tmp_path / "b")
        a1 = queue(ledger, Path(a), "a1", "critical")
        queue(ledger, Path(b), "b1")
        harness.no_run.add(b)

        supervise(ledger, data_dir, harness, as_json=False)

        lines = capsys.readouterr().out.splitlines()
        assert lines[:2] == [f"started {a} (pid 1000)", f"started {b} (pid 1001)"]
        assert f"landed {a1} run run-0 — 1 iteration(s), $0.2500, 1.0 min" in lines
        assert f"{b}: error: nothing to run" in lines
        assert f"{b}: pid 1001 exited (1) without a run; not tried again for 5 min" in lines

    def test_reconciles_phantoms_only_in_its_scope(
        self,
        ledger: Ledger,
        data_dir: Path,
        harness: Harness,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        a, b = str(tmp_path / "a"), str(tmp_path / "b")
        ledger.create_run(run_row("ghost-a", queue(ledger, Path(a), "a1"), a))
        ledger.create_run(run_row("ghost-b", queue(ledger, Path(b), "b1"), b))

        supervise(ledger, data_dir, harness, scope=ProjectScope.of(None, [b]))

        assert ledger.get_run("ghost-a")["status"] == "failed"
        assert ledger.get_run("ghost-b")["status"] == "running"
        reconciled = [e for e in events(capsys.readouterr().out) if "reconciled" in e]
        assert [item["run_id"] for item in reconciled[0]["reconciled"]] == ["ghost-a"]


class TestHandoff:
    def test_sibling_handoff_preserves_ids_and_rejects_scout_mix(self, data_dir, monkeypatch):
        one = self.child(data_dir).restart_dict()
        two = {
            **one,
            "pid": 124,
            "run_id": "second",
            "output": str(data_dir / "worker-children/second.jsonl"),
        }

        def restore(entries):
            monkeypatch.setenv(
                "HELMRAISER_RESTART_CHILDREN", json.dumps({"pid": os.getpid(), "children": entries})
            )
            return supervisor.restore_children(data_dir)

        assert [c.run_id for c in restore([one, two])] == ["run-id", "second"]
        assert len(restore([one, {**two, "run_id": "run-id"}])) == 1
        assert len(restore([one, {**two, "run_id": []}])) == 1  # unhashable: skipped
        assert len(restore([one, {**two, "run_id": {}}])) == 1
        assert (
            len(restore([one, {**two, "kind": "scout", "scout_id": "scout", "run_id": None}])) == 1
        )

    def test_orphan_sibling_not_hidden_by_live_child(self, ledger, data_dir, harness, tmp_path):
        project = tmp_path / "project"
        for id in ("live", "orphan"):
            spec = make_spec(project, id, status="running", paths=(f"{id}/**",))
            ledger.upsert_task(spec, render_task(spec))
            ledger.create_run(run_row(id, spec.task_id, str(project)))
        child = self.child(data_dir, str(project))
        child.run_id = "live"
        child.process = FakeChild(harness, 123, lambda: 0, str(project))
        instance = Supervisor(
            ledger=ledger,
            data_dir=data_dir,
            scope=ProjectScope.of(),
            max_parallel=2,
            watch=False,
            max_runs=None,
            poll_s=1,
            stop_file=data_dir / "worker.stop",
            spawn=harness.spawn,
            decide=walk(ledger),
            notify=lambda row: None,
            as_json=True,
            children=[child],
            controller=FakeController(),
        )
        instance._reconcile(ProjectScope.of())
        assert ledger.get_run("live")["status"] == "running"
        assert ledger.get_run("orphan")["status"] == "failed"
        # A child without an outcome must be reconciled even during its project's backoff.
        child.process.finish = lambda: 1
        harness.now = 5
        instance._reap()
        assert ledger.get_run("live")["status"] == "failed"
        assert str(project) in instance.backoff

    def child(self, data_dir, project="/project", kind="run"):
        return supervisor.Child(
            project,
            supervisor.AdoptedProcess(123, "token"),
            data_dir / "worker-children" / "output.jsonl",
            42.0,
            run_id="run-id" if kind == "run" else None,
            kind=kind,
            scout_id="scout-id" if kind == "scout" else None,
            request_id=7 if kind == "scout" else None,
            start_token="token",
            code_commit=OLD.commit,
        )

    @pytest.mark.parametrize("recorded", [True, False])
    def test_round_trip_and_consumption(self, data_dir, monkeypatch, recorded):
        children = [self.child(data_dir), self.child(data_dir, "/scout", "scout")]
        children[1].process.pid = 124
        payload = [child.restart_dict() for child in children]
        if recorded:
            (data_dir / "worker.json").write_text(
                json.dumps({"pid": os.getpid(), "restart_children": payload})
            )
        monkeypatch.setenv(
            "HELMRAISER_RESTART_CHILDREN", json.dumps({"pid": os.getpid(), "children": payload})
        )
        assert len(supervisor.read_restart_children(data_dir)) == 2
        restored = supervisor.restore_children(data_dir)
        assert [c.restart_dict() for c in restored] == payload
        assert all(isinstance(c.process, supervisor.AdoptedProcess) for c in restored)
        assert supervisor.read_restart_children(data_dir) == []
        assert "HELMRAISER_RESTART_CHILDREN" not in os.environ
        assert set(children[0].as_dict()) == {"pid", "project", "run_id", "kind", "started_at"}

    def test_batch_job_handoff_round_trip(self, data_dir, monkeypatch):
        job_id = "batch-00000001"
        child = self.child(data_dir, f"batch:{job_id}", "batch")
        child.job_id = job_id
        payload = child.restart_dict()
        assert payload["job_id"] == child.as_dict()["job_id"] == job_id

        def restore(entry):
            monkeypatch.setenv(
                supervisor.RESTART_CHILDREN_ENV,
                json.dumps({"pid": os.getpid(), "children": [entry]}),
            )
            return supervisor.restore_children(data_dir)

        (restored,) = restore(payload)
        assert isinstance(restored.process, supervisor.AdoptedProcess)
        assert (restored.kind, restored.job_id, restored.process.pid) == ("batch", job_id, 123)
        assert restored.output == child.output
        assert restored.restart_dict() == payload
        assert restore({**payload, "job_id": ""}) == []
        assert restore({**payload, "job_id": 7}) == []
        assert restore({k: v for k, v in payload.items() if k != "job_id"}) == []

    def test_foreign_owner_and_malformed_entries(self, data_dir, monkeypatch):
        good = self.child(data_dir).restart_dict()
        record = {"pid": 1, "restart_children": [good]}
        (data_dir / "worker.json").write_text(json.dumps(record))
        monkeypatch.setenv(
            "HELMRAISER_RESTART_CHILDREN", json.dumps({"pid": 1, "children": [good]})
        )
        assert supervisor.restore_children(data_dir) == []
        assert json.loads((data_dir / "worker.json").read_text()) == record
        bad = [
            None,
            {},
            {**good, "pid": True},
            {**good, "kind": "other"},
            {**good, "output": "/tmp/unsafe"},
            {**good, "started_at": "42"},
        ]
        monkeypatch.setenv(
            "HELMRAISER_RESTART_CHILDREN",
            json.dumps({"pid": os.getpid(), "children": bad + [good, good, {**good, "pid": 456}]}),
        )
        assert len(supervisor.restore_children(data_dir)) == 1

    def test_run_id_requires_matching_lock(self, ledger, data_dir, harness, tmp_path):
        from helmraiser.storage.state import StateManager

        project = tmp_path / "project"
        task_id = queue(ledger, project, "task")
        ledger.create_run(run_row("r", task_id, str(project)))
        instance = Supervisor(
            ledger=ledger,
            data_dir=data_dir,
            scope=ProjectScope.of(),
            max_parallel=2,
            watch=False,
            max_runs=None,
            poll_s=1,
            stop_file=data_dir / "worker.stop",
            spawn=harness.spawn,
            decide=walk(ledger),
            notify=lambda row: None,
            as_json=True,
        )
        child = self.child(data_dir, str(project))
        child.run_id = None
        assert instance._child_run_id(child) is None
        path = project / ".helmraiser" / "state.db"
        assert not path.exists()
        state = StateManager(path)
        state.acquire_lock("r", "task", 456)
        assert instance._child_run_id(child) is None
        state.release_lock("r", "task")
        state.acquire_lock("r", "task", 123)
        assert instance._child_run_id(child) == "r"


class TestPublish:
    @pytest.mark.import_weight
    def test_check_slot_status_import_does_not_load_runner(self):
        probe = """
import sys
import helmraiser.loop as loop

assert 'helmraiser.loop.runner' not in sys.modules, 'loop eagerly loaded runner'
import helmraiser.loop.status

assert 'helmraiser.loop.preflight_slot' in sys.modules
assert 'helmraiser.loop.preflight' not in sys.modules
assert 'helmraiser.loop.runner' not in sys.modules, 'status eagerly loaded runner'

assert loop.__all__ == ['GovernedRun', 'RunOutcome', 'TaskLocked']
from helmraiser.loop import GovernedRun, RunOutcome, TaskLocked

runner = sys.modules['helmraiser.loop.runner']
assert GovernedRun is runner.GovernedRun
assert RunOutcome is runner.RunOutcome
assert TaskLocked is runner.TaskLocked
"""
        result = subprocess.run(
            [sys.executable, "-c", probe], capture_output=True, text=True, timeout=10
        )
        assert result.returncode == 0, result.stderr

    def test_check_slot_in_status_json(self, data_dir: Path, tmp_path: Path):
        active = data_dir / "preflight.active.json"
        record = {
            "pid": os.getpid(),
            "process_start_token": process_start_token(os.getpid()),
            "repo": str(tmp_path / "checking"),
            "started_at": time.time(),
        }
        active.write_text(json.dumps(record))
        argv = ["status", "--json", "--data-dir", str(data_dir)]

        result = runner.invoke(app, argv)

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["preflight_check"] == record
        assert json.loads(Path(payload["status_path"]).read_text())["preflight_check"] == record

        active.unlink()
        result = runner.invoke(app, argv)

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["preflight_check"] is None

    def test_preflight_cap_status_lists_all_live_checks(self, data_dir: Path, tmp_path: Path):
        older = {
            "pid": os.getpid(),
            "process_start_token": process_start_token(os.getpid()),
            "repo": str(tmp_path / "older"),
            "started_at": time.time() - 30,
        }
        newer = dict(older, repo=str(tmp_path / "newer"), started_at=time.time(), task="check-it")
        (data_dir / "preflight.active.1.json").write_text(json.dumps(newer))
        (data_dir / "preflight.active.json").write_text(json.dumps(older))

        result = runner.invoke(app, ["status", "--json", "--data-dir", str(data_dir)])

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        written = json.loads(Path(payload["status_path"]).read_text())
        for status in (payload, written):
            assert status["preflight_checks"] == [older, newer]
            assert status["preflight_check"] == older

    def test_the_recorded_worker_lists_its_children(
        self, ledger: Ledger, data_dir: Path, harness: Harness, tmp_path: Path
    ):
        a = str(tmp_path / "a")
        queue(ledger, Path(a), "a1")
        (data_dir / "worker.json").write_text(json.dumps({"pid": os.getpid()}))
        seen: list[dict[str, Any]] = []
        harness.hooks[1] = lambda: seen.append(
            json.loads((data_dir / "worker.active.json").read_text())
        )

        supervise(ledger, data_dir, harness, max_parallel=3)

        (during,) = seen
        assert during["pid"] == os.getpid() and during["max_parallel_runs"] == 3
        assert [(c["project"], c["pid"]) for c in during["children"]] == [(a, 1000)]
        after = json.loads((data_dir / "worker.active.json").read_text())
        assert after["children"] == []

    def test_a_foreground_supervisor_leaves_the_record_alone(
        self, ledger: Ledger, data_dir: Path, harness: Harness, tmp_path: Path
    ):
        queue(ledger, tmp_path / "a", "a1")
        (data_dir / "worker.json").write_text(json.dumps({"pid": 1}))

        supervise(ledger, data_dir, harness)

        assert not (data_dir / "worker.active.json").exists()
        assert json.loads((data_dir / "worker.json").read_text()) == {"pid": 1}

    @pytest.mark.parametrize(
        ("stop", "max_runs", "reason"),
        [(True, None, "stopped"), (False, 1, "max_runs"), (False, None, "drained")],
    )
    def test_the_recorded_worker_records_its_clean_end(
        self,
        ledger: Ledger,
        data_dir: Path,
        harness: Harness,
        tmp_path: Path,
        stop: bool,
        max_runs: int | None,
        reason: str,
    ):
        queue(ledger, tmp_path / "a", "a1")
        (data_dir / "worker.json").write_text(json.dumps({"pid": os.getpid()}))
        if stop:
            harness.hooks[2] = lambda: (data_dir / "worker.stop").write_text("stop\n")

        supervise(ledger, data_dir, harness, watch=stop, max_runs=max_runs)

        record = json.loads((data_dir / "worker.json").read_text())
        assert record["pid"] == os.getpid() and record["exit"]["reason"] == reason


def queue_real(ledger: Ledger, project: Path, task: str) -> str:
    """A queued task whose snapshot and project defaults admission parses."""
    project.mkdir(parents=True, exist_ok=True)
    return ledger.upsert_task(make_spec(project, task), TASK.format(task_id=task, project=project))


def capture_survey_worker(ledger, data_dir, harness, monkeypatch, *, at_capacity, max_runs=None):
    """Wire the real worker callbacks, but leave polling to the test."""
    harness.now = 100.0
    children = []
    if at_capacity:
        busy = str(data_dir.parent / "busy")
        process = FakeChild(harness, 999, lambda: 0, busy)
        children.append(supervisor.Child(busy, process, data_dir / "busy.jsonl", harness.now))
    worker_commands.write_record({"pid": os.getpid()}, data_dir)
    monkeypatch.setattr(worker_commands, "pid_alive", lambda pid: pid == os.getpid())
    captured = []

    def capture(**options):
        options["spawn"] = harness.spawn
        instance = Supervisor(
            **options,
            controller=FakeController(),
            clock=harness.clock,
            wall_clock=harness.clock,
            sleep=harness.sleep,
        )
        captured.append(instance)
        return instance

    with monkeypatch.context() as patch:
        patch.setattr(supervisor, "Supervisor", capture)
        patch.setattr(Supervisor, "run", lambda self: self.result)
        commands._supervise(
            ledger,
            configured_test_config(),
            data_dir,
            ProjectScope.of(),
            watch=False,
            max_parallel_runs=1,
            max_runs=max_runs,
            no_caps=True,
            notify=False,
            as_json=True,
            data_dir=data_dir,
            children=children,
        )
    return captured[0]


def block_survey_project(fake_lb, project):
    hold = {"id": "hold-one", "title": "Tunnel open", "release": "close tunnel"}
    fake_lb.write_script({f"check@{project}": {"exit": 3, "stdout": json.dumps([hold])}})
    return hold


class TestLeeboardSurvey:
    @pytest.mark.parametrize("at_capacity", [False, True], ids=["free", "full"])
    def test_leeboard_survey_covers_queue(
        self, ledger, data_dir, harness, tmp_path, git_init, monkeypatch, fake_lb, at_capacity
    ):
        higher = make_spec(tmp_path / "higher", "first", priority="high")
        blocked = make_spec(tmp_path / "blocked", "later", priority="low")
        for task in (higher, blocked):
            task.project.mkdir()
            git_init(task.project)
            ledger.upsert_task(task, render_task(task))
        task_id = blocked.task_id
        blocked_project = blocked.project
        hold = block_survey_project(fake_lb, blocked_project)
        worker = capture_survey_worker(
            ledger, data_dir, harness, monkeypatch, at_capacity=at_capacity
        )

        assert worker._fill() == (0 if at_capacity else 1)

        active = json.loads((data_dir / "worker.active.json").read_text())
        assert active["leeboard_holds"] == [
            {
                "task_id": task_id,
                "leeboard_hold": [hold],
                "text": "leeboard hold: [hold-one] Tunnel open (release: close tunnel)",
                "checked_at": 100.0,
            }
        ]
        assert active["skips"] == []
        assert [child["project"] for child in active["children"]] == [
            str(tmp_path / ("busy" if at_capacity else "higher"))
        ]
        assert [child["task_id"] for child in harness.spawned] == (
            [] if at_capacity else [higher.task_id]
        )
        assert [call["argv"] for call in fake_lb.calls()] == [
            ["check", "--blocks", "helmraiser-run", "--cwd", str(project), "--json"]
            for project in (higher.project, blocked_project)
        ]

    def test_leeboard_survey_clears_on_pause(
        self, ledger, data_dir, harness, tmp_path, monkeypatch, fake_lb
    ):
        project = tmp_path / "blocked"
        queue_real(ledger, project, "later")
        block_survey_project(fake_lb, project)
        worker = capture_survey_worker(ledger, data_dir, harness, monkeypatch, at_capacity=False)
        active_path = data_dir / "worker.active.json"
        assert worker._fill() == 0
        assert json.loads(active_path.read_text())["leeboard_holds"]
        before = fake_lb.calls()
        assert len(before) == 1  # Scheduling and the survey share the same check.

        ledger.pause_queue("maintenance")
        assert worker._fill() == 0

        assert json.loads(active_path.read_text())["leeboard_holds"] == []
        assert fake_lb.calls() == before

    def test_leeboard_survey_retries_failed_clear_on_pause(
        self, ledger, data_dir, harness, tmp_path, monkeypatch, fake_lb, capsys
    ):
        project = tmp_path / "blocked"
        queue_real(ledger, project, "later")
        block_survey_project(fake_lb, project)
        worker = capture_survey_worker(ledger, data_dir, harness, monkeypatch, at_capacity=True)
        active_path = data_dir / "worker.active.json"
        assert worker._fill() == 0
        previous = json.loads(active_path.read_text())["leeboard_holds"]
        assert previous
        before = fake_lb.calls()
        write_active = supervisor.write_active
        attempts = []

        def fail_once(payload, path):
            attempts.append(payload["leeboard_holds"])
            if len(attempts) == 1:
                raise OSError("active file write failed")
            write_active(payload, path)

        monkeypatch.setattr(supervisor, "write_active", fail_once)
        ledger.pause_queue("maintenance")
        assert worker._fill() == 0
        assert json.loads(active_path.read_text())["leeboard_holds"] == previous
        assert worker._fill() == 0
        assert json.loads(active_path.read_text())["leeboard_holds"] == []
        assert worker._fill() == 0

        assert attempts == [[], []]  # Retry once, then stop writing unchanged rows.
        assert fake_lb.calls() == before
        assert {"leeboard_survey_publish_error": "active file write failed"} in events(
            capsys.readouterr().out
        )

    @pytest.mark.parametrize("stop", [True, False], ids=["stop-request", "max-runs"])
    def test_leeboard_survey_clears_while_draining(
        self, ledger, data_dir, harness, tmp_path, tmp_project, monkeypatch, fake_lb, stop
    ):
        first = make_spec(tmp_project, "first", priority="high")
        ledger.upsert_task(first, render_task(first))
        blocked = tmp_path / "blocked"
        held_id = queue_real(ledger, blocked, "later")
        block_survey_project(fake_lb, blocked)
        worker = capture_survey_worker(
            ledger, data_dir, harness, monkeypatch, at_capacity=False, max_runs=None if stop else 1
        )
        active_path = data_dir / "worker.active.json"
        during_drain = []

        def request_stop():
            (hold,) = json.loads(active_path.read_text())["leeboard_holds"]
            assert hold["task_id"] == held_id
            worker.stop_file.touch()

        def observe_drain():
            active = json.loads(active_path.read_text())
            assert len(active["children"]) == 1
            during_drain.append(active["leeboard_holds"])

        if stop:
            harness.hooks[1] = request_stop
        harness.hooks[2 if stop else 1] = observe_drain

        result = worker.run()

        assert during_drain == [[]]
        assert result.stopped is stop
        assert [row["task_id"] for row in result.outcomes] == [first.task_id]
        assert [call["argv"] for call in fake_lb.calls()] == [
            ["check", "--blocks", "helmraiser-run", "--cwd", str(project), "--json"]
            for project in (tmp_project, blocked)
        ]

    @pytest.mark.parametrize("publish_fails", [False, True])
    def test_leeboard_survey_decision_failure_clears_rows(
        self, ledger, data_dir, harness, tmp_path, monkeypatch, fake_lb, capsys, publish_fails
    ):
        project = tmp_path / "blocked"
        queue_real(ledger, project, "later")
        block_survey_project(fake_lb, project)
        worker = capture_survey_worker(ledger, data_dir, harness, monkeypatch, at_capacity=True)
        active_path = data_dir / "worker.active.json"
        assert worker._fill() == 0
        assert json.loads(active_path.read_text())["leeboard_holds"]
        real_decide = admission.decide

        def decide(*args, **kwargs):
            if kwargs.get("survey") and kwargs.get("gate") is not None:
                raise RuntimeError("survey read failed")
            return real_decide(*args, **kwargs)

        def write_status(*args):
            raise RuntimeError("status write failed")

        monkeypatch.setattr(admission, "decide", decide)
        if publish_fails:
            monkeypatch.setattr(supervisor, "write_status", write_status)

        assert worker._fill() == 0

        assert json.loads(active_path.read_text())["leeboard_holds"] == []
        assert worker.backoff == {}
        logged = events(capsys.readouterr().out)
        assert {"leeboard_survey_error": "survey read failed"} in logged
        if publish_fails:
            assert {"leeboard_survey_publish_error": "status write failed"} in logged

    def test_leeboard_survey_check_failure_discards_partial_result(
        self, ledger, data_dir, harness, tmp_path, monkeypatch, fake_lb, capsys
    ):
        blocked = tmp_path / "blocked"
        blocked_id = queue_real(ledger, blocked, "blocked")
        broken = tmp_path / "broken"
        queue_real(ledger, broken, "first")
        queue_real(ledger, broken, "second")
        block_survey_project(fake_lb, blocked)
        worker = capture_survey_worker(ledger, data_dir, harness, monkeypatch, at_capacity=True)
        active_path = data_dir / "worker.active.json"
        assert worker._fill() == 0
        (previous,) = json.loads(active_path.read_text())["leeboard_holds"]
        assert previous["task_id"] == blocked_id
        real_check = leeboard.check_hold
        attempts = []

        def check_hold(project):
            attempts.append(project)
            if project == broken:
                raise RuntimeError("broken Leeboard check")
            return real_check(project)

        with monkeypatch.context() as patch:
            patch.setattr(leeboard, "check_hold", check_hold)
            harness.now += 1
            assert worker._fill() == 0

        assert sorted(attempts) == [blocked, broken]
        assert worker.backoff == {}
        assert json.loads(active_path.read_text())["leeboard_holds"] == []
        assert {"leeboard_survey_error": "broken Leeboard check"} in events(capsys.readouterr().out)

        harness.now += 1
        assert worker._fill() == 0
        assert json.loads(active_path.read_text())["leeboard_holds"] == [
            {**previous, "checked_at": harness.now}
        ]


def break_project_toml(project: Path) -> Path:
    path = project / ".helmraiser" / "project.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[[services]]\nname = "db"\nimage = "postgres:16"\nport_mapping = 1\n')
    return path


class TestProjectErrors:
    def test_sibling_success_does_not_clear_error_or_allow_scout(
        self, ledger, data_dir, harness, tmp_path, monkeypatch
    ):
        for id in ("a", "b"):
            spec = make_spec(tmp_path, id, paths=(f"{id}/**",))
            ledger.upsert_task(spec, render_task(spec))
        harness.run_config = {"max_runs_per_project": 2}
        instance = Supervisor(
            ledger=ledger,
            data_dir=data_dir,
            scope=ProjectScope.of(),
            max_parallel=3,
            watch=True,
            max_runs=None,
            poll_s=1,
            stop_file=data_dir / "worker.stop",
            spawn=harness.spawn,
            decide=walk(ledger, config=harness.run_config),
            notify=lambda row: None,
            as_json=True,
            controller=FakeController(),
            clock=harness.clock,
            wall_clock=harness.clock,
            run_config=harness.run_config,
            scout_config=TestScoutSupervisor().config(tmp_path),
            spawn_scout=harness.spawn_scout,
        )
        monkeypatch.setattr(supervisor, "scout_gate", lambda *args, **kwargs: None)
        instance._fill()
        assert len(instance.children) == 2
        assert not harness.scout_spawned
        one, two = instance.children
        harness.now = 1
        one.process.finish_at = 1
        one.process.finish = lambda: 1
        instance._reap()
        assert ledger.get_run(one.run_id)["status"] == "failed"
        assert instance.errors[str(tmp_path)]["stage"] == "run"
        assert instance._fill_scouts() == 0
        harness.now = 5
        instance._reap()
        assert ledger.get_run(two.run_id)["status"] == "landed"
        assert str(tmp_path) in instance.errors
        assert instance.backoff[str(tmp_path)] > harness.now
        harness.now = 302
        spec = make_spec(tmp_path, "later", paths=("later/**",))
        ledger.upsert_task(spec, render_task(spec))
        assert instance._fill() == 1
        harness.now = 307
        instance._reap()
        assert str(tmp_path) not in instance.errors

    def test_an_invalid_project_toml_holds_only_its_project_and_is_reported_once(
        self,
        ledger: Ledger,
        data_dir: Path,
        harness: Harness,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        """The 2026-09-30 incident: a project's project.toml gained a key the worker's
        code did not know, and the whole worker died."""
        a, b = tmp_path / "a", tmp_path / "b"
        queue_real(ledger, a, "a1")
        b1 = queue_real(ledger, b, "b1")
        broken = break_project_toml(a)
        (data_dir / "worker.json").write_text(json.dumps({"pid": os.getpid()}))
        config = configured_test_config()
        alerts: list[str] = []
        seen: list[dict[str, Any]] = []
        harness.hooks[10] = lambda: seen.append(
            json.loads((data_dir / "worker.active.json").read_text())
        )
        harness.hooks[200] = broken.unlink  # fixed; tried again after the backoff
        harness.hooks[500] = lambda: (data_dir / "worker.stop").write_text("stop\n")

        result, _ = supervise(
            ledger,
            data_dir,
            harness,
            watch=True,
            poll_s=60.0,
            decide=lambda scope, exclude: admission.decide(
                ledger, config, scope, exclude=exclude, no_caps=True
            ),
            alert=alerts.append,
        )

        spawned = [(entry["project"], entry["at"]) for entry in harness.spawned]
        assert spawned[0] == (str(b), 0.0)
        assert spawned[1][0] == str(a) and spawned[1][1] >= PROJECT_ERROR_BACKOFF_S
        assert ledger.get_task(b1)["status"] == "landed" and len(result.outcomes) == 2
        errors = [
            e["project_error"] for e in events(capsys.readouterr().out) if "project_error" in e
        ]
        assert {e["project"] for e in errors} == {str(a)}
        assert errors[0]["stage"] == "task"
        assert "unknown key(s) port_mapping" in errors[0]["error"]
        assert alerts == [f"a: {errors[0]['error']}"]  # once, however often it recurs
        (during,) = seen
        assert [(e["project"], e["stage"]) for e in during["errors"]] == [(str(a), "task")]
        after = json.loads((data_dir / "worker.active.json").read_text())
        assert after["errors"] == []  # the project works again

    def test_a_distinct_error_is_notified_again(
        self, ledger: Ledger, data_dir: Path, harness: Harness, tmp_path: Path
    ):
        a = tmp_path / "a"
        queue(ledger, a, "a1")
        messages = iter(["first problem", "second problem"])
        alerts: list[str] = []
        harness.hooks[700] = lambda: (data_dir / "worker.stop").write_text("stop\n")

        def skip(row: dict[str, Any]) -> tuple[dict[str, Any], str] | None:
            raise ValueError(next(messages, "second problem"))

        supervise(ledger, data_dir, harness, watch=True, skip=skip, alert=alerts.append)

        assert alerts == ["a: ValueError: first problem", "a: ValueError: second problem"]
        assert harness.spawned == []

    def test_a_failing_reconcile_is_reported_per_project(
        self,
        ledger: Ledger,
        data_dir: Path,
        harness: Harness,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ):
        a, b = str(tmp_path / "a"), str(tmp_path / "b")
        ledger.create_run(run_row("ghost-a", queue(ledger, Path(a), "a1"), a))
        ledger.create_run(run_row("ghost-b", queue(ledger, Path(b), "b1"), b))
        real = supervisor.find_phantom_runs

        def find(ledger: Ledger, scope: ProjectScope | None = None, **kwargs: Any) -> Any:
            if scope is not None and scope.matches(a):
                raise OSError("state.db is unreadable")
            return real(ledger, scope, **kwargs)

        monkeypatch.setattr(supervisor, "find_phantom_runs", find)

        supervise(ledger, data_dir, harness)

        assert ledger.get_run("ghost-a")["status"] == "running"
        assert ledger.get_run("ghost-b")["status"] == "failed"
        lines = events(capsys.readouterr().out)
        (error,) = [e["project_error"] for e in lines if "project_error" in e]
        assert error["project"] == a and error["stage"] == "reconcile"
        assert error["error"] == "OSError: state.db is unreadable"

    def test_a_child_that_fails_without_a_run_is_a_project_error(
        self, ledger: Ledger, data_dir: Path, harness: Harness, tmp_path: Path
    ):
        a = str(tmp_path / "a")
        queue(ledger, Path(a), "a1")
        harness.no_run.add(a)
        alerts: list[str] = []
        harness.hooks[400] = lambda: (data_dir / "worker.stop").write_text("stop\n")

        supervise(ledger, data_dir, harness, watch=True, alert=alerts.append)

        assert len(harness.spawned) == 2 and alerts == ["a: nothing to run"]

    def test_a_spawn_that_raises_holds_only_its_project(
        self, ledger: Ledger, data_dir: Path, harness: Harness, tmp_path: Path
    ):
        a, b = str(tmp_path / "a"), str(tmp_path / "b")
        queue(ledger, Path(a), "a1", "critical")
        queue(ledger, Path(b), "b1")
        alerts: list[str] = []

        def spawn(project: str, output: Path) -> FakeChild:
            if project == a:
                raise OSError("no such interpreter")
            return harness.spawn(project, output)

        result, _ = supervise(ledger, data_dir, harness, spawn=spawn, alert=alerts.append)

        assert [entry["project"] for entry in harness.spawned] == [b]
        assert alerts == ["a: OSError: no such interpreter"] and len(result.outcomes) == 1
        assert not any((data_dir / "worker-children").iterdir())


OLD = CodeVersion(commit="a" * 40, tree="1" * 40)
NEW = CodeVersion(commit="b" * 40, tree="2" * 40)


class Execed(Exception):
    """Stands in for ``os.execv``: the supervisor's loop never continues after it."""


class FakeCode:
    """The installed code's version, and a fake re-exec that records when it ran."""

    def __init__(self, harness: Harness, problem: str | None = None):
        self.harness = harness
        self.version = OLD
        self.problem = problem
        self.execs: list[dict[str, Any]] = []

    def __call__(self) -> CodeVersion:
        return self.version

    def reexec(self, new: CodeVersion, announce: Callable[[], None]) -> str:
        self.execs.append(
            {"at": self.harness.now, "alive": len(self.harness.alive()), "to": new.commit}
        )
        if self.problem is not None:
            return self.problem
        announce()
        raise Execed


class TestRestartOnNewCode:
    @pytest.mark.parametrize("restart", ["success", "failure", "failure after deadline"])
    def test_reaps_notes_before_exec_and_only_publishes_on_failure(
        self, ledger, data_dir, harness, report_writes, tmp_path, monkeypatch, restart
    ):
        harness.adopt_waits(monkeypatch)
        project = tmp_path / "a"
        queue(ledger, project, "a1", "critical")
        queue(ledger, tmp_path / "b", "b1")
        code = FakeCode(harness, problem=None if restart == "success" else "exec failed")
        after_deadline = restart == "failure after deadline"
        original = [("projects", NOW), ("overview", NOW)]

        def change_code():
            code.version = NEW
            if after_deadline:
                harness.now = 1200.0
                harness.children[0].finish_at = 1205.0

        def reexec(new, announce):
            (child,) = harness.note_passes
            assert child.calls == ["terminate", ("wait", 10.0)]
            assert child.code == -signal.SIGTERM and not child.output.parent.exists()
            handoff = json.loads(os.environ[supervisor.RESTART_CHILDREN_ENV])
            (entry,) = handoff["children"]
            assert entry["kind"] == "run" and entry["pid"] == harness.children[0].pid
            assert report_writes == (original if after_deadline else [])
            return code.reexec(new, announce)

        options = {
            "watch": True,
            "max_parallel": 1,
            "poll_s": 5.0,
            "code_version": code,
            "wall_clock": lambda: NOW + harness.now,
            "spawn_structure_notes": harness.spawn_structure_notes,
        }
        harness.duration = 10.0
        harness.hooks[2] = change_code
        harness.hooks[30] = lambda: setattr(harness, "now", 3601.0)  # same UTC date, another sweep
        harness.hooks[31] = lambda: (data_dir / "worker.stop").touch()
        worker, _ = make_supervisor(ledger, data_dir, harness, reexec=reexec, **options)
        if restart == "success":
            with pytest.raises(Execed):
                worker.run()
            assert report_writes == [] and len(harness.note_passes) == 1
            new_timestamp = NOW + harness.now

            def finish_new_pass():
                _, child = harness.note_passes
                child.code = 0

            harness.hooks[6] = finish_new_pass
            result, _ = supervise(
                ledger,
                data_dir,
                harness,
                children=supervisor.restore_children(data_dir),
                reexec=code.reexec,
                running_code=NEW,
                **options,
            )
            assert report_writes == [("projects", new_timestamp), ("overview", new_timestamp)]
            assert len(harness.note_passes) == 2
        else:
            result = worker.run()
            assert report_writes == original and len(harness.note_passes) == 1
            assert not supervisor.read_restart_children(data_dir)
        assert len(code.execs) == 1 and result.stopped and len(result.outcomes) == 2
        assert [entry["project"] for entry in harness.spawned] == [
            str(project),
            str(tmp_path / "b"),
        ]
        assert all(not child.output.parent.exists() for child in harness.note_passes)

    @pytest.mark.parametrize("stop_during", ["wait", "reexec", "publication"])
    def test_stop_during_restart_prevents_new_work(
        self, ledger, data_dir, harness, report_writes, tmp_path, monkeypatch, stop_during
    ):
        running = queue(ledger, tmp_path / "running", "first")
        code = FakeCode(harness, problem="exec failed")

        def reexec(new, announce):
            if stop_during == "reexec":
                worker.stop_file.touch()
            return code.reexec(new, announce)

        worker, _ = make_supervisor(
            ledger,
            data_dir,
            harness,
            watch=True,
            poll_s=1,
            code_version=code,
            reexec=reexec,
            wall_clock=lambda: NOW,
            spawn_structure_notes=harness.spawn_structure_notes,
        )

        def change_code():
            code.version = NEW
            queue(ledger, tmp_path / "waiting", "second")
            (child,) = harness.note_passes
            if stop_during == "wait":
                wait = child.wait

                def request_stop(timeout=None):
                    worker.stop_file.touch()
                    return wait(timeout)

                monkeypatch.setattr(child, "wait", request_stop)
            elif stop_during == "publication":
                overview = progress_write.write_progress_overview

                def stop_at_overview(*args, **kwargs):
                    worker.stop_file.touch()
                    return overview(*args, **kwargs)

                monkeypatch.setattr(progress_write, "write_progress_overview", stop_at_overview)

        harness.hooks[1] = change_code
        result = worker.run()

        assert result.stopped and not worker.stop_file.exists()
        assert len(code.execs) == (0 if stop_during == "wait" else 1)
        assert not supervisor.read_restart_children(data_dir)
        assert supervisor.RESTART_CHILDREN_ENV not in os.environ
        assert report_writes == (
            [("projects", NOW), ("overview", NOW)] if stop_during == "publication" else []
        )
        assert [entry["task_id"] for entry in harness.spawned] == [running]
        assert [outcome["task_id"] for outcome in result.outcomes] == [running]
        (child,) = harness.note_passes
        assert child.calls == ["terminate", ("wait", 10.0)] and not child.output.parent.exists()

    @pytest.mark.parametrize("parallel", [2, 3])
    def test_reexecs_immediately_with_running_children(
        self,
        ledger: Ledger,
        data_dir: Path,
        harness: Harness,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        parallel: int,
    ):
        harness.duration = 50.0
        harness.adopt_waits(monkeypatch)
        monkeypatch.setenv("HELMRAISER_CODE_SNAPSHOT", OLD.commit)
        for name in "ab":
            queue(ledger, tmp_path / name, f"{name}1")
        queue(ledger, tmp_path / "a", "a2")
        (data_dir / "worker.json").write_text(json.dumps({"pid": os.getpid()}))
        code = FakeCode(harness)
        alerts: list[str] = []
        harness.hooks[10] = lambda: (
            setattr(code, "version", NEW),
            queue(ledger, tmp_path / "c", "c1", "critical"),
        )

        with pytest.raises(Execed):
            supervise(
                ledger,
                data_dir,
                harness,
                watch=True,
                max_parallel=parallel,
                poll_s=5.0,
                code_version=code,
                reexec=code.reexec,
                alert=alerts.append,
            )

        # Re-exec happens in the change-detection tick, before any more dispatch.
        assert [entry["project"] for entry in harness.spawned] == [
            str(tmp_path / "a"),
            str(tmp_path / "b"),
        ]
        ((execed),) = code.execs
        assert execed == {"alive": 2, "at": 10.0, "to": NEW.commit}
        assert alerts == ["worker restarted on new code (aaaaaaaa → bbbbbbbb)"]
        lines = events(capsys.readouterr().out)
        changed = [e["code_changed"] for e in lines if "code_changed" in e]
        assert changed == [{"from": OLD.commit, "to": NEW.commit, "running": 2}]
        assert {"restarting": {"from": OLD.commit, "to": NEW.commit}} in lines
        record = json.loads((data_dir / "worker.json").read_text())
        assert record["pid"] == os.getpid() and "exit" not in record
        assert record["restarted"]["from"] == OLD.commit
        assert record["restarted"]["to"] == NEW.commit
        handoff = record["restart_children"]
        assert len(handoff) == 2
        assert all(c["code_commit"] == OLD.commit and c["kind"] == "run" for c in handoff)
        assert [c["start_token"] for c in handoff] == ["1000", "1001"]
        adopted = supervisor.restore_children(data_dir)
        harness.duration = 5.0
        harness.hooks[100] = lambda: (data_dir / "worker.stop").write_text("stop\n")
        result, notices = supervise(
            ledger,
            data_dir,
            harness,
            children=adopted,
            watch=True,
            max_parallel=parallel,
            poll_s=5.0,
            code_version=code,
            reexec=code.reexec,
            running_code=NEW,
        )
        c_start = next(e["at"] for e in harness.spawned if e["project"] == str(tmp_path / "c"))
        assert c_start == (10.0 if parallel == 3 else 50.0)
        assert (
            next(e["at"] for e in harness.spawned if e.get("task_id", "").endswith(":a2")) == 50.0
        )
        assert len(result.outcomes) == len(notices) == 4
        assert len(code.execs) == 1
        finished = [e["finished"] for e in events(capsys.readouterr().out) if "finished" in e]
        assert len(finished) == 4
        assert all(not Path(c["output"]).exists() for c in handoff)

    def test_starts_from_the_running_snapshot_not_head(
        self, ledger: Ledger, data_dir: Path, harness: Harness
    ):
        """A worker on the snapshot of OLD restarts when HEAD is already NEW: the
        commit it runs is the snapshot's, not whatever HEAD is when it starts."""
        code = FakeCode(harness)
        code.version = NEW

        with pytest.raises(Execed):
            supervise(
                ledger,
                data_dir,
                harness,
                watch=True,
                poll_s=5.0,
                code_version=code,
                reexec=code.reexec,
                running_code=OLD,
            )

        ((execed),) = code.execs
        assert execed["to"] == NEW.commit

    def test_a_docs_only_commit_does_not_restart(
        self, ledger: Ledger, data_dir: Path, harness: Harness, tmp_path: Path
    ):
        queue(ledger, tmp_path / "a", "a1")
        code = FakeCode(harness)
        harness.hooks[3] = lambda: setattr(code, "version", CodeVersion("c" * 40, OLD.tree))
        harness.hooks[60] = lambda: (data_dir / "worker.stop").write_text("stop\n")

        supervise(
            ledger, data_dir, harness, watch=True, poll_s=5.0, code_version=code, reexec=code.reexec
        )

        assert code.execs == []

    def test_new_code_that_does_not_import_keeps_the_old_worker_serving(
        self,
        ledger: Ledger,
        data_dir: Path,
        harness: Harness,
        tmp_path: Path,
    ):
        harness.duration = 20.0
        queue(ledger, tmp_path / "a", "a1")
        queue(ledger, tmp_path / "b", "b1")
        code = FakeCode(harness, problem="the new code does not import: SyntaxError: bad")
        alerts: list[str] = []
        harness.hooks[2] = lambda: setattr(code, "version", NEW)
        harness.hooks[200] = lambda: (data_dir / "worker.stop").write_text("stop\n")

        result, _ = supervise(
            ledger,
            data_dir,
            harness,
            watch=True,
            max_parallel=1,
            poll_s=5.0,
            code_version=code,
            reexec=code.reexec,
            alert=alerts.append,
        )

        assert code.execs == [{"at": 5.0, "alive": 1, "to": NEW.commit}]
        assert "HELMRAISER_RESTART_CHILDREN" not in os.environ
        assert not supervisor.read_restart_children(data_dir)  # failed handoff cleared
        assert [entry["project"] for entry in harness.spawned] == [
            str(tmp_path / "a"),
            str(tmp_path / "b"),
        ]
        assert harness.spawned[1]["at"] >= 20.0 and len(result.outcomes) == 2
        assert alerts == [
            "worker not restarted on new code (bbbbbbbb): "
            "the new code does not import: SyntaxError: bad"
        ]

    def test_stop_wins_over_code_change(self, ledger, data_dir, harness, tmp_path):
        queue(ledger, tmp_path / "a", "a1")
        harness.duration = 20
        code = FakeCode(harness)
        harness.hooks[5] = lambda: (
            setattr(code, "version", NEW),
            (data_dir / "worker.stop").write_text("stop"),
        )
        result, _ = supervise(
            ledger, data_dir, harness, watch=True, poll_s=5, code_version=code, reexec=code.reexec
        )
        assert result.stopped and harness.now == 20
        assert code.execs == []

    def test_announce_then_exec_failure_clears_handoff(
        self, ledger, data_dir, harness, tmp_path, capsys
    ):
        queue(ledger, tmp_path / "a", "a1")
        (data_dir / "worker.json").write_text(json.dumps({"pid": os.getpid()}))
        code = FakeCode(harness)
        harness.duration = 20
        harness.hooks[5] = lambda: setattr(code, "version", NEW)
        harness.hooks[30] = lambda: (data_dir / "worker.stop").write_text("stop")

        def fail(new, announce):
            assert len(supervisor.read_restart_children(data_dir)) == 1
            announce()
            return "exec failed"

        result, _ = supervise(
            ledger, data_dir, harness, watch=True, poll_s=5, code_version=code, reexec=fail
        )
        assert result.stopped and len(result.outcomes) == 1
        record = json.loads((data_dir / "worker.json").read_text())
        assert record["restart_children"] is None
        assert record["restarted"]["to"] == NEW.commit
        assert len([e for e in events(capsys.readouterr().out) if "restart_failed" in e]) == 1

    def test_code_version_follows_the_package_tree_not_head(
        self, tmp_path: Path, git_init: Any, monkeypatch: pytest.MonkeyPatch
    ):
        repo = tmp_path / "repo"
        package = repo / "src" / "helmraiser"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        git_init(repo)

        def commit(path: Path, text: str) -> None:
            path.write_text(text)
            for args in (["add", "-A"], ["commit", "-q", "-m", path.name]):
                subprocess.run(["git", "-C", str(repo), *args], check=True)

        first = supervisor.code_version(repo)
        commit(repo / "README.md", "docs\n")
        docs = supervisor.code_version(repo)
        commit(package / "__init__.py", "X = 1\n")
        code = supervisor.code_version(repo)
        (package / "__init__.py").write_text("X = 'uncommitted'\n")  # never counts

        assert first is not None and docs is not None and code is not None
        assert docs.commit != first.commit and docs.tree == first.tree
        assert code.tree != first.tree
        assert supervisor.code_version(repo) == code
        assert supervisor.code_version(repo, first.commit) == first
        assert supervisor.code_version(tmp_path) is None  # not a git checkout
        # By default: the checkout HELMRAISER_SOURCE_REPO names (a worker on a snapshot).
        monkeypatch.setenv("HELMRAISER_SOURCE_REPO", str(repo))
        assert supervisor.code_version() == code


class TestAdoptionAcrossRestarts:
    @pytest.mark.parametrize("scout_result", ["succeeded", "failed", "missing"])
    def test_adopted_run_and_requested_scout_keep_slots_and_stop_gracefully(
        self, ledger, data_dir, harness, tmp_path, monkeypatch, capsys, scout_result
    ):
        run_project, scout_project, other = (tmp_path / name for name in ["run", "scout", "other"])
        queue(ledger, run_project, "run1")
        ledger.request_scouts([scout_project])
        request_id = ledger.list_scout_requests()[0]["id"]
        config = TestScoutSupervisor().config(scout_project)
        monkeypatch.setattr(supervisor, "scout_gate", lambda *args, **kwargs: None)
        monkeypatch.setenv("HELMRAISER_CODE_SNAPSHOT", OLD.commit)
        harness.duration = 50
        harness.scout_drafts[str(scout_project)] = 2 if scout_result == "succeeded" else 0
        if scout_result == "failed":
            harness.scout_fail.add(str(scout_project))
        harness.adopt_waits(monkeypatch)
        code = FakeCode(harness)
        harness.hooks[5] = lambda: setattr(code, "version", NEW)
        (data_dir / "worker.json").write_text(json.dumps({"pid": os.getpid()}))
        with pytest.raises(Execed):
            supervise(
                ledger,
                data_dir,
                harness,
                watch=True,
                poll_s=5,
                code_version=code,
                reexec=code.reexec,
                scout_config=config,
                spawn_scout=harness.spawn_scout,
            )
        assert code.execs == [{"at": 5.0, "alive": 2, "to": NEW.commit}]
        adopted = supervisor.restore_children(data_dir)
        scout = next(c for c in adopted if c.kind == "scout")
        assert scout.request_id == request_id
        assert scout.code_commit == OLD.commit
        if scout_result == "missing":
            harness.children[1].finish = lambda: 1
        # Work queued after exec must not take either occupied project or a full slot.
        queue(ledger, run_project, "run2")
        queue(ledger, scout_project, "scout-task")
        queue(ledger, other, "other-task")
        observed = []
        harness.hooks[6] = lambda: observed.append(
            json.loads((data_dir / "worker.active.json").read_text())
        )
        harness.hooks[10] = lambda: (data_dir / "worker.stop").write_text("stop")
        alerts = []
        result, notices = supervise(
            ledger,
            data_dir,
            harness,
            children=adopted,
            watch=True,
            poll_s=5,
            # Even a reduced limit/excluded project must retain already running children.
            max_parallel=1,
            scope=ProjectScope.of(None, [scout_project]),
            code_version=code,
            reexec=code.reexec,
            running_code=NEW,
            scout_config=config,
            spawn_scout=harness.spawn_scout,
            alert=alerts.append,
        )
        assert result.stopped and harness.now == 50
        assert len(harness.spawned) == len(harness.scout_spawned) == 1
        assert len(notices) == 1
        assert len(observed[0]["children"]) == 2
        record = json.loads((data_dir / "worker.json").read_text())
        assert record["exit"]["reason"] == "stopped"
        lines = events(capsys.readouterr().out)
        finished = [e["scout_finished"] for e in lines if "scout_finished" in e]
        assert len(finished) == 1 and finished[0]["scout_id"] == scout.scout_id
        assert len([e for e in lines if "finished" in e]) == 1
        assert not scout.output.exists()
        assert ledger.get_scout(scout.scout_id)["outcome"] == (
            "succeeded" if scout_result == "succeeded" else "failed"
        )
        assert alerts == (
            ["2 drafts for scout — helmraiser drafts"]
            if scout_result == "succeeded"
            else (
                ["scout: model failed"] if scout_result == "failed" else ["scout: scout exited (1)"]
            )
        )

    @pytest.mark.parametrize("cancelled", [True, False])
    def test_adopted_requested_scout_waiting_or_cancelled_is_not_failed(
        self, ledger, data_dir, harness, monkeypatch, cancelled, capsys
    ):
        child = TestHandoff().child(data_dir, "/scout", "scout")
        ledger.request_scouts([child.project])
        child.request_id = ledger.list_scout_requests()[0]["id"]
        if cancelled:
            ledger.cancel_scout_requests([child.project])
        else:
            child.output.parent.mkdir()
            child.output.write_text(json.dumps({"scout_waiting": True}) + "\n")
        monkeypatch.setattr(supervisor, "_read_child_stat", lambda pid: None)
        alerts = []
        supervise(ledger, data_dir, harness, children=[child], alert=alerts.append)
        assert ledger.get_scout(child.scout_id) is None
        assert alerts == []
        assert len([e for e in events(capsys.readouterr().out) if "scout_finished" in e]) == 1

    def test_second_restart_preserves_original_child_metadata(
        self, ledger, data_dir, harness, tmp_path, monkeypatch, capsys
    ):
        queue(ledger, tmp_path / "run", "task")
        harness.duration = 50
        harness.adopt_waits(monkeypatch)
        monkeypatch.setenv("HELMRAISER_CODE_SNAPSHOT", OLD.commit)
        code = FakeCode(harness)
        harness.hooks[5] = lambda: setattr(code, "version", NEW)
        with pytest.raises(Execed):
            supervise(
                ledger,
                data_dir,
                harness,
                watch=True,
                poll_s=5,
                code_version=code,
                reexec=code.reexec,
            )
        first = supervisor.restore_children(data_dir)
        original = first[0].restart_dict()
        monkeypatch.setenv("HELMRAISER_CODE_SNAPSHOT", NEW.commit)
        newer = CodeVersion("c" * 40, "3" * 40)
        harness.hooks[10] = lambda: setattr(code, "version", newer)
        with pytest.raises(Execed):
            supervise(
                ledger,
                data_dir,
                harness,
                children=first,
                watch=True,
                poll_s=5,
                code_version=code,
                reexec=code.reexec,
                running_code=NEW,
            )
        second = supervisor.restore_children(data_dir)
        assert second[0].restart_dict() == original
        assert code.execs[-1] == {"at": 10.0, "alive": 1, "to": newer.commit}
        harness.hooks[20] = lambda: (data_dir / "worker.stop").write_text("stop")
        result, notices = supervise(ledger, data_dir, harness, children=second, watch=True)
        assert result.stopped and harness.now == 50
        assert len(notices) == 1 and len(harness.spawned) == 1
        assert len([e for e in events(capsys.readouterr().out) if "finished" in e]) == 1


# ── the CLI ───────────────────────────────────────────────────────────


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    config = configured_test_config()
    monkeypatch.setattr(commands, "load_config", lambda: config)
    return config


class FakeSupervisor:
    calls: list[dict[str, Any]] = []
    behaviour: Callable[[dict[str, Any]], None] | None = None

    def __init__(self, **kwargs: Any):
        FakeSupervisor.calls.append(kwargs)
        self.kwargs = kwargs

    def run(self) -> SupervisorResult:
        if FakeSupervisor.behaviour is not None:
            FakeSupervisor.behaviour(self.kwargs)
        return SupervisorResult()


@pytest.fixture
def fake_supervisor(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    FakeSupervisor.calls = []
    monkeypatch.setattr(supervisor, "Supervisor", FakeSupervisor)
    # ``work --watch`` would re-exec into a code snapshot (tests/cli/test_worker_snapshot.py)
    monkeypatch.setattr(commands, "_serve_from_snapshot", lambda base, *, as_json: None)
    monkeypatch.setattr(FakeSupervisor, "behaviour", None)
    return FakeSupervisor.calls


def work(*args: str, data_dir: Path) -> Any:
    return runner.invoke(app, ["work", *args, "--data-dir", str(data_dir)])


@pytest.fixture
def notices(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    sent: list[str] = []
    monkeypatch.setattr(commands, "_notify_text", lambda text, enabled: sent.append(text))
    return sent


class TestWorkerExit:
    """``work --watch`` as the recorded background worker never ends silently."""

    @pytest.fixture(autouse=True)
    def recorded(self, data_dir: Path) -> None:
        (data_dir / "worker.json").write_text(json.dumps({"pid": os.getpid(), "argv": []}))

    def record(self, data_dir: Path) -> dict[str, Any]:
        return json.loads((data_dir / "worker.json").read_text())

    def test_an_error_is_recorded_and_notified(
        self, data_dir: Path, config: dict, fake_pi: FakePi, fake_supervisor: list, notices: list
    ):
        def fail(kwargs: dict[str, Any]) -> None:
            raise sqlite3.DatabaseError("database disk image is malformed")

        FakeSupervisor.behaviour = fail

        result = work("--watch", "--json", data_dir=data_dir)

        assert result.exit_code == 1 and isinstance(result.exception, sqlite3.DatabaseError)
        ended = self.record(data_dir)["exit"]
        assert ended["reason"] == "error"
        assert ended["error"] == "DatabaseError: database disk image is malformed"
        assert notices == ["worker exited (error: DatabaseError: database disk image is malformed)"]

    def test_a_startup_failure_is_recorded(
        self, data_dir: Path, config: dict, fake_pi: FakePi, fake_supervisor: list, notices: list
    ):
        fake_pi.write_script({"version": ""})  # pi --version fails before the supervisor starts

        result = work("--watch", "--json", data_dir=data_dir)

        assert result.exit_code == 1 and fake_supervisor == []
        assert self.record(data_dir)["exit"]["error"] == "exit code 1; see the log"
        assert notices == ["worker exited (error: exit code 1; see the log)"]

    def test_sigterm_is_recorded_and_the_handler_restored(
        self, data_dir: Path, config: dict, fake_pi: FakePi, fake_supervisor: list, notices: list
    ):
        before = signal.getsignal(signal.SIGTERM)

        def terminated(kwargs: dict[str, Any]) -> None:
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler)
            handler(signal.SIGTERM, None)  # as the signal would, without sending one

        FakeSupervisor.behaviour = terminated

        result = work("--watch", "--json", data_dir=data_dir)

        assert result.exit_code == 143
        assert self.record(data_dir)["exit"]["error"] == "terminated by SIGTERM"
        assert notices == ["worker exited (error: terminated by SIGTERM)"]
        assert signal.getsignal(signal.SIGTERM) is before

    def test_a_stop_keeps_the_supervisors_record_and_sends_no_notice(
        self, data_dir: Path, config: dict, fake_pi: FakePi, fake_supervisor: list, notices: list
    ):
        def stopped(kwargs: dict[str, Any]) -> None:
            ended = {"at": "now", "reason": "stopped"}
            assert update_record(os.getpid(), {"exit": ended}, data_dir)

        FakeSupervisor.behaviour = stopped

        result = work("--watch", "--json", data_dir=data_dir)

        assert result.exit_code == 0, result.output
        assert self.record(data_dir)["exit"] == {"at": "now", "reason": "stopped"}
        assert notices == []

    def test_another_workers_record_is_left_alone(
        self, data_dir: Path, config: dict, fake_pi: FakePi, fake_supervisor: list, notices: list
    ):
        (data_dir / "worker.json").write_text(json.dumps({"pid": 1}))

        def fail(kwargs: dict[str, Any]) -> None:
            raise ValueError("boom")

        FakeSupervisor.behaviour = fail

        result = work("--watch", "--json", data_dir=data_dir)

        assert isinstance(result.exception, ValueError)
        assert self.record(data_dir) == {"pid": 1} and notices == []


class TestRestartWiring:
    @pytest.mark.parametrize(
        ("args", "flag", "enabled"),
        [
            (["--watch"], True, True),
            (["--watch"], False, False),
            (["--watch", "--max", "3"], True, False),
            (["--max-parallel", "2"], True, False),
        ],
    )
    def test_only_a_long_running_worker_restarts(
        self,
        data_dir: Path,
        config: dict,
        fake_pi: FakePi,
        fake_supervisor: list,
        args: list[str],
        flag: bool,
        enabled: bool,
        monkeypatch: pytest.MonkeyPatch,
    ):
        config["worker_restart_on_code_change"] = flag

        result = work(*args, "--json", data_dir=data_dir)

        assert result.exit_code == 0, result.output
        (call,) = fake_supervisor
        assert (call["code_version"] is supervisor.code_version) is enabled
        assert call["running_code"] is None  # the startup step is stubbed here
        calls: list[Any] = []
        monkeypatch.setattr(commands, "_reexec", lambda *a: calls.append(a) or "no")
        announce = lambda: None  # noqa: E731
        assert call["reexec"](NEW, announce) == "no"
        assert calls == [(NEW, announce, data_dir)]

    def test_reexec_execs_into_a_snapshot_of_the_new_commit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        calls: list[Any] = []
        monkeypatch.setenv("HELMRAISER_SOURCE_REPO", str(tmp_path / "checkout"))
        monkeypatch.setattr(
            commands, "exec_into", lambda *a: calls.append(a) or "exec failed: refused"
        )
        announce = lambda: None  # noqa: E731

        problem = commands._reexec(NEW, announce, tmp_path / "data")

        assert problem == "exec failed: refused"
        assert calls == [(NEW.commit, tmp_path / "checkout", tmp_path / "data", announce)]

    def test_reexec_without_a_checkout_stays(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(commands, "source_repo", lambda: None)
        problem = commands._reexec(NEW, lambda: None, Path("/nowhere"))
        assert problem == "the Helmraiser checkout is unknown"


class TestWorkCommand:
    @pytest.mark.parametrize("other", ["--once", "--dry-run"])
    @pytest.mark.parametrize("parallel", [["--watch"], ["--max-parallel", "2"]])
    def test_parallel_options_refuse_once_and_dry_run(
        self, data_dir: Path, config: dict, other: str, parallel: list[str]
    ):
        result = work(*parallel, other, "--json", data_dir=data_dir)
        assert result.exit_code == 2, result.output
        assert "cannot be combined" in json.loads(result.output)["error"]

    @pytest.mark.parametrize("interval", [None, 42])
    def test_max_parallel_and_poll_come_from_config(
        self, data_dir: Path, config: dict, fake_pi: FakePi, fake_supervisor: list, interval
    ):
        config.update(
            max_parallel_runs=3, worker_poll_seconds=5, worker_exclude_projects=["~/other-project"]
        )

        if interval is not None:
            config["base_sync_interval_seconds"] = interval
        result = work("--watch", "--json", data_dir=data_dir)

        assert result.exit_code == 0, result.output
        (call,) = fake_supervisor
        assert call["base_sync_interval_s"] == (300 if interval is None else interval)
        assert call["max_parallel"] == 3 and call["poll_s"] == 5.0 and call["watch"] is True
        assert call["scope"] == ProjectScope.of(None, [str(Path("~/other-project").expanduser())])
        assert call["stop_file"] == data_dir / "worker.stop" and call["max_runs"] is None
        final = json.loads(result.output.splitlines()[-1])
        assert final["runs"] == [] and final["summary"]["counts"]["landed"] == 0

    def test_cli_overrides_the_limit_and_the_scope(
        self, data_dir: Path, config: dict, fake_pi: FakePi, fake_supervisor: list
    ):
        config.update(max_parallel_runs=3, worker_exclude_projects=["/p1"])

        result = work(
            "--max-parallel", "5", "--project", "/p1", "--project", "/p2", data_dir=data_dir
        )

        assert result.exit_code == 0, result.output
        (call,) = fake_supervisor
        assert call["max_parallel"] == 5 and call["watch"] is False
        assert call["scope"] == ProjectScope.of(["/p1", "/p2"])
        assert call["spawn_structure_notes"] is None
        assert result.output.startswith("draining the queue: up to 5 run(s) at once")

    @pytest.mark.parametrize("limited", [False, True])
    def test_structure_note_worker_argv(
        self, data_dir, config, fake_pi, fake_supervisor, monkeypatch, limited
    ):
        config["worker_exclude_projects"] = ["/p1"]
        flags = ["--project", "/p2", "--project", "/p1"] if limited else []
        result = work("--watch", "--json", "--no-caps", *flags, data_dir=data_dir)
        assert result.exit_code == 0, result.output
        (call,) = fake_supervisor
        spawned = []
        sentinel = object()
        monkeypatch.setattr(
            commands, "_spawn_child", lambda argv, path: spawned.append((argv, path)) or sentinel
        )
        output = data_dir / "note-output.json"

        assert call["spawn_structure_notes"](output) is sentinel
        argv = [
            sys.executable,
            "-m",
            "helmraiser",
            "structure-note",
            "--pending",
            "--json",
            "--data-dir",
            str(data_dir),
        ]
        if limited:
            argv += ["--project", "/p1", "--project", "/p2"]
        assert spawned == [(argv, output)]

    def test_scout_supervisor_callback_uses_snapshot_process_environment(
        self,
        data_dir: Path,
        config: dict,
        fake_pi: FakePi,
        fake_supervisor: list,
        monkeypatch: pytest.MonkeyPatch,
    ):
        result = work("--watch", "--json", data_dir=data_dir)
        assert result.exit_code == 0, result.output
        (call,) = fake_supervisor
        spawned: list[tuple[list[str], Path]] = []
        sentinel = object()
        monkeypatch.setattr(
            commands,
            "_spawn_child",
            lambda argv, output: spawned.append((argv, output)) or sentinel,
        )
        output = data_dir / "child.jsonl"

        assert call["spawn_scout"]("/repo", output, "scout-id", 17) is sentinel
        assert spawned == [
            (
                commands._scout_child_argv(
                    "/repo", data_dir=data_dir, scout_id="scout-id", request_id=17
                ),
                output,
            )
        ]
        assert call["scout_config"] is config

    @pytest.mark.parametrize("no_caps", [False, True])
    def test_batch_job_worker_wiring(
        self, ledger, data_dir, config, fake_pi, fake_supervisor, monkeypatch, no_caps
    ):
        job_id = queue_batch(ledger)
        spawned = []
        sentinel = object()
        output = data_dir / "batch-child.jsonl"
        monkeypatch.setattr(
            commands, "_spawn_child", lambda argv, path: spawned.append((argv, path)) or sentinel
        )

        def exercise(call):
            assert call["no_caps"] is no_caps
            assert call["decide"](call["scope"], ()).next_batch == ledger.get_batch_job(job_id)
            assert call["survey_holds"](call["scope"], 0).next_batch is None
            assert call["spawn_batch"](job_id, output) is sentinel

        FakeSupervisor.behaviour = exercise
        flags = ["--no-caps"] if no_caps else []
        result = work("--watch", "--json", *flags, data_dir=data_dir)

        assert result.exit_code == 0, result.output
        assert len(fake_supervisor) == 1
        argv = [
            sys.executable,
            "-m",
            "helmraiser",
            "batch",
            "run",
            job_id,
            "--json",
            "--data-dir",
            str(data_dir),
        ]
        assert spawned == [(argv + flags, output)]
        assert json.loads(result.output.splitlines()[-1])["runs"] == []

    def test_batch_job_worker_reloads_stop_at_for_resume_and_admission(
        self, ledger, data_dir, harness, fake_pi, fake_supervisor, monkeypatch
    ):
        config = configured_test_config()
        config["subscriptions"] = {"a": {"stop_at": 0.95}}
        save_config(config)
        monkeypatch.setattr(admission, "live_for", lambda *args: {})
        monkeypatch.setattr(admission, "usage", lambda *a, **kw: {"a": {"5h": {"fraction": 0.8}}})
        result = work("--watch", "--max-parallel", "1", "--json", data_dir=data_dir)
        assert result.exit_code == 0, result.output
        (options,) = fake_supervisor
        instance = Supervisor(
            **{**options, "spawn_batch": harness.spawn_batch, "spawn_structure_notes": None}
        )

        first = queue_batch(ledger, priority="critical")
        queued = queue_batch(ledger, 2)
        other = queue_batch(ledger, 3, provider="b", priority="low")
        assert instance._fill() == 1
        assert [entry["job_id"] for entry in harness.batch_spawned] == [first]

        # A newly started batch run reads the tighter cap and pauses its claim.
        config["subscriptions"]["a"]["stop_at"] = 0.75
        save_config(config)
        child = harness.children[0]
        assert ledger.claim_batch_job(first, child.pid)
        assert ledger.move_batch_job(first, "paused", from_=["running"], pause_kind="usage")
        child.finish = lambda: 0
        harness.now += harness.duration
        assert instance._reap()
        assert instance._fill() == 1
        assert ledger.get_batch_job(first)["status"] == "paused"
        assert ledger.get_batch_job(queued)["status"] == "queued"
        assert [entry["job_id"] for entry in harness.batch_spawned] == [first, other]

        config["subscriptions"]["a"]["stop_at"] = 0.85
        save_config(config)
        harness.now += harness.duration
        assert instance._reap()
        assert instance._fill() == 1
        assert ledger.get_batch_job(first)["status"] == "queued"
        assert [entry["job_id"] for entry in harness.batch_spawned] == [first, other, first]

    @pytest.mark.parametrize(
        "contents", [b'{"subscriptions":', b'{"subscriptions": null}', b"[]", None]
    )
    def test_batch_job_worker_defers_pass_without_writing_invalid_config(
        self, ledger, data_dir, harness, fake_pi, fake_supervisor, monkeypatch, capsys, contents
    ):
        config = configured_test_config()
        config["subscriptions"] = {"a": {"stop_at": 0.75}}
        save_config(config)
        result = work("--watch", "--json", data_dir=data_dir)
        assert result.exit_code == 0, result.output
        (options,) = fake_supervisor
        instance = Supervisor(
            **{**options, "spawn_batch": harness.spawn_batch, "spawn_structure_notes": None}
        )
        subscriptions = instance.run_config["subscriptions"]
        job_id = queue_batch(ledger)
        assert ledger.move_batch_job(job_id, "paused", pause_kind="usage")
        paused = ledger.get_batch_job(job_id)
        monkeypatch.setattr(admission, "live_for", lambda *args: {})
        monkeypatch.setattr(
            admission, "usage", lambda *args, **kwargs: {"a": {"5h": {"fraction": 0.8}}}
        )
        path = config_module.CONFIG_FILE
        if contents is None:
            path.unlink()
        else:
            path.write_bytes(contents)

        spawned = instance._fill()

        if contents is None:
            assert not path.exists()
        else:
            assert path.read_bytes() == contents
        assert instance.run_config["subscriptions"] is subscriptions
        assert ledger.get_batch_job(job_id) == paused
        assert spawned == 0 and harness.batch_spawned == []
        overview, event = events(capsys.readouterr().out)
        assert event["scheduling_error"]
        day = instance.last_progress_date - timedelta(days=1)
        assert overview == {
            "project": None,
            "progress_written": [
                str(data_dir / f"reports/overview-{day}.html"),
                str(data_dir / "reports/index.html"),
            ],
        }

    def test_child_argv(self, tmp_path: Path):
        argv = commands._child_argv("/p1", data_dir=tmp_path, no_caps=True)
        assert argv[:3] == [sys.executable, "-m", "helmraiser"]
        assert argv[3:8] == ["work", "--once", "--json", "--supervised", "--no-notify"]
        assert argv[argv.index("--project") + 1] == "/p1"
        assert argv[argv.index("--data-dir") + 1] == str(tmp_path)
        assert "--no-caps" in argv

    def test_run_notice(self):
        outcome = {"task_id": "p:t", "status": "awaiting_approval", "cost_usd": 0.5, "minutes": 3}
        assert commands._run_notice(outcome) == "p:t: awaiting approval — $0.50, 3 min"

    def test_a_supervised_child_leaves_the_stop_request_to_its_supervisor(
        self, data_dir: Path, config: dict, fake_pi: FakePi, tmp_project: Path
    ):
        (data_dir / "worker.stop").write_text("stop\n")

        result = work("--once", "--json", "--supervised", data_dir=data_dir)

        assert result.exit_code == 0, result.output
        assert (data_dir / "worker.stop").exists()


TASK = """---
id: {task_id}
title: Fix the widget
project: {project}
status: draft
policy: review
isolation: none
budget:
  max_cost_usd: 2.0
  max_minutes: 30
  max_iterations: 3
verify:
  - name: marker
    run: test -f done.txt
---
## Goal

Make the widget work.
"""


def test_real_children_run_two_projects_in_parallel(
    tmp_path: Path,
    data_dir: Path,
    config: dict,
    fake_pi: FakePi,
    git_init: Any,
    monkeypatch: pytest.MonkeyPatch,
):
    """``work --max-parallel 2`` spawns real ``work --once`` children through the fake pi."""
    monkeypatch.setattr(commands, "get_intake_adapter", lambda config: None)
    # The children read their own config: no live usage fetches, no notifications.
    child_config = tmp_path / "child-config"
    child_config.mkdir()
    (child_config / "config.json").write_text(
        json.dumps(
            {
                "profiles": configured_test_config()["profiles"],
                "notify": False,
                "subscriptions": {"opencode-go": {"live": None}, "openai-codex": {"live": None}},
            }
        )
    )
    monkeypatch.setenv("HELMRAISER_CONFIG_DIR", str(child_config))
    source = str(Path(helmraiser.__file__).resolve().parents[1])
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([source, os.environ.get("PYTHONPATH", "")]))
    config["worker_poll_seconds"] = 1
    fake_pi.write_script({"default": {"cost": 0.01, "files": [["done.txt", "ok\n"]]}})
    task_ids = []
    for name in ("one", "two"):
        project = tmp_path / name
        project.mkdir()
        git_init(project)
        path = project / "topics" / f"{name}.md"
        path.parent.mkdir()
        path.write_text(TASK.format(task_id=name, project=project), encoding="utf-8")
        queued = runner.invoke(
            app, ["intake", str(path), "--yes", "--json", "--data-dir", str(data_dir)]
        )
        assert queued.exit_code == 0, queued.output
        task_ids.append(json.loads(queued.output)["task_id"])

    result = work("--max-parallel", "2", "--json", data_dir=data_dir)

    assert result.exit_code == 0, result.output
    lines = events(result.output)
    started = [e["started"]["project"] for e in lines if "started" in e]
    assert sorted(started) == [str(tmp_path / "one"), str(tmp_path / "two")]
    kinds = [next(iter(e)) for e in lines if "started" in e or "finished" in e]
    assert kinds == ["started", "started", "finished", "finished"]  # both at once
    finished = [e["finished"] for e in lines if "finished" in e]
    assert [f["exit_code"] for f in finished] == [0, 0]
    final = lines[-1]
    assert sorted(run["task_id"] for run in final["runs"]) == sorted(task_ids)
    assert final["summary"]["counts"]["awaiting_approval"] == 2
    ledger = Ledger(data_dir / "helmraiser.db")
    assert {ledger.get_task(t)["status"] for t in task_ids} == {"awaiting_approval"}
    assert not list((data_dir / "worker-children").iterdir())


def test_real_disjoint_siblings_overlap_at_plan(
    tmp_project, data_dir, config, fake_pi, tmp_path, monkeypatch
):
    child_config = tmp_path / "sibling-config"
    child_config.mkdir()
    config["max_runs_per_project"] = 2
    config["worker_poll_seconds"] = 30
    settings = {
        "profiles": configured_test_config()["profiles"],
        "max_runs_per_project": 2,
        "notify": False,
        "subscriptions": {"opencode-go": {"live": None}, "openai-codex": {"live": None}},
    }
    (child_config / "config.json").write_text(json.dumps(settings))
    monkeypatch.setenv("HELMRAISER_CONFIG_DIR", str(child_config))
    monkeypatch.setenv("PYTHONPATH", str(Path(helmraiser.__file__).resolve().parents[1]))
    fake_pi.write_script(
        {
            "sessions": {
                "*-plan": {
                    "text": "A safe plan",
                    "cost": 0.01,
                    "wait_for_sessions": {"pattern": "*-plan", "count": 2, "timeout": 15},
                }
            }
        }
    )
    with Ledger(data_dir / "helmraiser.db") as ledger:
        for id in ("one", "two", "three"):
            spec = make_spec(tmp_project, id, policy="approve-plan-first", paths=(f"{id}/**",))
            ledger.upsert_task(spec, render_task(spec))
    result = work("--max-parallel", "3", "--json", data_dir=data_dir)
    assert result.exit_code == 0, result.output
    lines = events(result.output)
    kinds = [next(iter(e)) for e in lines if "started" in e or "finished" in e]
    assert kinds == ["started", "started", "finished", "finished"]
    assert (
        len([call for call in fake_pi.calls() if call.get("session_id", "").endswith("-plan")]) == 2
    )
    with Ledger(data_dir / "helmraiser.db") as ledger:
        assert len(ledger.list_runs(status="awaiting_approval")) == 2
        assert ledger.list_tasks(status="queued")[0]["id"] == "three"


def test_real_children_run_both_arms_of_a_pair_at_once(
    tmp_project, data_dir, config, fake_pi, tmp_path, monkeypatch
):
    """Under an active experiment one child claims the queued task as a pair, and a second
    child starts the other arm beside it at the default limit of one run per project."""
    monkeypatch.setattr(commands, "get_intake_adapter", lambda config: None)
    subscriptions = {"opencode-go": {"live": None}, "openai-codex": {"live": "omarchy-codex"}}
    child_config = tmp_path / "pair-config"
    child_config.mkdir()
    settings = {
        "profiles": configured_test_config()["profiles"],
        "notify": False,
        "subscriptions": subscriptions,
    }
    (child_config / "config.json").write_text(json.dumps(settings))
    monkeypatch.setenv("HELMRAISER_CONFIG_DIR", str(child_config))
    monkeypatch.setenv("PYTHONPATH", str(Path(helmraiser.__file__).resolve().parents[1]))
    config["subscriptions"] = subscriptions
    config["worker_poll_seconds"] = 1
    # The brake's reading, below it: a cached live figure that outlasts the test, so
    # neither the supervisor nor a child fetches one.
    now = time.time()
    live = {"week": {"fraction": 0.2, "resets_at": now + 86400}}
    (data_dir / "live-usage.json").write_text(
        json.dumps({"fetched_at": now + 3600, "openai-codex": live})
    )
    # Each implement session waits for the other arm's: they overlap or the test fails.
    barrier = {"pattern": "*-implement", "count": 2, "timeout": 30}
    fake_pi.write_script(
        {
            "default": {"cost": 0.01},
            "sessions": {
                "*-implement": {
                    "cost": 0.01,
                    "files": [["done.txt", "ok\n"]],
                    "wait_for_sessions": barrier,
                }
            },
        }
    )
    path = tmp_path / "tasks" / "pair.md"
    path.parent.mkdir()
    path.write_text(TASK.format(task_id="pair", project=tmp_project), encoding="utf-8")
    queued = runner.invoke(
        app, ["intake", str(path), "--yes", "--json", "--data-dir", str(data_dir)]
    )
    assert queued.exit_code == 0, queued.output
    task_id = json.loads(queued.output)["task_id"]
    with Ledger(data_dir / "helmraiser.db") as ledger:
        arms = {"A": {}, "B": {"skills": "none"}}
        experiment_id = ledger.start_experiment("e", arms, quota_brake=0.85)

    result = work("--max-parallel", "2", "--json", data_dir=data_dir)

    assert result.exit_code == 0, result.output
    lines = events(result.output)
    kinds = [next(iter(e)) for e in lines if "started" in e or "finished" in e]
    assert kinds == ["started", "started", "finished", "finished"]
    with Ledger(data_dir / "helmraiser.db") as ledger:
        pair = ledger.get_pair(experiment_id, task_id)
        runs = {run["run_id"]: run for run in ledger.list_runs()}
        assert set(runs) == {pair["run_x"], pair["run_y"]}
        assert {run["status"] for run in runs.values()} == {"awaiting_approval"}
        assert runs[pair["run_x"]]["base_commit"] == runs[pair["run_y"]]["base_commit"]
        assert "run_resume" not in [e["type"] for e in ledger.events(pair["run_y"])]
        assert ledger.get_task(task_id)["status"] == "awaiting_approval"
    # The second child was started for the pair's waiting run.
    started = [e["started"]["run_id"] for e in lines if "started" in e]
    assert started == [None, pair["run_y"]]
    assert sorted(run["run_id"] for run in lines[-1]["runs"]) == sorted(runs)
    assert not list((data_dir / "worker-children").iterdir())


def test_depends_on_supervisor_skips_held(
    ledger, data_dir, harness, tmp_project, tmp_path, git_init
):
    from helmraiser.task.loader import render_task

    other = tmp_path / "other"
    other.mkdir()
    git_init(other)
    held = make_spec(tmp_project, "held", priority="critical", depends_on=("unknown",))
    ledger.upsert_task(held, render_task(held))
    free = queue(ledger, tmp_project, "free")
    other_free = queue(ledger, other, "other-free")
    result, _ = supervise(ledger, data_dir, harness)
    assert [entry["task_id"] for entry in harness.spawned] == [free, other_free]
    assert ledger.get_task(held.task_id)["status"] == "queued"
    assert len(result.outcomes) == 2


def test_depends_on_supervisor_all_held(ledger, data_dir, harness, tmp_project):
    from helmraiser.task.loader import render_task

    held = make_spec(tmp_project, "held", depends_on=("missing",))
    ledger.upsert_task(held, render_task(held))
    result, _ = supervise(ledger, data_dir, harness)
    assert harness.spawned == []
    assert result.outcomes == []
    assert ledger.get_task(held.task_id)["status"] == "queued"


def test_depends_on_supervisor_watch_release(ledger, data_dir, harness, tmp_project):
    from helmraiser.task.loader import render_task
    from tests.ledger.test_depends_on import feature, git

    _, head = feature(tmp_project)
    upstream = make_spec(tmp_project, "upstream", status="landed")
    dependent = make_spec(tmp_project, "dependent", depends_on=("upstream",))
    for spec in (upstream, dependent):
        ledger.upsert_task(spec, render_task(spec))
    ledger.create_run(
        {**run_row("delivered", upstream.task_id, str(tmp_project), "landed"), "head_commit": head}
    )

    def merge():
        assert harness.spawned == []
        git(tmp_project, "merge", "--no-ff", "feature", "-m", "merge")

    harness.hooks[40] = merge
    harness.hooks[200] = lambda: (data_dir / "worker.stop").write_text("stop\n")
    result, _ = supervise(ledger, data_dir, harness, watch=True)
    assert len(harness.spawned) == 1
    assert harness.spawned[0]["task_id"] == dependent.task_id
    assert harness.spawned[0]["at"] >= 40
    assert result.stopped
    assert len(result.outcomes) == 1


def test_held_pr_worker_poll_releases_stale_base(ledger, data_dir, harness, tmp_project, capsys):
    dependent, _ = seed_pr_dependency_chain(ledger, tmp_project)
    harness.hooks[10] = lambda: (data_dir / "worker.stop").write_text("stop")
    result, _ = supervise(ledger, data_dir, harness, watch=True, poll_s=1)
    assert harness.spawned[0]["task_id"] == dependent.task_id
    assert harness.spawned[0]["at"] == 0
    assert len(result.outcomes) == 1
    payload = next(e["base_sync"] for e in events(capsys.readouterr().out) if "base_sync" in e)
    assert payload["status"] == "synced" and payload["project"] == str(tmp_project)


@pytest.mark.parametrize("interval", [None, 12])
def test_held_pr_worker_failure_retries_on_interval(
    ledger, data_dir, harness, tmp_project, tmp_path, capsys, interval
):
    from tests.ledger.test_depends_on import git

    dependent, origin = seed_pr_dependency_chain(ledger, tmp_project)
    git(tmp_project, "remote", "set-url", "origin", str(origin / "missing"))
    queue(ledger, tmp_path / "other", "other")
    cooldown = 300 if interval is None else interval
    harness.hooks[1] = lambda: git(tmp_project, "remote", "set-url", "origin", str(origin))
    harness.hooks[cooldown + 10] = lambda: (data_dir / "worker.stop").write_text("stop")
    options = {} if interval is None else {"base_sync_interval_s": interval}
    result, _ = supervise(ledger, data_dir, harness, watch=True, poll_s=1, **options)
    assert harness.spawned[0]["at"] == 0 and harness.spawned[0]["project"] != str(tmp_project)
    assert (
        harness.spawned[1]["at"] == cooldown and harness.spawned[1]["task_id"] == dependent.task_id
    )
    outcomes = [e["base_sync"] for e in events(capsys.readouterr().out) if "base_sync" in e]
    assert [o["status"] for o in outcomes] == ["failed", "synced"]
    assert outcomes[0]["reason"] == "fetch_failed" and outcomes[0]["detail"]
    assert len(result.outcomes) == 2 and result.stopped


@pytest.mark.parametrize(
    "exclusion", ["paused", "running", "awaiting_approval", "merge", "unknown", "scope"]
)
def test_held_pr_worker_exclusions(ledger, data_dir, harness, tmp_project, monkeypatch, exclusion):
    dependent, _ = seed_pr_dependency_chain(
        ledger, tmp_project, delivery="merge" if exclusion == "merge" else "pr"
    )
    if exclusion == "paused":
        ledger.pause_queue("test")
    elif exclusion in {"running", "awaiting_approval"}:
        ledger.create_run(run_row("holder", dependent.task_id, str(tmp_project), exclusion))
        monkeypatch.setattr(Supervisor, "_reconcile", lambda *args: None)
    elif exclusion == "unknown":
        holds = {
            dependent.task_id: {
                "reason": "depends_on",
                "unmet": [
                    {
                        "id": "upstream",
                        "reason": "unknown",
                        "text": "upstream: unknown dependency id",
                    }
                ],
            }
        }
        monkeypatch.setattr(ledger, "held_tasks", lambda **kwargs: holds)
    calls = stub_sync(monkeypatch)
    harness.hooks[3] = lambda: (data_dir / "worker.stop").write_text("stop")
    scope = ProjectScope.of(exclude=[tmp_project]) if exclusion == "scope" else ProjectScope.of()
    result, _ = supervise(ledger, data_dir, harness, scope=scope, watch=True, poll_s=1)
    assert result.stopped and calls == [] and harness.spawned == []


def test_held_pr_sync_while_slots_full(ledger, data_dir, harness, tmp_project, tmp_path, capsys):
    from tests.ledger.test_depends_on import git

    dependent, origin = seed_pr_dependency_chain(ledger, tmp_project)
    git(tmp_project, "remote", "set-url", "origin", str(origin / "missing"))
    queue(ledger, tmp_path / "other", "other", "critical")
    harness.duration = 10
    harness.hooks[1] = lambda: git(tmp_project, "remote", "set-url", "origin", str(origin))

    def already_synced():
        assert ledger.held_tasks() == {}
        assert len(harness.spawned) == 1
        assert ledger.get_task(dependent.task_id)["status"] == "queued"

    harness.hooks[3] = already_synced
    harness.hooks[22] = lambda: (data_dir / "worker.stop").write_text("stop")
    result, _ = supervise(
        ledger, data_dir, harness, watch=True, max_parallel=1, poll_s=1, base_sync_interval_s=2
    )
    assert harness.spawned[1]["at"] == 10
    assert len(result.outcomes) == 2
    assert [
        e["base_sync"]["status"] for e in events(capsys.readouterr().out) if "base_sync" in e
    ] == ["failed", "synced"]


@pytest.mark.parametrize("exclusion", ["child", "backoff", "stop"])
def test_held_pr_parent_excludes_inflight_backoff_and_stop(
    ledger, data_dir, harness, tmp_project, monkeypatch, exclusion
):
    from helmraiser.cli.supervisor import Child

    seed_pr_dependency_chain(ledger, tmp_project)
    calls = stub_sync(monkeypatch)
    worker = Supervisor(
        ledger=ledger,
        data_dir=data_dir,
        scope=ProjectScope.of(),
        max_parallel=1,
        watch=True,
        max_runs=None,
        poll_s=1,
        stop_file=data_dir / "worker.stop",
        spawn=harness.spawn,
        decide=walk(ledger),
        notify=lambda outcome: None,
        as_json=True,
        clock=harness.clock,
        sleep=harness.sleep,
    )
    if exclusion == "stop":
        worker.stop_file.write_text("stop")
        worker.run()
    else:
        if exclusion == "child":
            process = FakeChild(harness, 1234, lambda: 0)
            worker.children.append(Child(str(tmp_project), process, data_dir / "output", 0))
        else:
            worker.backoff[str(tmp_project)] = 10
        worker._fill()
    assert calls == []


def test_automatic_lens_order_and_disabled_lenses(ledger, data_dir, harness, tmp_path, monkeypatch):
    from helmraiser.loop import scout_state

    first, second = tmp_path / "a", tmp_path / "b"
    config = TestScoutSupervisor().config(first, second)
    config["routing"]["scout"]["enabled"] = False
    ledger.set_scout_lens_override("docs", auto=True)
    ledger.set_scout_lens_override("tests", auto=True)
    due = {
        (str(first), "docs"): 20,
        (str(first), "tests"): 10,
        (str(second), "docs"): 5,
        (str(second), "tests"): 30,
    }
    monkeypatch.setattr(
        scout_state,
        "scout_order_key",
        lambda repo, ledger, config, *, lens: (due[str(repo), lens], float("-inf")),
    )
    monkeypatch.setattr(supervisor, "scout_gate", lambda *a, **k: None)
    harness.hooks[1] = lambda: (data_dir / "worker.stop").write_text("stop\n")
    supervise(
        ledger,
        data_dir,
        harness,
        watch=True,
        max_parallel=2,
        scout_config=config,
        spawn_scout=harness.spawn_scout,
    )
    assert [(r["project"], r["lens"]) for r in harness.scout_spawned] == [
        (str(second), "docs"),
        (str(first), "tests"),
    ]


def test_automatic_lenses_rotate_at_project_gap(ledger, data_dir, harness, tmp_path, monkeypatch):
    from helmraiser.loop import scout_state

    repo = tmp_path / "repo"
    config = TestScoutSupervisor().config(repo)
    config["routing"]["scout"]["enabled"] = False
    config["subscriptions"] = {"openai-codex": {"live": False}}
    for lens, finish in [("docs", 9000.0), ("tests", 8000.0)]:
        ledger.set_scout_lens_override(lens, auto=True)
        ledger.create_scout(
            {
                "id": f"old-{lens}",
                "project": str(repo),
                "lens": lens,
                "model": "p/m",
                "head_commit": "old",
                "report_path": str(repo / f"{lens}.md"),
                "started_at": finish - 60,
                "ended_at": finish,
                "outcome": "succeeded",
            }
        )
    monkeypatch.setattr(scout_state, "head_commit", lambda repo: "new")
    monkeypatch.setattr(scout_state.spend, "live_for", lambda *a, **k: {})
    monkeypatch.setattr(scout_state.spend, "usage", lambda *a, **k: {})
    monkeypatch.setattr(
        scout_state, "calculate_headroom", lambda *a: {"openai-codex": {"has_headroom": True}}
    )
    worker, _ = make_supervisor(
        ledger,
        data_dir,
        harness,
        watch=True,
        scout_config=config,
        spawn_scout=harness.spawn_scout,
        wall_clock=harness.clock,
    )
    harness.now = 12599.0
    assert worker._fill_scouts() == 0
    assert harness.scout_spawned == []
    harness.now = 12600.0
    assert worker._fill_scouts() == 1
    assert [(r["at"], r["lens"]) for r in harness.scout_spawned] == [(12600.0, "tests")]


def test_automatic_child_argv_carries_lens(tmp_path):
    from helmraiser.cli.commands import _scout_child_argv

    argv = _scout_child_argv(
        "/repo", data_dir=tmp_path, scout_id="id", request_id=None, lens="docs"
    )
    assert "--automatic" in argv
    assert argv[argv.index("--lens") + 1] == "docs"
    argv = _scout_child_argv("/repo", data_dir=tmp_path, scout_id="id", request_id=3, lens="docs")
    assert "--automatic" not in argv and "--lens" not in argv
    assert argv[argv.index("--request-id") + 1] == "3"
