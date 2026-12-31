"""Waiting draft dispatch through the watch supervisor, without a model."""

import json
import os
import stat

import pytest

from helmraiser.cli import supervisor, worker_commands
from helmraiser.cli.commands import WorkerTerminated
from helmraiser.ledger.db import Ledger
from tests.cli.test_supervisor import FakeChild, Harness, events, make_supervisor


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
    worker_commands.write_record(
        {"pid": os.getpid(), "started_at": "now", "argv": ["worker"], "log": "worker.log"}, base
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
