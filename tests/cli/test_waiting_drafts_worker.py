"""Waiting draft dispatch through the watch supervisor, without a model."""

import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import DEFAULT, Mock

import pytest

from helmraiser import config as config_module
from helmraiser.cli import commands, supervisor, worker_commands
from helmraiser.cli.commands import WorkerTerminated
from helmraiser.config import load_config, save_config
from helmraiser.ledger.db import Ledger, ProjectScope
from helmraiser.ledger.rundir import RunDir
from helmraiser.loop import scout_auto
from tests.cli.test_scout_requests import config_for
from tests.cli.test_supervisor import (
    NEW,
    OLD,
    Execed,
    FakeChild,
    Harness,
    events,
    make_supervisor,
    queue_real,
)
from tests.cli.test_supervisor import fake_supervisor as fake_supervisor
from tests.ledger.test_db import busy_error
from tests.loop.test_scout_auto import eligible_draft as eligible_draft
from tests.loop.test_scout_auto import history_run, history_task
from tests.loop.test_scout_triage import seed_draft, seed_scout, seed_session, verdict


class DraftsHarness(Harness):
    def __init__(self, ledger):
        super().__init__(ledger)
        self.drafts_spawned = []
        self.drafts_finish = lambda project: (result_line(project), 0)

    def spawn_drafts(self, project, output):
        def finish():
            lines, code = self.drafts_finish(project)
            output.write_bytes(lines)
            return code

        child = FakeChild(self, 1000 + len(self.children), finish)
        self.children.append(child)
        self.drafts_spawned.append((project, output, child))
        return child


def result_line(project, reason=None, results=()):
    return (
        json.dumps({"project": project, "reason": reason, "results": list(results)}).encode()
        + b"\n"
    )


@pytest.fixture
def harness(tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor, "_read_child_stat", lambda pid: ("S", str(pid)))
    with Ledger(tmp_path / "data" / "helmraiser.db") as ledger:
        yield DraftsHarness(ledger)


def drafts_worker(harness, **overrides):
    options = {
        "watch": True,
        "wall_clock": harness.clock,
        "spawn_drafts": harness.spawn_drafts,
        **overrides,
    }
    return make_supervisor(harness.ledger, harness.ledger.db_path.parent, harness, **options)


@pytest.mark.parametrize("reason", [None, "another automatic queueing pass is running"])
@pytest.mark.parametrize("as_json", [True, False])
def test_drafts_child_lifecycle(harness, monkeypatch, capsys, tmp_path, reason, as_json):
    # Decode lines independently, and ignore unrelated JSON as well as invalid lines.
    noise = b'\xff\n{"trace":"internal"}\n' + b"[" * 5000 + b"]" * 5000 + b"\n"
    harness.drafts_finish = lambda project: (noise + result_line(project, reason), 0)
    alerts = []
    worker, notices = drafts_worker(harness, alert=alerts.append, as_json=as_json)
    monkeypatch.setenv("HELMRAISER_CODE_SNAPSHOT", "original-snapshot")
    base = worker.data_dir
    worker_pid = os.getpid()
    monkeypatch.setattr(worker_commands, "pid_alive", lambda pid: pid == worker_pid)
    worker_commands.write_record(
        {"pid": worker_pid, "started_at": "now", "argv": ["worker"], "log": "worker.log"}, base
    )
    project = str(tmp_path / "project")
    assert worker._start_drafts(project)
    (child,) = worker.children
    assert child.start_token == str(child.process.pid)
    assert child.code_commit == "original-snapshot"
    assert stat.S_IMODE(child.output.parent.stat().st_mode) == 0o700
    assert not child.output.exists()
    started = {"drafts_started": child.as_dict()}
    assert started["drafts_started"] == {
        "project": project,
        "kind": "drafts",
        "run_id": None,
        "pid": child.process.pid,
        "started_at": harness.now,
    }
    shown = capsys.readouterr().out
    if as_json:
        assert events(shown) == [started]
    else:
        assert shown.strip() == worker_commands.compact_line(json.dumps(started), width=1000)
        assert f"draft pass started {project} (pid {child.process.pid})" in shown
    assert not worker._reap()

    worker_commands.log_path(base).write_text(json.dumps(started) + "\n")
    worker_commands.status(as_json=False, data_dir=base)
    status = capsys.readouterr().out
    assert f"{project} (pid {child.process.pid}), draft pass" in status
    assert worker_commands.compact_line(json.dumps(started)) in status
    worker_commands.status(as_json=True, data_dir=base)
    assert json.loads(capsys.readouterr().out)["children"] == [child.as_dict()]

    harness.now += harness.duration
    assert worker._reap()
    finished = {
        "drafts_finished": {**child.as_dict(), "exit_code": 0, "reason": reason, "results": []}
    }
    shown = capsys.readouterr().out
    if as_json:
        assert events(shown) == [finished]
    else:
        assert shown.strip() == worker_commands.compact_line(json.dumps(finished), width=1000)
        assert f"exit 0): {reason or '0 considered, 0 queued'}" in shown
    assert worker.children == []
    assert not child.output.exists()
    assert worker._drafts_last_look == {project: harness.now}
    assert worker.started == 0
    assert worker.result.outcomes == []
    assert notices == alerts == []


@pytest.mark.parametrize(
    "scenario",
    [
        "spawn",
        "exit",
        "exit-no-error",
        "malformed",
        "wrong-project",
        "missing-reason",
        "invalid-row",
        "duplicate",
    ],
)
def test_drafts_child_errors(harness, tmp_path, capsys, scenario):
    project = str(tmp_path / "project")
    alerts = []
    worker, notices = drafts_worker(harness, alert=alerts.append)
    rows = [{"task_id": "draft-1", "queued": False, "reason": "left for a person"}]
    valid = result_line(project, results=rows)
    exit_code, error = 0, "child returned no valid automatic queueing result"
    if scenario == "spawn":

        def fail_spawn(project, output):
            output.write_text("partial stdout")
            raise OSError("cannot spawn")

        worker.spawn_drafts = fail_spawn
        error = "cannot spawn"
        expected = {"drafts_error": {"project": project, "stage": "start", "error": error}}
    elif scenario == "exit":
        lines = b'{"error":"old error"}\n' + valid + b'{"error":"failed"}\n{"error":""}\n'
        exit_code, error = 5, "failed"
    elif scenario == "exit-no-error":
        lines, exit_code, error = b"private output\n", 2, "child exited (2)"
    elif scenario == "malformed":
        lines = b"{private output\n"
    elif scenario == "wrong-project":
        lines = result_line(project + "-other")
    elif scenario == "missing-reason":
        lines = json.dumps({"project": project, "results": []}).encode()
    elif scenario == "invalid-row":
        lines = result_line(project, results=[{**rows[0], "queued": 0}])
    else:
        lines = valid * 2

    output_dir = worker.data_dir / "worker-children"
    output_dir.mkdir()
    output_dir.chmod(0o750)
    for _ in range(2):
        if scenario == "spawn":
            assert not worker._start_drafts(project)
        else:
            harness.drafts_finish = lambda project: (lines, exit_code)
            assert worker._start_drafts(project)
            (child,) = worker.children
            capsys.readouterr()
            harness.now += harness.duration
            assert worker._reap()
            expected = {
                "drafts_finished": {
                    **child.as_dict(),
                    "exit_code": exit_code,
                    "error": error,
                    "reason": None,
                    "results": rows if scenario == "exit" else [],
                }
            }
        assert events(capsys.readouterr().out) == [expected]
        assert list(output_dir.iterdir()) == []
        assert stat.S_IMODE(output_dir.stat().st_mode) == 0o750
        assert worker.children == []
    assert alerts == [f"project: draft pass: {error}"]
    assert worker.errors == worker.backoff == {}
    assert worker.started == 0 and worker.result.outcomes == notices == []


def test_drafts_start_propagates_worker_termination(harness, tmp_path, capsys):
    def interrupted(project, output):
        output.touch()
        raise WorkerTerminated("terminated")

    alerts = []
    worker, _ = drafts_worker(harness, spawn_drafts=interrupted, alert=alerts.append)
    with pytest.raises(WorkerTerminated, match="terminated"):
        worker._start_drafts(str(tmp_path / "project"))
    assert worker.children == alerts == []
    assert capsys.readouterr().out == ""
    assert list((worker.data_dir / "worker-children").iterdir()) == []


def test_drafts_check_takes_one_slot(harness, monkeypatch, tmp_path):
    project = str(tmp_path / "project")
    worker, _ = drafts_worker(harness, max_parallel=2)
    assert worker._start_drafts(project)
    (child,) = worker.children
    check = {"pid": child.process.pid, "repo": project}
    checks = [check]
    monkeypatch.setattr(supervisor, "active_checks", lambda data_dir: checks)
    assert worker._may_start()
    checks.append({"pid": child.process.pid + 1, "repo": project})
    assert not worker._may_start()
    checks.pop()
    child.kind = "scout"
    assert not worker._may_start()


def test_drafts_restart_handoff(harness, monkeypatch, tmp_path, capsys):
    project = str(tmp_path / "project")
    rows = [{"task_id": "draft", "queued": True, "reason": "queued"}]
    harness.drafts_finish = lambda project: (result_line(project, results=rows), 0)
    harness.adopt_waits(monkeypatch)
    monkeypatch.setenv("HELMRAISER_CODE_SNAPSHOT", OLD.commit)
    monkeypatch.setenv(supervisor.RESTART_CHILDREN_ENV, "null")
    handoffs = []

    def reexec(version, announce):
        assert version == NEW
        handoffs.append(json.loads(os.environ[supervisor.RESTART_CHILDREN_ENV]))
        announce()
        raise Execed

    worker, _ = drafts_worker(harness, reexec=reexec)
    worker_commands.write_record({"pid": os.getpid()}, worker.data_dir)
    assert worker._start_drafts(project)
    (original,) = worker.children
    worker.code, worker.restart_to = OLD, NEW
    with pytest.raises(Execed):
        worker._restart()
    assert handoffs == [{"pid": os.getpid(), "children": [original.restart_dict()]}]
    adopted = supervisor.restore_children(worker.data_dir)
    assert [child.restart_dict() for child in adopted] == [original.restart_dict()]
    assert supervisor.read_restart_children(worker.data_dir) == []

    replacement, notices = drafts_worker(harness, children=adopted, max_parallel=1)
    assert not replacement._may_start()
    assert not replacement._reap()
    harness.now += harness.duration
    assert replacement._reap()
    assert replacement._may_start()
    finished = [
        event["drafts_finished"]
        for event in events(capsys.readouterr().out)
        if "drafts_finished" in event
    ]
    assert finished == [{**original.as_dict(), "exit_code": 0, "reason": None, "results": rows}]
    assert original.code_commit == OLD.commit
    assert not original.output.exists()
    assert replacement.started == 0 and replacement.result.outcomes == notices == []


@pytest.mark.parametrize(
    "kinds, restored",
    [
        ("run drafts", 2),
        ("drafts run", 2),
        ("scout drafts", 1),
        ("drafts scout", 1),
        ("drafts drafts", 1),
    ],
)
def test_drafts_restart_same_project_combinations(harness, monkeypatch, tmp_path, kinds, restored):
    base = harness.ledger.db_path.parent
    project = str(tmp_path / "project")
    entries = [
        supervisor.Child(
            project,
            FakeChild(harness, pid, lambda: 0),
            base / "worker-children" / f"{pid}.jsonl",
            0.0,
            kind=kind,
            start_token=str(pid),
            run_id="run-id" if kind == "run" else None,
            scout_id="scout-id" if kind == "scout" else None,
        ).restart_dict()
        for pid, kind in enumerate(kinds.split(), 1000)
    ]
    monkeypatch.setenv(
        supervisor.RESTART_CHILDREN_ENV, json.dumps({"pid": os.getpid(), "children": entries})
    )
    assert [child.restart_dict() for child in supervisor.restore_children(base)] == entries[
        :restored
    ]


def seed_waiting_project(ledger, project, *, lens="tests", decision="queue"):
    notes = project / ".helmraiser" / "notes.md"
    notes.parent.mkdir(parents=True)
    notes.write_text("## Direction\n\nUseful tests and documents.\n")
    scout = seed_scout(ledger, project, f"{project.name}-scout", lens=lens, outcome="succeeded")
    task_id = seed_draft(ledger, project, scout)
    if decision is not None:
        session = f"{project.name}-triage"
        seed_session(ledger, project, scout, session)
        ledger.record_triage_decisions(session, [verdict(task_id, decision=decision)])
    return task_id


def waiting_config(*projects):
    config = config_for(*projects)
    scout = config["routing"]["scout"]
    scout["triage"] = True
    scout["auto_queue"]["projects"] = [str(project) for project in projects]
    return config


def track_history(monkeypatch, *, side_effect=None):
    check = Mock(wraps=scout_auto._ledger_check, side_effect=side_effect)
    monkeypatch.setattr(scout_auto, "_ledger_check", check)
    return check


def spawn_run_with_snapshot(harness):
    def spawn(project, output):
        child = harness.spawn(project, output)
        entry = harness.spawned[-1]
        run_id = entry.get("resumed", f"run-{len(harness.spawned) - 1}")
        run = harness.ledger.get_run(run_id)
        snapshot = RunDir(run_id, harness.ledger.db_path.parent).task_md
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snapshot.write_text(harness.ledger.get_task(run["task_id"])["snapshot"])
        return child

    return spawn


def test_waiting_pass_queues_and_wakes_worker(eligible_draft, monkeypatch, capsys):
    c = eligible_draft
    save_config(c.config)
    monkeypatch.setattr(scout_auto, "load_config", load_config)
    harness = DraftsHarness(c.ledger)
    worker, notices = drafts_worker(
        harness,
        poll_s=30,
        scout_config=c.config,
        spawn_scout=harness.spawn_scout,
        spawn=spawn_run_with_snapshot(harness),
    )

    def finish(project):
        assert c.row["status"] == "draft"
        payload = scout_auto.auto_queue_waiting_drafts(Path(project), c.ledger, c.data_dir)
        return json.dumps(payload).encode() + b"\n", 0

    def observe_waiting():
        ((_, output, child),) = harness.drafts_spawned
        assert c.row["status"] == "draft"
        assert c.checks == harness.spawned == []
        assert child.code is None and not output.exists()

    harness.drafts_finish = finish
    harness.hooks[1] = observe_waiting
    harness.hooks[6] = lambda: worker.stop_file.touch()
    result = worker.run()
    assert result.stopped
    assert c.checks == ["HEAD"]
    assert c.row["status"] == "landed"
    assert len(harness.drafts_spawned) == 1
    assert harness.spawned == [{"project": str(c.repo), "at": 5.0, "task_id": c.task_id}]
    assert harness.scout_spawned == []
    assert len(notices) == 1
    order = [next(iter(event)) for event in events(capsys.readouterr().out)]
    assert order.index("drafts_started") < order.index("drafts_finished") < order.index("started")


@pytest.mark.parametrize(
    "scenario, history",
    [
        ("no-opt-in", False),
        ("no-waiting", False),
        ("wrong-lens", False),
        ("no-triage", False),
        ("no-verdict", False),
        ("non-focus", False),
        ("scouting-paused", False),
        ("queue-paused", False),
        ("no-direction", False),
        ("experiment", True),
        ("unfinished", True),
        ("task-limit", True),
        ("cost-limit", True),
        ("bad-run-limit", True),
        ("out-of-scope", False),
        ("non-watch", False),
        ("stopping", False),
        ("no-slot", False),
        ("supervised-scout", False),
        ("direct-scout", False),
        ("other-pass", False),
    ],
)
def test_waiting_pass_dispatch_refusals(harness, tmp_path, monkeypatch, capsys, scenario, history):
    ledger = harness.ledger
    project = tmp_path / "project"
    config = waiting_config(project)
    scout = config["routing"]["scout"]
    settings = scout["auto_queue"]
    task_id = seed_waiting_project(
        ledger,
        project,
        lens="docs" if scenario == "wrong-lens" else "tests",
        decision=None if scenario == "no-verdict" else "queue",
    )
    data_dir = ledger.db_path.parent
    case = SimpleNamespace(ledger=ledger, repo=project, data_dir=data_dir)
    children = []
    scope = ProjectScope.of()
    if scenario == "no-opt-in":
        settings["projects"] = []
    elif scenario == "no-waiting":
        ledger.set_task_status(task_id, "reported")
    elif scenario == "no-triage":
        scout["triage"] = False
    elif scenario == "non-focus":
        scout["focus_projects"] = []
    elif scenario == "scouting-paused":
        scout["paused_projects"] = [str(project)]
    elif scenario == "queue-paused":
        ledger.pause_queue("owner paused")
    elif scenario == "no-direction":
        (project / ".helmraiser" / "notes.md").write_text("## Not a direction\n")
    elif scenario == "experiment":
        ledger.start_experiment("trial", {}, quota_brake=0.1)
    elif scenario == "unfinished":
        history_task(case, "automatic", status="awaiting_approval")
    elif scenario == "task-limit":
        settings["max_per_week"] = 1
        history_task(case, "automatic")
    elif scenario == "cost-limit":
        settings["max_cost_usd_per_week"] = 1
        history_run(case, history_task(case, "automatic"), "previous", cost=1)
    elif scenario == "bad-run-limit":
        settings["max_bad_runs_per_week"] = 1
        run_id = history_run(case, history_task(case, "automatic"), "previous", status="failed")
        ledger.append_event(run_id, "helmraiser", "run_end", {"status": "failed"})
    elif scenario == "out-of-scope":
        scope = ProjectScope.of([tmp_path / "elsewhere"])
    elif scenario == "direct-scout":
        seed_scout(ledger, project, "direct", started_at=harness.now, outcome="running")
    elif scenario in {"no-slot", "supervised-scout", "other-pass"}:
        kind = {"no-slot": "run", "supervised-scout": "scout", "other-pass": "drafts"}[scenario]
        other = project if scenario == "supervised-scout" else tmp_path / "elsewhere"
        children.append(
            supervisor.Child(
                str(other),
                FakeChild(harness, 1000, lambda: 0),
                data_dir / "occupied.jsonl",
                0,
                kind=kind,
            )
        )
    save_config(config)
    checked = track_history(monkeypatch)
    worker, _ = drafts_worker(
        harness,
        children=children,
        scope=scope,
        watch=scenario != "non-watch",
        max_parallel=1 if scenario == "no-slot" else 2,
    )
    worker.stopping = scenario == "stopping"
    assert worker._fill() == 0
    assert harness.drafts_spawned == []
    assert checked.call_count == int(history)
    assert not any("drafts_error" in event for event in events(capsys.readouterr().out))


@pytest.fixture
def held_draft(harness, tmp_path, monkeypatch):
    project = tmp_path / "project"
    config = waiting_config(project)
    ledger = harness.ledger
    seed_waiting_project(ledger, project)
    case = SimpleNamespace(ledger=ledger, repo=project)
    automatic = history_task(case, "automatic", status="awaiting_approval")
    save_config(config)
    history = track_history(monkeypatch)
    worker, _ = drafts_worker(harness)
    assert worker._fill() == 0
    assert history.call_count == 1
    assert ledger.set_task_status(automatic, "landed")
    return worker, project, config, history


def test_waiting_pass_rechecks_after_landing(harness, held_draft):
    worker, project, _, history = held_draft
    harness.now = 599
    assert worker._fill() == 0
    assert history.call_count == 1
    harness.now = 600
    harness.duration = 900
    assert worker._fill() == 1
    assert history.call_count == 2
    assert [p for p, _, _ in harness.drafts_spawned] == [str(project)]
    assert harness.scout_spawned == []

    harness.now = 1500
    assert worker._reap()
    assert worker._fill() == 0
    harness.now = 2099
    assert worker._fill() == 0
    assert history.call_count == 2
    harness.now = 2100
    assert worker._fill() == 1
    assert history.call_count == 3
    assert len(harness.drafts_spawned) == 2


def test_waiting_pass_reads_opt_out_from_disk(harness, held_draft):
    worker, _, config, history = held_draft
    config["routing"]["scout"]["auto_queue"]["projects"] = []
    save_config(config)
    harness.now = 600
    assert worker._fill() == 0
    assert history.call_count == 1
    assert harness.drafts_spawned == []


@pytest.mark.parametrize("run_first", [False, True])
def test_waiting_pass_allows_runs_but_blocks_scout_and_sync(
    harness, tmp_path, monkeypatch, run_first
):
    ledger = harness.ledger
    project = tmp_path / "project"
    seed_waiting_project(ledger, project)
    config = waiting_config(project)
    save_config(config)
    ledger.request_scouts([project])
    (request,) = ledger.list_scout_requests()
    # Make the pending request runnable whenever the project is not in flight.
    monkeypatch.setattr(supervisor, "scout_gate", lambda *a, **k: None)
    worker, _ = drafts_worker(
        harness,
        max_parallel=3,
        scout_config=config,
        spawn_scout=harness.spawn_scout,
        spawn=spawn_run_with_snapshot(harness),
    )
    sync = Mock(wraps=worker.base_sync.check)
    monkeypatch.setattr(worker.base_sync, "check", sync)
    if run_first:
        owner = queue_real(ledger, project, "owner")
        assert worker._fill() == 2
        assert [child.kind for child in worker.children] == ["run", "drafts"]
    else:
        assert worker._fill() == 1
        assert [child.kind for child in worker.children] == ["drafts"]
        assert sync.call_args.args[1].matches(str(project))
        owner = queue_real(ledger, project, "owner")
        assert worker._fill() == 1
        assert [child.kind for child in worker.children] == ["drafts", "run"]
        assert not sync.call_args.args[1].matches(str(project))
    assert worker._may_start(), "capacity must not be what holds the scout"
    assert [entry["task_id"] for entry in harness.spawned] == [owner]
    assert ledger.list_scout_requests() == [request]
    assert harness.scout_spawned == []
    harness.now += harness.duration
    assert worker._reap()
    assert worker._fill() == 1
    assert [entry["request_id"] for entry in harness.scout_spawned] == [request["id"]]


@pytest.mark.parametrize("failure", ["start", "exit", "malformed"])
def test_waiting_pass_failures_do_not_hold_owner_work(harness, tmp_path, capsys, failure):
    project = tmp_path / "project"
    ledger = harness.ledger
    task_id = seed_waiting_project(ledger, project)
    save_config(waiting_config(project))
    if failure == "exit":
        harness.drafts_finish = lambda project: (b'{"error":"child failed"}\n', 1)
        error = "child failed"
    elif failure == "malformed":
        harness.drafts_finish = lambda project: (b"{private output\n", 0)
        error = "child returned no valid automatic queueing result"
    else:
        error = "start failed"
    attempts, alerts = [], []

    def spawn(project, output):
        attempts.append(harness.now)
        if failure == "start":
            raise OSError(error)
        return harness.spawn_drafts(project, output)

    worker, _ = drafts_worker(
        harness,
        spawn_drafts=spawn,
        alert=alerts.append,
        spawn=spawn_run_with_snapshot(harness),
    )

    def fail_pass():
        if failure != "start":
            harness.now += harness.duration
            assert worker._reap()
        assert worker.errors == worker.backoff == {}
        assert ledger.get_task(task_id)["status"] == "draft"

    assert worker._fill() == int(failure != "start")
    fail_pass()
    failed_at = harness.now
    owner = queue_real(ledger, project, "owner")
    assert worker._fill() == 1
    assert harness.spawned == [{"project": str(project), "task_id": owner, "at": failed_at}]
    assert attempts == [0]
    harness.now = failed_at + 599
    assert worker._reap()
    assert worker._fill() == 0
    assert attempts == [0]
    harness.now = failed_at + 600
    assert worker._fill() == int(failure != "start")
    fail_pass()
    assert attempts == [0, failed_at + 600]
    assert alerts == [f"project: draft pass: {error}"]
    log = events(capsys.readouterr().out)
    key = "drafts_error" if failure == "start" else "drafts_finished"
    assert [event[key]["error"] for event in log if key in event] == [error, error]


@pytest.mark.parametrize("stage", ["check", "start"])
def test_waiting_pass_tries_next_project_after_error(harness, tmp_path, monkeypatch, capsys, stage):
    first, second = tmp_path / "a", tmp_path / "b"
    for project in (first, second):
        seed_waiting_project(harness.ledger, project)
    save_config(waiting_config(first, second))
    real_history = scout_auto._ledger_check

    def check(ledger, project, data_dir, settings):
        if stage == "check" and project == str(first):
            raise OSError("project unavailable")
        real_history(ledger, project, data_dir, settings)

    def spawn(project, output):
        if stage == "start" and project == str(first):
            raise OSError("project unavailable")
        return harness.spawn_drafts(project, output)

    history = track_history(monkeypatch, side_effect=check)
    alerts = []
    worker, _ = drafts_worker(harness, alert=alerts.append, spawn_drafts=spawn)
    assert worker._fill() == 1
    assert [call.args[1] for call in history.call_args_list] == [str(first), str(second)]
    assert [project for project, _, _ in harness.drafts_spawned] == [str(second)]
    harness.now += harness.duration
    assert worker._reap()
    assert worker._fill() == 0
    assert history.call_count == 2
    assert worker.errors == worker.backoff == {}
    assert alerts == ["a: draft pass: project unavailable"]
    errors = [
        event["drafts_error"]
        for event in events(capsys.readouterr().out)
        if "drafts_error" in event
    ]
    assert errors == [{"project": str(first), "stage": stage, "error": "project unavailable"}]


def test_waiting_pass_retries_busy_ledger_next_tick(harness, tmp_path, monkeypatch, capsys):
    project = tmp_path / "project"
    seed_waiting_project(harness.ledger, project)
    save_config(waiting_config(project))
    history = track_history(monkeypatch, side_effect=[busy_error(tmp_path), DEFAULT])
    alerts = []
    worker, _ = drafts_worker(harness, alert=alerts.append)

    def still_due():
        assert harness.drafts_spawned == []
        assert worker._drafts_last_look == {}

    def stop_after_start():
        assert worker._drafts_last_look == {str(project): 1.0}
        worker.stop_file.touch()

    harness.hooks[1] = still_due
    harness.hooks[2] = stop_after_start
    assert worker.run().stopped
    assert history.call_count == 2
    log = events(capsys.readouterr().out)
    assert [event["ledger_busy"]["stage"] for event in log if "ledger_busy" in event] == ["tick"]
    assert not any("drafts_error" in event for event in log)
    assert [project for project, _, _ in harness.drafts_spawned] == [str(project)]
    assert alerts == []


def test_waiting_pass_does_not_use_stale_settings(harness, tmp_path, capsys):
    project = tmp_path / "project"
    seed_waiting_project(harness.ledger, project)
    config = waiting_config(project)
    save_config(config)
    alerts = []
    worker, _ = drafts_worker(harness, alert=alerts.append, scout_config=config)
    path = config_module.CONFIG_FILE
    for text in ("[", "[", "null", "null"):
        path.write_text(text)
        assert worker._fill_drafts() == 0
    assert harness.drafts_spawned == []
    save_config(config)
    assert worker._fill_drafts() == 1
    harness.now += harness.duration
    assert worker._reap()
    path.write_text("null")
    assert worker._fill_drafts() == 0
    errors = [
        event["drafts_error"]
        for event in events(capsys.readouterr().out)
        if "drafts_error" in event
    ]
    first, second, after_reload = errors
    assert first["error"] != second["error"]
    assert second == after_reload
    assert all(error["project"] is None and error["stage"] == "settings" for error in errors)
    assert alerts == []


@pytest.mark.parametrize("changed", ["stop", "capacity"])
def test_waiting_pass_rechecks_before_spawning(harness, tmp_path, monkeypatch, changed):
    project = tmp_path / "project"
    seed_waiting_project(harness.ledger, project)
    save_config(waiting_config(project))
    worker, _ = drafts_worker(harness, max_parallel=1)
    checks = []
    monkeypatch.setattr(supervisor, "active_checks", lambda data_dir: checks)
    real_history = scout_auto._ledger_check

    def check(*args):
        real_history(*args)
        if changed == "stop":
            worker.stop_file.touch()
        else:
            checks.append({"pid": 1999, "repo": str(project)})

    history = track_history(monkeypatch, side_effect=check)
    assert worker._fill() == 0
    assert history.call_count == 1
    assert harness.drafts_spawned == []
    assert worker.stopping is (changed == "stop")


@pytest.mark.parametrize("watch", [True, False])
def test_supervise_wires_drafts_child_argv(harness, tmp_path, monkeypatch, fake_supervisor, watch):
    project = str(tmp_path / "project with spaces")
    base = harness.ledger.db_path.parent
    output = base / "worker-children" / "draft-pass.jsonl"
    launched = FakeChild(harness, 1000, lambda: 0)
    spawn = Mock(return_value=launched)
    monkeypatch.setattr(commands, "_spawn_child", spawn)
    commands._supervise(
        harness.ledger,
        config_for(),
        base,
        ProjectScope.of(),
        watch=watch,
        max_parallel_runs=1,
        max_runs=None,
        no_caps=True,
        notify=False,
        as_json=True,
        data_dir=None,
    )
    (options,) = fake_supervisor
    callback = options["spawn_drafts"]
    if watch:
        assert callback(project, output) is launched
        spawn.assert_called_once_with(
            [
                sys.executable,
                "-m",
                "helmraiser",
                "drafts",
                "auto-queue",
                project,
                "--json",
                "--data-dir",
                str(base),
            ],
            output,
        )
    else:
        assert callback is None
        spawn.assert_not_called()
