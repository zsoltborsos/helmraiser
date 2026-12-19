"""The host-exec subcommands keep stdout framed for their caller."""

import json
import subprocess
import sys
from textwrap import dedent

import pytest
from typer.testing import CliRunner

from helmraiser.cli.app import app
from helmraiser.loop import host_exec

runner = CliRunner()


def test_version():
    result = runner.invoke(app, ["host-exec", "version"])
    assert result.exit_code == 0
    assert result.stdout == '{"protocol": 1}\n'
    assert result.stderr == ""


@pytest.mark.import_weight
def test_host_exec_registration_and_version_stay_light():
    script = dedent("""
        import sys
        from typer.testing import CliRunner
        from helmraiser.cli.app import app

        assert "helmraiser.loop.host_exec" not in sys.modules
        result = CliRunner().invoke(app, ["host-exec", "version"])
        assert result.exit_code == 0, result.output
        assert "helmraiser.loop.runner" not in sys.modules
        assert "helmraiser.loop.experiments" not in sys.modules
    """)
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr


def test_run_stream_and_exit_code(monkeypatch, tmp_path):
    def batch(request, root, emit):
        assert request == {"protocol": 1, "run_id": "example"}
        assert root == tmp_path
        emit({"event": "phase", "phase": "sync", "status": "start", "seconds": 0.0})
        emit({"event": "result", "ok": False, "error": "missing_commit"})
        return 3

    monkeypatch.setattr(host_exec, "run_batch", batch)
    result = runner.invoke(
        app,
        ["host-exec", "run", "--root", str(tmp_path)],
        input='{"protocol": 1, "run_id": "example"}\nnot another request\n',
    )
    assert result.exit_code == 3
    assert [json.loads(line) for line in result.stdout.splitlines()] == [
        {"event": "phase", "phase": "sync", "status": "start", "seconds": 0.0},
        {"event": "result", "ok": False, "error": "missing_commit"},
    ]
    assert result.stderr == ""


@pytest.mark.parametrize("input_text", ["", "invalid JSON\n", "[]\n", "null\n"])
def test_run_bad_input(monkeypatch, tmp_path, input_text):
    def batch(*args):
        pytest.fail("invalid input reached run_batch")

    monkeypatch.setattr(host_exec, "run_batch", batch)
    result = runner.invoke(app, ["host-exec", "run", "--root", str(tmp_path)], input=input_text)
    assert result.exit_code == 2
    message = json.loads(result.stdout)
    assert message["event"] == "result" and message["ok"] is False
    assert message["error"].startswith("bad_request: ")
    assert result.stderr == ""


def test_fetch_binary(monkeypatch, tmp_path):
    payload = b"\x1f\x8b\x00\xfe\xff"

    def fetch(run_id, root, out):
        assert run_id == "test-id" and root == tmp_path
        out.write(payload)
        return 0

    monkeypatch.setattr(host_exec, "fetch", fetch)
    result = runner.invoke(app, ["host-exec", "fetch", "test-id", "--root", str(tmp_path)])
    assert result.exit_code == 0
    assert result.stdout_bytes == payload
    assert result.stderr == ""


def test_drop_arguments(monkeypatch, tmp_path):
    def drop(project, run_id, root):
        assert (project, run_id, root) == ("project", "test-id", tmp_path)
        return 1

    monkeypatch.setattr(host_exec, "drop", drop)
    result = runner.invoke(
        app, ["host-exec", "drop", "project", "test-id", "--root", str(tmp_path)]
    )
    assert result.exit_code == 1
    assert result.stdout == ""
