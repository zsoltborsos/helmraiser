"""Host-side protocol tests; Git is local and srt and Docker are fakes."""

from __future__ import annotations

import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from uuid import UUID

import pytest

from helmraiser.isolation import process
from helmraiser.isolation.process import ProcessIsolation
from helmraiser.loop import host_exec, services
from helmraiser.task.model import EvidenceStep, VerifyStep
from helmraiser.task.project import ServiceSpec
from helmraiser.utils.process import process_start_token

RUN_ID = "9a672ccf-6fe4-4a3c-8d5c-61a779d5290a"
PROJECT = "example"


def request_for(head: str = "a" * 40, **fields) -> dict:
    return {
        "protocol": 1,
        "run_id": RUN_ID,
        "project": PROJECT,
        "head": head,
        "base": head,
        "kind": "verify",
        "log_prefix": "verify-3",
        "steps": [],
        "env": {},
        "setup": None,
        "services": [],
        "allowed_domains": [],
        "deny_read": [],
        "tail_lines": 120,
        "excerpt_lines": 300,
        "excerpt_chars": 30000,
        **fields,
    }


def verify_step(**fields) -> dict:
    return {"name": "check", "run": "true", "timeout": 10, **fields}


def evidence_step(**fields) -> dict:
    return {**verify_step(), "criteria": "a report exists", "artifacts": ["report.txt"], **fields}


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"protocol": -7, "project": ".."}, "protocol: host speaks 1, request -7"),
        ({"protocol": True}, "protocol"),
        ({"protocol": "1"}, "protocol"),
        ({"unknown": 1}, "unknown fields"),
        ({"run_id": "../run"}, "UUID"),
        ({"project": "../repo"}, "project"),
        ({"log_prefix": "../run"}, "log_prefix"),
        ({"head": "main"}, "head"),
        ({"base": "a" * 40 + "^"}, "base"),
        ({"kind": []}, "kind"),
        ({"tail_lines": -1}, "tail_lines"),
        ({"excerpt_chars": False}, "excerpt_chars"),
        ({"steps": {}}, "steps"),
        ({"steps": [None]}, "step"),
        ({"steps": [{"name": "missing run and timeout"}]}, "missing"),
        ({"steps": [verify_step(run="echo a\0b")]}, "step.run"),
        ({"steps": [verify_step(timeout=True)]}, "step.timeout"),
        ({"steps": [verify_step(timeout=0)]}, "step.timeout"),
        ({"steps": [verify_step(red_on_base=1)]}, "step.red_on_base"),
        ({"steps": [verify_step(sandbox="host")]}, "step.sandbox"),
        ({"kind": "evidence", "steps": [evidence_step(sandbox="host")]}, "step.sandbox"),
        ({"kind": "evidence", "steps": [evidence_step(artifacts=["a/../b"])]}, "relative globs"),
        ({"kind": "evidence", "steps": [evidence_step(artifacts=["/b"])]}, "relative globs"),
        ({"env": {"BAD\n": "value"}}, "environment variable"),
        ({"env": {"HELMRAISER_WORKTREE": "elsewhere"}}, "reserved"),
        ({"env": {"NAME": 3}}, "env.NAME"),
        ({"allowed_domains": [True]}, "allowed_domains"),
        ({"deny_read": "secret"}, "deny_read"),
        ({"setup": {"command": "true"}}, "setup missing"),
        ({"services": [{"name": "db", "image": " --flag", "port": 123}]}, "service.image"),
        ({"services": [{"name": "db", "image": "db:1", "port": True}]}, "services.db.port"),
        (
            {
                "services": [
                    {"name": "db", "image": "db:1", "port": 123, "provides": {"DB": "{port:03}"}}
                ]
            },
            "service.provides.DB",
        ),
        (
            {
                "services": [
                    {
                        "name": "db",
                        "image": "db:1",
                        "port": 123,
                        "provides": {"HELMRAISER_RUN_ID": "other"},
                    }
                ]
            },
            "reserved",
        ),
    ],
)
def test_request_validation(fields, message):
    with pytest.raises(ValueError, match=message):
        host_exec._parse_request(request_for(**fields))


def test_missing_or_nonobject_request():
    for request in ([], None):
        with pytest.raises(ValueError, match="request must be an object"):
            host_exec._parse_request(request)
    request = request_for()
    del request["protocol"]
    with pytest.raises(ValueError, match="protocol must be an integer"):
        host_exec._parse_request(request)


@pytest.mark.parametrize(
    ("kind", "step"),
    [
        ("verify", VerifyStep("test", "exit 0")),
        ("evidence", EvidenceStep("collect", "exit 0", ("nested/**/*.txt",), "Criterion")),
    ],
)
def test_serialized_step_and_service_fields(kind, step):
    service = ServiceSpec("db", "db:1", 123, provides={"DB": "{{db}} {host}:{port}"})
    setup = {"command": "true", "key": "key", "allowed_domains": [], "write": [], "sandbox": None}
    raw = request_for(
        head="A" * 64,
        run_id=UUID(RUN_ID).hex.upper(),
        kind=kind,
        steps=[asdict(step)],
        services=[asdict(service)],
        setup=setup,
    )
    parsed = host_exec._parse_request(json.loads(json.dumps(raw)))
    assert parsed.run_id == RUN_ID
    assert parsed.head == "a" * 64
    assert parsed.services == (service,)
    assert getattr(parsed, f"{kind}_steps") == (step,)
    assert parsed.setup is not None and parsed.setup.config.allowed_domains == ()


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def mirror(tmp_path, tmp_project):
    root = tmp_path / "host"
    repo = root / "repos" / f"{PROJECT}.git"
    repo.parent.mkdir(parents=True)
    git(repo.parent, "init", "--bare", str(repo))
    (tmp_project / ".gitignore").write_text(".venv/\n")
    git(tmp_project, "add", ".gitignore")
    git(tmp_project, "commit", "-m", "Ignore setup output")
    git(tmp_project, "push", str(repo), "HEAD:refs/heads/main")
    return repo


FAKE_SRT = """import json, os, sys
argv = sys.argv[1:]
assert argv[0] == "--settings" and argv[2] == "--", argv
with open(argv[1]) as fh:
    settings = json.load(fh)
with open(os.environ["FAKE_SRT_LOG"], "a") as log:
    observed = {key: os.environ.get(key) for key in ("HOME", "TASK_VALUE", "SERVICE_VALUE")}
    log.write(json.dumps({"settings": settings, "file": argv[1], "env": observed}) + "\\n")
os.execvp(argv[3], argv[3:])
"""


@pytest.fixture
def host_srt(tmp_path, mirror, monkeypatch):
    root = mirror.parent.parent
    source = tmp_path / "fake_srt.py"
    source.write_text(FAKE_SRT)
    log = tmp_path / "srt.log"
    wrapper = tmp_path / "srt"
    wrapper.write_text(
        f"#!/bin/sh\nFAKE_SRT_LOG={shlex.quote(str(log))}"
        f' exec {shlex.quote(sys.executable)} {shlex.quote(str(source))} "$@"\n'
    )
    wrapper.chmod(0o755)
    (root / "config.json").write_text(
        json.dumps(
            {
                "isolation": {"srt": str(wrapper), "tmpdir": str(tmp_path / "srt-tmp")},
            }
        )
    )
    monkeypatch.setattr(ProcessIsolation, "check_available", lambda self: None)
    return log


def srt_calls(log):
    return [json.loads(line) for line in log.read_text().splitlines()]


@pytest.fixture
def batch_request(mirror, host_srt):
    return request_for(git(mirror, "rev-parse", "main"))


def test_verify_batch(mirror, host_srt, batch_request):
    root = mirror.parent.parent
    worktree = root / "worktrees" / PROJECT / RUN_ID
    rundir = root / "runs" / RUN_ID
    batch_request.update(
        steps=[
            verify_step(
                run='printf "%s\\n" "$HOST_PATHS" "$HELMRAISER_BASE_SHA" "$HELMRAISER_RUN_ID"'
            ),
            verify_step(name="failed", run="echo failure; exit 7"),
        ],
        env={"HOST_PATHS": "${HELMRAISER_WORKTREE}:${HELMRAISER_EVIDENCE_DIR}"},
        deny_read=["README.md"],
        base="b" * 40,
    )
    events = []
    assert host_exec.run_batch(batch_request, root, events.append) == 0
    assert git(worktree, "rev-parse", "HEAD") == batch_request["head"]
    assert git(worktree, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert not (root / "helmraiser.db").exists()
    assert [(e["phase"], e["status"]) for e in events[:-1]] == [
        (phase, status)
        for phase in ("sync", "setup", "services", "steps")
        for status in ("start", "end")
    ]
    result = events[-1]
    assert result["event"] == "result" and result["ok"] and result["kind"] == "verify"
    assert result["setup"] is None
    assert result["timings"] == {
        e["phase"]: e["seconds"] for e in events if e.get("status") == "end"
    }
    first, second = result["results"]
    assert first["passed"] and first["exit_code"] == 0
    assert first["tail"].splitlines() == [f"{worktree}:{rundir / 'evidence'}", "b" * 40, RUN_ID]
    assert not second["passed"] and second["exit_code"] == 7
    assert first["sandbox"] == second["sandbox"] == "srt"
    log = rundir / "logs" / "verify-3-2-failed.log"
    assert Path(second["log"]) == log
    assert log.read_text() == "failure\n"
    calls = srt_calls(host_srt)
    assert len(calls) == 2
    for call in calls:
        assert Path(call["file"]) == rundir / "srt-settings-verify.json"
        assert call["settings"]["network"]["allowedDomains"] == []
        assert str(worktree / "README.md") in call["settings"]["filesystem"]["denyRead"]


def test_second_batch_resyncs(mirror, batch_request, tmp_project):
    root = mirror.parent.parent
    events = []
    assert host_exec.run_batch(batch_request, root, events.append) == 0
    worktree = root / "worktrees" / PROJECT / RUN_ID
    (worktree / "README.md").write_text("dirty worktree")
    (worktree / "dirt").write_text("untracked")
    (worktree / ".venv").mkdir()
    (worktree / ".venv" / "marker").touch()
    (tmp_project / "README.md").write_text("second commit")
    git(tmp_project, "commit", "-am", "Second commit")
    git(tmp_project, "push", str(mirror), "HEAD:refs/heads/main")
    batch_request["head"] = git(tmp_project, "rev-parse", "HEAD")
    assert host_exec.run_batch(batch_request, root, events.append) == 0
    assert git(worktree, "rev-parse", "HEAD") == batch_request["head"]
    assert (worktree / "README.md").read_text() == "second commit"
    assert not (worktree / "dirt").exists()
    assert (worktree / ".venv" / "marker").is_file()


def test_resync_and_drop_with_relative_git_paths(mirror, batch_request, fake_docker):
    root = mirror.parent.parent
    git(mirror, "config", "worktree.useRelativePaths", "true")
    events = []
    assert host_exec.run_batch(batch_request, root, events.append) == 0
    worktree = root / "worktrees" / PROJECT / RUN_ID
    admin = Path(git(worktree, "rev-parse", "--absolute-git-dir"))
    backref = Path((admin / "gitdir").read_text().strip())
    if backref.is_absolute():
        pytest.skip("installed Git does not support worktree.useRelativePaths")
    assert (admin / backref).resolve() == worktree / ".git"
    assert host_exec.run_batch(batch_request, root, events.append) == 0
    assert host_exec.drop(PROJECT, RUN_ID, root) == 0
    assert not worktree.exists()


@pytest.mark.parametrize("pattern", [".", "./"])
def test_evidence_rejects_current_directory_before_execution(
    mirror, host_srt, batch_request, pattern
):
    root = mirror.parent.parent
    batch_request.update(kind="evidence", steps=[evidence_step(artifacts=[pattern])])
    events = []
    assert host_exec.run_batch(batch_request, root, events.append) == 2
    assert len(events) == 1 and events[0]["event"] == "result" and not events[0]["ok"]
    assert events[0]["error"].startswith("bad_request: step.artifacts")
    assert not host_srt.exists()
    assert not (root / "worktrees").exists()


def test_invalid_or_missing_commit(tmp_path, mirror, batch_request):
    fresh_root = tmp_path / "unused"
    for fields, error in [
        ({"protocol": 99}, "protocol: host speaks 1, request 99"),
        ({"project": "../repo"}, "bad_request: invalid project"),
        ({"steps": [verify_step(sandbox="host")]}, "bad_request: step.sandbox"),
    ]:
        events = []
        assert host_exec.run_batch({**batch_request, **fields}, fresh_root, events.append) == 2
        assert len(events) == 1
        assert events[0]["event"] == "result" and not events[0]["ok"]
        assert events[0]["error"].startswith(error)
        assert not fresh_root.exists()

    events = []
    assert host_exec.run_batch(batch_request, Path("relative"), events.append) == 2
    assert events == [
        {"event": "result", "ok": False, "error": "bad_request: root must be absolute"}
    ]
    root = mirror.parent.parent
    non_commit = git(mirror, "rev-parse", "main:README.md")
    for head in ("b" * 40, non_commit):
        events = []
        assert host_exec.run_batch({**batch_request, "head": head}, root, events.append) == 3
        assert events[-1] == {"event": "result", "ok": False, "error": "missing_commit"}
        assert [event.get("status") for event in events] == ["start", "end", None]
    assert not (root / "worktrees").exists()
    assert not (root / "runs").exists()


def test_sync_refuses_foreign_or_symlinked_worktree(mirror, batch_request, tmp_project):
    root = mirror.parent.parent
    worktree = root / "worktrees" / PROJECT / RUN_ID
    worktree.parent.mkdir(parents=True)
    worktree.symlink_to(tmp_project, target_is_directory=True)
    events = []
    assert host_exec.run_batch(batch_request, root, events.append) == 1
    assert "symlink in host layout" in events[-1]["error"]
    worktree.unlink()
    worktree.mkdir()
    sentinel = worktree / "keep"
    sentinel.touch()
    assert host_exec.run_batch(batch_request, root, events.append) == 1
    assert "not a linked worktree" in events[-1]["error"]
    assert sentinel.exists()


def test_sandbox_unavailable_fails_closed(mirror, batch_request, monkeypatch):
    monkeypatch.setattr(ProcessIsolation, "check_available", lambda self: "sandbox unavailable")
    root = mirror.parent.parent
    events = []
    batch_request["steps"] = [verify_step(run="touch escaped")]
    assert host_exec.run_batch(batch_request, root, events.append) == 1
    assert events[-1] == {
        "event": "result",
        "ok": False,
        "error": "host_error: sandbox unavailable",
    }
    assert not (root / "worktrees" / PROJECT / RUN_ID / "escaped").exists()


def setup_for(command, **fields):
    return {
        "command": command,
        "key": "setup-1",
        "allowed_domains": [],
        "write": [],
        "sandbox": None,
        **fields,
    }


def test_setup_key(mirror, host_srt, batch_request):
    root = mirror.parent.parent
    worktree = root / "worktrees" / PROJECT / RUN_ID
    rundir = root / "runs" / RUN_ID
    batch_request["setup"] = setup_for(
        "mkdir -p .venv; echo ran >> .venv/marker; echo setup",
        allowed_domains=["example.invalid"],
        write=[".venv"],
    )
    batch_request["steps"] = [verify_step(run="test -f .venv/marker")]
    events = []
    for key, expected, rerun in [
        ("exact\r\nkey", 1, True),
        ("exact\r\nkey", 1, False),
        ("new key", 2, True),
    ]:
        batch_request["setup"]["key"] = key
        assert host_exec.run_batch(batch_request, root, events.append) == 0
        assert events[-1]["results"][0]["passed"]
        assert (worktree / ".venv" / "marker").read_text().splitlines() == ["ran"] * expected
        assert (rundir / "setup-key").read_bytes() == key.encode()
        setup = events[-1]["setup"]
        if rerun:
            assert setup["exit_code"] == 0 and setup["tail"] == "setup"
            assert setup["seconds"] >= 0
        else:
            assert setup is None
    setups = [
        call for call in srt_calls(host_srt) if Path(call["file"]).name == "srt-settings-setup.json"
    ]
    assert len(setups) == 2
    assert setups[0]["settings"]["network"]["allowedDomains"] == ["example.invalid"]
    assert str(worktree / ".venv") in setups[0]["settings"]["filesystem"]["allowWrite"]


def test_sandbox_writes_do_not_cover_host_state_beneath_tmp(mirror, host_srt, batch_request):
    with tempfile.TemporaryDirectory(prefix="helmraiser-host-", dir="/tmp") as tmp:
        root = Path(tmp).resolve()
        shutil.copytree(mirror.parent.parent, root, dirs_exist_ok=True)
        settings = json.loads((root / "config.json").read_text())
        scratch = Path(settings["isolation"]["tmpdir"])
        rundir = root / "runs" / RUN_ID
        worktree = root / "worktrees" / PROJECT / RUN_ID
        batch_request.update(
            kind="evidence",
            setup=setup_for("true"),
            steps=[evidence_step(run='echo ok > "$HELMRAISER_EVIDENCE_DIR/report.txt"')],
        )
        events = []
        assert host_exec.run_batch(batch_request, root, events.append) == 0
        assert events[-1]["results"][0]["ok"]
        setup, command = srt_calls(host_srt)
        for call in (setup, command):
            writes = {Path(p) for p in call["settings"]["filesystem"]["allowWrite"]}
            assert scratch in writes and worktree in writes
            for protected in (
                root / "repos",
                rundir / "logs",
                rundir / "setup-key",
                root / "config.json",
            ):
                assert not any(
                    protected.is_relative_to(path) or path.is_relative_to(protected)
                    for path in writes
                )
        assert str(rundir / "evidence") not in setup["settings"]["filesystem"]["allowWrite"]
        assert str(rundir / "evidence") in command["settings"]["filesystem"]["allowWrite"]


@pytest.mark.parametrize(
    ("target", "error"),
    [
        ("repos", "overlaps protected host state"),
        ("runs", "overlaps protected host state"),
        ("**", "must be literal"),
    ],
)
def test_setup_refuses_unsafe_write_grants(mirror, host_srt, batch_request, target, error):
    root = mirror.parent.parent
    batch_request["setup"] = setup_for("true", write=[str(root / target)])
    events = []
    assert host_exec.run_batch(batch_request, root, events.append) == 1
    assert error in events[-1]["error"]
    assert not host_srt.exists()


def test_setup_reuses_project_cache_after_run_is_dropped(mirror, batch_request, fake_docker):
    root = mirror.parent.parent
    batch_request["setup"] = setup_for(
        'if test -f "$PIP_CACHE_DIR/marker"; then echo reused; else touch "$PIP_CACHE_DIR/marker"; echo created; fi'
    )
    events = []
    assert host_exec.run_batch(batch_request, root, events.append) == 0
    assert events[-1]["setup"]["tail"] == "created"
    assert host_exec.drop(PROJECT, RUN_ID, root) == 0

    batch_request["run_id"] = str(UUID(int=2))
    assert host_exec.run_batch(batch_request, root, events.append) == 0
    assert events[-1]["setup"]["tail"] == "reused"
    assert len(list((root / "setup-cache").iterdir())) == 1


def test_host_setup(mirror, host_srt, batch_request):
    root = mirror.parent.parent
    worktree = root / "worktrees" / PROJECT / RUN_ID
    batch_request["setup"] = setup_for(
        'test "$(readlink /proc/$$/fd/0)" = /dev/null && echo done > setup-output',
        sandbox="host",
    )
    batch_request["steps"] = [verify_step(run="cat setup-output")]
    events = []
    assert host_exec.run_batch(batch_request, root, events.append) == 0
    assert events[-1]["setup"]["exit_code"] == 0
    assert events[-1]["results"][0]["tail"] == "done"
    assert (worktree / "setup-output").is_file()
    assert [Path(call["file"]).name for call in srt_calls(host_srt)] == ["srt-settings-verify.json"]


def test_failed_setup(mirror, host_srt, batch_request):
    root = mirror.parent.parent
    rundir = root / "runs" / RUN_ID
    batch_request.update(setup=setup_for("echo first; echo setup-broke; exit 11"), tail_lines=1)
    batch_request["steps"] = [verify_step(run="touch step-ran")]
    events = []
    assert host_exec.run_batch(batch_request, root, events.append) == 4
    result = events[-1]
    assert result["event"] == "result" and not result["ok"]
    assert result["error"] == "setup_failed"
    assert result["setup"]["exit_code"] == 11
    assert result["setup"]["tail"] == "setup-broke"
    assert not (rundir / "setup-key").exists()
    assert not (root / "worktrees" / PROJECT / RUN_ID / "step-ran").exists()
    assert {e["phase"] for e in events[:-1]} == {"sync", "setup"}
    assert len(srt_calls(host_srt)) == 1


def test_setup_uses_host_timeout(mirror, batch_request):
    root = mirror.parent.parent
    path = root / "config.json"
    config = json.loads(path.read_text())
    path.write_text(json.dumps({**config, "setup_timeout": 1}))
    batch_request.update(setup=setup_for("exec sleep 60", sandbox="host"), tail_lines=1)
    events = []
    assert host_exec.run_batch(batch_request, root, events.append) == 4
    assert events[-1]["setup"]["exit_code"] is None
    assert events[-1]["setup"]["tail"] == "[helmraiser] setup timed out after 1s"
    assert not (root / "runs" / RUN_ID / "setup-key").exists()


def service_for(**fields):
    return {
        "name": "redis",
        "image": "redis:7",
        "port": 6379,
        "host_port": 16379,
        "provides": {"REDIS_URL": "redis://{host}:{port}/0"},
        **fields,
    }


@pytest.fixture
def service_stubs(fake_docker, monkeypatch):
    monkeypatch.setattr(services, "port_ready", lambda port: True)
    monkeypatch.setattr(process, "relay_argv", lambda argv, ports: argv)
    return fake_docker


@pytest.mark.parametrize("kind", ["verify", "evidence"])
def test_only_payload_receives_batch_environment(
    mirror, host_srt, batch_request, service_stubs, monkeypatch, kind
):
    root = mirror.parent.parent
    monkeypatch.delenv("TASK_VALUE", raising=False)
    monkeypatch.delenv("SERVICE_VALUE", raising=False)
    task_value = "two words; 'quote' $literal"
    command = 'printf "%s\\n" "$TASK_VALUE" "$SERVICE_VALUE"'
    step = verify_step if kind == "verify" else evidence_step
    batch_request.update(
        kind=kind,
        env={"TASK_VALUE": task_value},
        services=[service_for(provides={"SERVICE_VALUE": "{host}:{port}"})],
        setup=setup_for(command),
        steps=[step(run=command + '; touch "$HELMRAISER_EVIDENCE_DIR/report.txt"')],
    )
    events = []
    assert host_exec.run_batch(batch_request, root, events.append) == 0
    assert events[-1]["setup"]["tail"] == task_value
    assert events[-1]["results"][0]["tail"].splitlines() == [task_value, "127.0.0.1:16379"]
    setup, step_call = srt_calls(host_srt)
    for call in (setup, step_call):
        assert call["env"]["TASK_VALUE"] is None
        assert call["env"]["SERVICE_VALUE"] is None


def test_batch_home_can_be_inside_worktree(mirror, host_srt, batch_request):
    root = mirror.parent.parent
    home = root / "worktrees" / PROJECT / RUN_ID / ".home"
    batch_request.update(
        env={"HOME": "$HELMRAISER_WORKTREE/.home"},
        setup=setup_for('mkdir -p "$HOME" && echo "$HOME"', write=["~"]),
        steps=[verify_step(run='test -d "$HOME" && echo "$HOME"')],
    )
    events = []
    assert host_exec.run_batch(batch_request, root, events.append) == 0
    assert events[-1]["setup"]["tail"] == str(home)
    assert events[-1]["results"][0]["tail"] == str(home)
    assert all(call["env"]["HOME"] == os.environ.get("HOME") for call in srt_calls(host_srt))


@pytest.mark.parametrize("exit_code", [0, 9])
def test_services_are_replaced_and_removed(
    mirror, host_srt, batch_request, service_stubs, exit_code
):
    docker = service_stubs
    old = docker.add_container("leftover", {services.RUN_LABEL: RUN_ID})
    other = docker.add_container("different-run", {services.RUN_LABEL: "other"})
    root = mirror.parent.parent
    worktree = root / "worktrees" / PROJECT / RUN_ID
    name = services.container_name(RUN_ID, "redis")
    batch_request.update(
        services=[service_for(env={"PROJECT_PATH": "$HELMRAISER_WORKTREE"})],
        steps=[
            verify_step(
                run=(
                    f"grep -q {shlex.quote(name)} {shlex.quote(str(docker.state))} || exit 91; "
                    f'printf "%s\\n" "$REDIS_URL"; exit {exit_code}'
                )
            )
        ],
    )
    events = []
    assert host_exec.run_batch(batch_request, root, events.append) == 0
    result = events[-1]["results"][0]
    assert result["exit_code"] == exit_code
    assert result["tail"] == "redis://127.0.0.1:16379/0"
    calls = docker.calls()
    started = next(i for i, call in enumerate(calls) if call["argv"][0] == "run")
    assert ["rm", "-f", "-v", old] in [c["argv"] for c in calls[:started]]
    assert calls[started]["env"] == {"PROJECT_PATH": str(worktree)}
    assert set(docker.containers()) == {other}
    assert srt_calls(host_srt)[0]["settings"]["network"]["allowedDomains"] == ["127.0.0.1:16379"]


def test_partial_service_start_is_cleaned_up(mirror, host_srt, batch_request, service_stubs):
    docker = service_stubs
    docker.write_script({"run_fail": {"second": "Unable to find image"}})
    other = docker.add_container("different-run", {services.RUN_LABEL: "other"})
    batch_request["services"] = [
        service_for(),
        service_for(name="second", host_port=16380, provides={}),
    ]
    batch_request["steps"] = [verify_step()]
    events = []
    assert host_exec.run_batch(batch_request, mirror.parent.parent, events.append) == 5
    assert events[-1]["error"].startswith("services_failed:")
    assert "Unable to find image" in events[-1]["error"]
    assert [call["argv"][0] for call in docker.calls()].count("run") == 2
    assert set(docker.containers()) == {other}
    assert not host_srt.exists()


def test_prestart_sweep_failure(mirror, batch_request, service_stubs, capsys):
    docker = service_stubs
    docker.add_container("leftover", {services.RUN_LABEL: RUN_ID})
    docker.write_script({"rm_fail": "daemon busy"})
    batch_request["services"] = [service_for()]
    events = []
    assert host_exec.run_batch(batch_request, mirror.parent.parent, events.append) == 5
    assert events[-1]["error"] == "services_failed: daemon busy"
    assert not any(call["argv"][0] == "run" for call in docker.calls())
    assert "daemon busy" in capsys.readouterr().err


def test_sync_failure_still_cleans_services(mirror, batch_request, fake_docker):
    fake_docker.add_container("leftover", {services.RUN_LABEL: RUN_ID})
    batch_request["head"] = "b" * 40
    events = []
    assert host_exec.run_batch(batch_request, mirror.parent.parent, events.append) == 3
    assert not fake_docker.containers()


def test_evidence_and_fetch(mirror, host_srt, batch_request, tmp_path):
    root = mirror.parent.parent
    rundir = root / "runs" / RUN_ID
    events = []
    batch_request.update(
        kind="evidence",
        log_prefix="evidence-3",
        steps=[
            evidence_step(
                run='mkdir -p "$HELMRAISER_EVIDENCE_DIR/nested"; echo report > "$HELMRAISER_EVIDENCE_DIR/nested/report.txt"',
                artifacts=["nested/*.txt"],
            ),
            evidence_step(name="missing", run="echo no report"),
        ],
    )
    assert host_exec.run_batch(batch_request, root, events.append) == 0
    result = events[-1]
    assert result["event"] == "result" and result["ok"] and result["kind"] == "evidence"
    collected, missing = result["results"]
    assert collected["ok"] and collected["sandbox"] == "srt"
    assert collected["artifacts"] == ["nested/report.txt"]
    assert collected["criteria"] == "a report exists"
    assert not missing["ok"] and missing["exit_code"] == 0 and missing["missing"] == ["report.txt"]
    assert len(srt_calls(host_srt)) == 2
    assert Path(missing["log"]) == rundir / "logs" / "evidence-3-2-missing.log"

    outside = tmp_path / "other"
    outside.write_text("not evidence")
    (rundir / "evidence" / "outside").symlink_to(outside)
    (rundir / "evidence" / "cycle").symlink_to(rundir, target_is_directory=True)
    os.mkfifo(rundir / "logs" / "fifo")
    (rundir / "setup-key").write_text("not evidence either")
    out = io.BytesIO()
    assert host_exec.fetch(UUID(RUN_ID).hex.upper(), root, out) == 0
    with tarfile.open(fileobj=io.BytesIO(out.getvalue()), mode="r:gz") as archive:
        assert set(archive.getnames()) == {
            "evidence",
            "evidence/nested",
            "evidence/nested/report.txt",
            "logs",
            "logs/evidence-3-2-missing.log",
        }
        assert archive.extractfile("evidence/nested/report.txt").read() == b"report\n"
        assert archive.extractfile("logs/evidence-3-2-missing.log").read() == b"no report\n"


def test_evidence_globs_only_report_fetchable_files(mirror, batch_request):
    root = mirror.parent.parent
    batch_request.update(
        kind="evidence",
        steps=[
            evidence_step(
                run=(
                    'cd "$HELMRAISER_EVIDENCE_DIR" && mkdir reports && '
                    "echo report > reports/file && ln -s reports/file link && ln -s reports alias"
                ),
                artifacts=["*/file", "link", "alias/*"],
            )
        ],
    )
    events = []
    assert host_exec.run_batch(batch_request, root, events.append) == 0
    result = events[-1]["results"][0]
    assert result["exit_code"] == 0 and not result["ok"]
    assert result["artifacts"] == ["reports/file"]
    assert result["missing"] == ["link", "alias/*"]
    assert Path(result["log"]).is_file()
    out = io.BytesIO()
    assert host_exec.fetch(RUN_ID, root, out) == 0
    out.seek(0)
    with tarfile.open(fileobj=out, mode="r:gz") as archive:
        assert {m.name for m in archive if m.isfile() and m.name.startswith("evidence/")} == {
            "evidence/reports/file"
        }


def test_combined_archive_cap(mirror, monkeypatch, capsys):
    root = mirror.parent.parent
    rundir = root / "runs" / RUN_ID
    for name in ("evidence", "logs"):
        folder = rundir / name
        folder.mkdir(parents=True)
        (folder / "file").write_bytes(b"1234")
    monkeypatch.setattr(host_exec, "FETCH_MAX_BYTES", 7)
    out = io.BytesIO()
    assert host_exec.fetch(RUN_ID, root, out) == 6
    assert out.getvalue() == b""
    assert "evidence and logs exceed 7 bytes" in capsys.readouterr().err
    monkeypatch.setattr(host_exec, "FETCH_MAX_BYTES", 8)
    assert host_exec.fetch(RUN_ID, root, out) == 0


def test_fetch_does_not_follow_an_entry_replaced_after_prewalk(mirror, tmp_path, monkeypatch):
    root = mirror.parent.parent
    evidence = root / "runs" / RUN_ID / "evidence"
    evidence.mkdir(parents=True)
    artifact = evidence / "file"
    artifact.write_bytes(b"ok")
    outside = tmp_path / "outside"
    outside.write_bytes(b"no")
    entries = host_exec._archive_entries

    def replace_after_prewalk(rundir):
        listed = entries(rundir)
        artifact.unlink()
        artifact.symlink_to(outside)
        return listed

    monkeypatch.setattr(host_exec, "_archive_entries", replace_after_prewalk)
    out = io.BytesIO()
    assert host_exec.fetch(RUN_ID, root, out) == 1
    out.seek(0)
    with tarfile.open(fileobj=out, mode="r:gz") as archive:
        assert archive.getnames() == ["evidence"]


def test_drop_is_idempotent(mirror, batch_request, fake_docker):
    root = mirror.parent.parent
    worktree = root / "worktrees" / PROJECT / RUN_ID
    rundir = root / "runs" / RUN_ID
    events = []
    assert host_exec.run_batch(batch_request, root, events.append) == 0
    (worktree / ".venv").mkdir()
    (worktree / ".venv" / "marker").touch()
    other_run = root / "runs" / "dd85ef24-f65c-448f-9aec-c7b50d4cff62"
    other_run.mkdir()
    other_container = fake_docker.add_container(
        "other-service", {services.RUN_LABEL: other_run.name}
    )
    fake_docker.add_container("own-service", {services.RUN_LABEL: RUN_ID})
    assert f"worktree {worktree}" in git(mirror, "worktree", "list", "--porcelain")
    assert host_exec.drop(PROJECT, UUID(RUN_ID).hex.upper(), root) == 0
    assert host_exec.drop(PROJECT, RUN_ID, root) == 0
    assert not worktree.exists() and not rundir.exists()
    assert mirror.is_dir() and other_run.is_dir()
    assert f"worktree {worktree}" not in git(mirror, "worktree", "list", "--porcelain")
    assert set(fake_docker.containers()) == {other_container}


def test_drop_service_free_run_without_docker(mirror, batch_request):
    # The suite's guard docker always fails, just like an unavailable daemon.
    root = mirror.parent.parent
    events = []
    assert host_exec.run_batch(batch_request, root, events.append) == 0
    assert host_exec.drop(PROJECT, RUN_ID, root) == 0
    assert not (root / "runs" / RUN_ID).exists()
    assert not (root / "worktrees" / PROJECT / RUN_ID).exists()
    assert host_exec.drop(PROJECT, RUN_ID, root) == 0


def test_drop_retries_when_services_may_remain(mirror, batch_request, service_stubs):
    docker = service_stubs
    root = mirror.parent.parent
    docker.write_script({"rm_fail": "daemon busy"})
    batch_request["services"] = [service_for()]
    events = []
    assert host_exec.run_batch(batch_request, root, events.append) == 0
    assert docker.containers()
    assert host_exec.drop(PROJECT, RUN_ID, root) == 1
    offline = docker.bin.rename(docker.bin.with_suffix(".offline"))
    try:
        assert host_exec.drop(PROJECT, RUN_ID, root) == 1
        assert (root / "runs" / RUN_ID).is_dir()
    finally:
        offline.rename(docker.bin)
    docker.write_script({})
    assert host_exec.drop(PROJECT, RUN_ID, root) == 0
    assert not docker.containers()
    assert not (root / "runs" / RUN_ID).exists()


def test_drop_does_not_delete_an_unregistered_worktree(mirror, fake_docker, capsys):
    root = mirror.parent.parent
    worktree = root / "worktrees" / PROJECT / RUN_ID
    worktree.mkdir(parents=True)
    marker = worktree / "keep"
    marker.touch()
    fake_docker.add_container("leftover", {services.RUN_LABEL: RUN_ID})
    assert host_exec.drop(PROJECT, RUN_ID, root) == 1
    assert marker.is_file()
    assert not fake_docker.containers()
    assert "not a linked worktree" in capsys.readouterr().err


@contextmanager
def batch_process(root: Path, tmp_path: Path) -> Iterator[subprocess.Popen[str]]:
    # Stub only the host capabilities; the CLI's shell launcher and process-group
    # controller stay real and manage only the child spawned by this batch.
    (tmp_path / "sitecustomize.py").write_text("""import sys
if sys.orig_argv[1:3] == ["-m", "helmraiser"]:
    from helmraiser.isolation import process
    from helmraiser.loop import services
    process.ProcessIsolation.check_available = lambda self: None
    process.relay_argv = lambda argv, ports: argv
    services.port_ready = lambda port: True
""")
    src = Path(host_exec.__file__).resolve().parents[2]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(tmp_path), str(src)))}
    with subprocess.Popen(
        [sys.executable, "-m", "helmraiser", "host-exec", "run", "--root", str(root)],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            yield proc
        finally:
            if proc.stdin is not None:
                proc.stdin.close()
                proc.stdin = None
            if proc.poll() is None:
                try:
                    # If cancellation regressed, let the step's own timeout reap it first.
                    proc.wait(timeout=25)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


def send_request(proc, request):
    proc.stdin.write(json.dumps(request) + "\n")
    proc.stdin.flush()


def test_stdin_eof_stops_step_and_services(mirror, batch_request, tmp_path, fake_docker):
    root = mirror.parent.parent
    pid_path = root / "worktrees" / PROJECT / RUN_ID / "step-pid"
    batch_request.update(
        services=[service_for()],
        steps=[verify_step(run='echo "$$" > step-pid; exec sleep 60', timeout=20)],
    )
    with batch_process(root, tmp_path) as proc:
        send_request(proc, batch_request)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                pid = int(pid_path.read_text())
                argv = (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0")
                if argv[:2] == [b"sleep", b"60"]:
                    start_token = process_start_token(pid)
                    break
            except (ValueError, FileNotFoundError, ProcessLookupError):
                pass
            time.sleep(0.02)
        else:
            pytest.fail("the remote step did not reach sleep")
        assert [c["labels"][services.RUN_LABEL] for c in fake_docker.containers().values()] == [
            RUN_ID
        ]

        proc.stdin.close()  # stdout is still open for the terminal JSON line.
        proc.stdin = None
        stdout, stderr = proc.communicate(timeout=15)
        assert proc.returncode == 130, (stdout, stderr)

    events = [json.loads(line) for line in stdout.splitlines()]
    assert [e for e in events if e["event"] == "result"] == [
        {"event": "result", "ok": False, "error": "disconnected"}
    ]
    assert events[-1]["event"] == "result"
    try:
        still_same_process = process_start_token(pid) == start_token
    except (FileNotFoundError, ProcessLookupError):
        still_same_process = False
    assert not still_same_process
    assert not fake_docker.containers()


def test_disconnect_during_final_cleanup_does_not_interrupt_cleanup(
    mirror, batch_request, monkeypatch
):
    calls = 0
    prior = signal.getsignal(signal.SIGTERM)

    def stop(run_id):
        nonlocal calls
        assert run_id == RUN_ID
        calls += 1
        if calls == 2:
            # Deliver at the point of final cleanup without signaling pytest.
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            calls += 1
        return [], None

    monkeypatch.setattr(host_exec, "stop_services", stop)
    events = []
    assert host_exec.run_batch(batch_request, mirror.parent.parent, events.append) == 130
    assert calls == 3
    assert events[-1] == {"event": "result", "ok": False, "error": "disconnected"}
    assert signal.getsignal(signal.SIGTERM) == prior


def test_batch_exits_with_control_stream_open(mirror, batch_request, tmp_path, fake_docker):
    root = mirror.parent.parent
    batch_request["steps"] = [verify_step(run="printf 'complete\\n'")]
    with batch_process(root, tmp_path) as proc:
        send_request(proc, batch_request)
        assert proc.wait(timeout=15) == 0, proc.stderr.read()
        events = [json.loads(line) for line in proc.stdout]
    assert events[-1]["ok"] and events[-1]["results"][0]["tail"] == "complete"


def test_broken_stdout_does_not_mask_disconnect_exit(mirror, batch_request, tmp_path, fake_docker):
    root = mirror.parent.parent
    fake_docker.add_container("leftover", {services.RUN_LABEL: RUN_ID})
    with batch_process(root, tmp_path) as proc:
        proc.stdout.close()
        send_request(proc, batch_request)
        assert proc.wait(timeout=15) == 130, proc.stderr.read()
        assert proc.stderr.read() == ""
    assert not fake_docker.containers()
