"""Local remote-step client tests, without live SSH or services."""

import base64
import hashlib
import io
import shlex
import subprocess
import sys
import tarfile
import time
from dataclasses import replace
from pathlib import Path
from textwrap import dedent

import pytest

from helmraiser import hosts
from helmraiser.loop import host_exec, remote_steps
from helmraiser.loop.evidence import EvidenceResult
from helmraiser.loop.verify import VerifyResult
from helmraiser.task.model import EvidenceStep, VerifyStep
from helmraiser.task.project import ServiceSpec, SetupConfig
from tests.test_hosts import fake_ssh as _fake_ssh_fixture  # noqa: F401

RUN_ID = "155ed06e-b2ee-437f-8aec-77b4367bea19"


def _git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def batch(tmp_project, tmp_path):
    commit = _git(tmp_project, "rev-parse", "HEAD")
    return remote_steps.StepBatch(
        run_id=RUN_ID,
        project=tmp_project,
        head=commit,
        base=commit,
        kind="verify",
        log_prefix="verify",
        steps=(VerifyStep("verify", 'printf "%s\\n" "$HELMRAISER_WORKTREE"'),),
        env={},
        setup=None,
        services=(),
        allowed_domains=("registry.example",),
        deny_read=("private",),
        tail_lines=42,
        excerpt_lines=18,
        excerpt_chars=512,
        isolation_level="process",
        evidence_dir=tmp_path / "local/evidence",
        logs_dir=tmp_path / "local/logs",
    )


@pytest.mark.parametrize(
    ("kind", "step"),
    [
        ("verify", VerifyStep("check", "true", 19, red_on_base=True, red_output="error")),
        (
            "evidence",
            EvidenceStep("collect", "true", ("nested/*.txt",), "report", 23, red_on_base=True),
        ),
    ],
)
def test_request_matches_host_protocol(batch, kind, step):
    setup = {
        "command": "true",
        "key": "setup-key",
        "sandbox": "host",
        "write": ("${HELMRAISER_WORKTREE}/cache",),
        "allowed_domains": ("setup.example",),
    }
    service = ServiceSpec(
        "cache", "cache:1", 6379, env={"DIR": "$HELMRAISER_WORKTREE"}, command=("start",)
    )
    batch = replace(
        batch,
        kind=kind,
        steps=(step,),
        env={"DIR": "${HELMRAISER_WORKTREE}/tmp"},
        setup=setup,
        services=(service,),
    )
    request = batch.request()
    assert request["protocol"] == host_exec.PROTOCOL
    assert {"isolation_level", "evidence_dir", "logs_dir"}.isdisjoint(request)
    parsed = host_exec._parse_request(request)
    assert (parsed.kind, parsed.run_id, parsed.project) == (
        kind,
        batch.run_id,
        remote_steps.project_key(batch.project),
    )
    assert (parsed.head, parsed.base) == (batch.head, batch.base)
    assert parsed.steps == batch.steps
    assert parsed.env == batch.env
    assert parsed.services == batch.services
    assert parsed.setup == (
        setup["command"],
        setup["key"],
        SetupConfig(setup["write"], setup["allowed_domains"], setup["sandbox"]),
    )
    assert (parsed.allowed_domains, parsed.deny_read) == (batch.allowed_domains, batch.deny_read)
    assert (parsed.tail_lines, parsed.failure.log_prefix) == (batch.tail_lines, batch.log_prefix)
    assert (parsed.failure.max_lines, parsed.failure.max_chars) == (
        batch.excerpt_lines,
        batch.excerpt_chars,
    )


def test_project_key(tmp_project, tmp_path):
    def digest(path):
        return hashlib.sha1(str(path.resolve()).encode()).hexdigest()[:10]

    alias = tmp_path / "alias"
    alias.symlink_to(tmp_project, target_is_directory=True)
    assert remote_steps.project_key(tmp_project) == f"project-{digest(tmp_project)}"
    assert remote_steps.project_key(alias) == remote_steps.project_key(tmp_project)
    unusual = tmp_path / ".odd prój!"
    assert remote_steps.project_key(unusual) == f"project-.odd-pr-j--{digest(unusual)}"
    assert remote_steps.project_key(Path("/")) == f"project-{digest(Path('/'))}"


@pytest.mark.parametrize(
    ("where", "reference"),
    [
        ("env", "$GH_TOKEN"),
        ("service", "${GH_TOKEN}"),
        ("command", "${GH_TOKEN}"),
        ("key", "$GH_TOKEN"),
        ("write", "${GH_TOKEN}"),
        ("allowed_domains", "$GH_TOKEN"),
    ],
)
def test_eligibility_checks_env_and_setup(batch, where, reference):
    template = f"private-prefix{reference}/private-suffix"
    if where == "env":
        batch = replace(batch, env={"TOKEN": template})
    elif where == "service":
        service = ServiceSpec("cache", "cache:1", 6379, env={"TOKEN": template})
        batch = replace(batch, services=(service,))
    else:
        setup = {
            "command": "true",
            "key": "key",
            "sandbox": None,
            "write": (),
            "allowed_domains": (),
        }
        setup[where] = (template,) if where in ("write", "allowed_domains") else template
        batch = replace(batch, setup=setup)
    assert remote_steps.ineligible_reason(batch) == "references local variable GH_TOKEN"


def test_eligibility_allows_host_templates_and_shell_variables(batch):
    setup = {
        "command": 'mkdir -p "$HELMRAISER_WORKTREE/cache"',
        "key": "key",
        "sandbox": "host",
        "write": ("${HELMRAISER_WORKTREE}/cache",),
        "allowed_domains": (),
    }
    batch = replace(
        batch,
        env={"DIR": "${HELMRAISER_WORKTREE}/tmp", "LITERAL": "$$IGNORED:$${ALSO_IGNORED}"},
        setup=setup,
        steps=(VerifyStep("shell", 'LOCAL=value; echo "$LOCAL"'),),
    )
    assert remote_steps.ineligible_reason(batch) is None


def test_eligibility_requires_process_isolation_and_no_host_step(batch):
    host_step = replace(batch.steps[0], sandbox="host")
    batch = replace(batch, steps=(host_step,), env={"TOKEN": "$GH_TOKEN"})
    assert remote_steps.ineligible_reason(replace(batch, isolation_level="none")) == (
        "requires process isolation"
    )
    assert remote_steps.ineligible_reason(batch) == "step uses sandbox: host"


def test_eligibility_checks_gitmodules_at_requested_head(batch):
    (batch.project / ".gitmodules").touch()
    assert remote_steps.ineligible_reason(batch) is None
    _git(batch.project, "add", ".gitmodules")
    _git(batch.project, "commit", "-m", "Add .gitmodules")
    head = _git(batch.project, "rev-parse", "HEAD")
    assert remote_steps.ineligible_reason(replace(batch, head=head)) == ".gitmodules in head commit"
    assert remote_steps.ineligible_reason(batch) is None


def test_acquire_slot(tmp_path):
    host = hosts.Host("lab", "dev@lab", 22, 2, tmp_path / "host", None)
    directory = tmp_path / "hosts/lab"
    with pytest.raises(RuntimeError, match="release first slot"):
        with remote_steps.acquire_slot(host, tmp_path) as first:
            assert Path(first.name) == directory / "slot-0.lock"
            with remote_steps.acquire_slot(host, tmp_path) as second:
                assert Path(second.name) == directory / "slot-1.lock"
                assert remote_steps.acquire_slot(host, tmp_path) is None
            with remote_steps.acquire_slot(host, tmp_path) as reuse:
                assert reuse.name == second.name
            raise RuntimeError("release first slot")

    with remote_steps.acquire_slot(host, tmp_path) as reuse:
        assert reuse.name == first.name
    assert {file.name for file in directory.iterdir()} == {"slot-0.lock", "slot-1.lock"}


def _executable(path, code):
    command = shlex.join([sys.executable, "-c", dedent(code)])
    path.write_text(f'#!/bin/sh\nexec {command} "$@"\n')
    path.chmod(0o755)
    return path


@pytest.fixture
def ssh_log(request):
    return request.getfixturevalue("_fake_ssh_fixture")


def test_batch_command_keeps_stdin_open(tmp_path, ssh_log):
    host = hosts.Host("lab", "dev@lab", 22, 1, tmp_path / "host root", None)
    executable = _executable(
        tmp_path / "host's executable",
        """
        import json, os, sys
        assert sys.argv[1:4] == ["host-exec", "run", "--root"], sys.argv
        assert sys.argv[4].endswith("/host root") and len(sys.argv) == 5
        request = json.loads(sys.stdin.buffer.readline())
        assert request == {"data": "x" * (256 * 1024)}
        os.set_blocking(0, False)
        try:
            os.read(0, 1)
            raise AssertionError("stdin unexpectedly ready before result")
        except BlockingIOError:
            pass
        finally:
            os.set_blocking(0, True)
        sys.stderr.write("x" * (256 * 1024) + "\\nlast diagnostic\\n")
        sys.stderr.flush()
        os.write(1, b'{"event":"phase"}\\n{"event":"result","ok":true}\\n')
        assert sys.stdin.read() == ""
        """,
    )
    result, status, stderr = remote_steps._run_batch_command(
        host, executable, {"data": "x" * (256 * 1024)}, time.monotonic() + 5
    )
    assert status == 0, stderr
    assert result == {"event": "result", "ok": True}
    assert stderr.endswith("\nlast diagnostic\n") and len(stderr) <= 4096


def test_batch_command_times_out_on_partial_line(tmp_path, ssh_log, monkeypatch):
    host = hosts.Host("lab", "dev@lab", 22, 1, tmp_path, None)
    executable = _executable(
        tmp_path / "partial",
        """
        import os, sys
        from pathlib import Path
        sys.stdin.readline()
        os.write(1, b'{"event":"res')
        Path(sys.argv[-1], "partial-written").touch()
        sys.stdin.read()
        """,
    )
    spawned = []
    popen = subprocess.Popen

    def record_child(*args, **kwargs):
        proc = popen(*args, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(remote_steps.subprocess, "Popen", record_child)
    with pytest.raises(TimeoutError, match="host batch timed out"):
        remote_steps._run_batch_command(host, executable, {}, time.monotonic() + 1)
    assert (tmp_path / "partial-written").is_file()
    assert len(spawned) == 1 and spawned[0].returncode is not None
    assert all(pipe.closed for pipe in (spawned[0].stdin, spawned[0].stdout, spawned[0].stderr))


def test_batch_command_collects_unreachable_status(tmp_path, ssh_log, monkeypatch):
    host = hosts.Host("lab", "dev@lab", 2222, 1, tmp_path, None)
    monkeypatch.setenv("FAKE_SSH_UNREACHABLE", "1")
    result, status, stderr = remote_steps._run_batch_command(
        host, tmp_path / "unused", {"data": "x" * (256 * 1024)}, time.monotonic() + 5
    )
    assert result is None and status == 255
    assert remote_steps._failure_reason(status, stderr).startswith("unreachable: ssh:")


@pytest.mark.parametrize(
    ("kind", "result"),
    [
        ("verify", VerifyResult("lint", False, 1, 2.3, "tail", log="/host/logs/lint.log")),
        (
            "evidence",
            EvidenceResult("collect", True, 0, 2.3, ["a.txt"], [], "tail", "criteria"),
        ),
    ],
)
def test_decode_results_rebases_log(batch, kind, result):
    batch = replace(batch, kind=kind)
    payload = {"kind": kind, "results": [{**result.as_dict(), "other_field": 42}]}
    expected = (
        replace(result, log=str(batch.logs_dir / Path(result.log).name)) if result.log else result
    )
    assert remote_steps._decode_results(batch, payload) == [expected]
    assert remote_steps._decode_results(batch, {"kind": kind, "results": []}) == []


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        ({"kind": "evidence", "results": []}, "kind does not match"),
        ({"kind": "verify", "results": {}}, "must be an array"),
        ({"kind": "verify", "results": ["invalid"]}, "must be an object"),
        ({"kind": "verify", "results": [{}]}, "missing required fields"),
    ],
)
def test_decode_results_rejects_invalid_payload(batch, payload, error):
    with pytest.raises(ValueError, match=error):
        remote_steps._decode_results(batch, payload)


def _fetch_executable(path, files, *, links=None, status=0):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for name, contents in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(contents)
            archive.addfile(info, io.BytesIO(contents))
        for name, link in (links or {}).items():
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = link
            archive.addfile(info)
    encoded = base64.b64encode(data.getvalue())
    return _executable(
        path,
        f"""
        import base64, sys
        assert sys.argv[1:5] == ["host-exec", "fetch", {RUN_ID!r}, "--root"], sys.argv
        assert sys.stdin.read() == ""
        sys.stdout.buffer.write(base64.b64decode({encoded!r}))
        sys.exit({status})
        """,
    )


def test_fetch_overlays_output(batch, tmp_path, ssh_log):
    host = hosts.Host("lab", "dev@lab", 22, 1, tmp_path, None)
    executable = _fetch_executable(
        tmp_path / "fetch",
        {
            "evidence/sub/result.txt": b"artifact",
            "evidence/replaced.txt": b"new artifact",
            "logs/lint.log": b"new log",
            "elsewhere.txt": b"ignored",
        },
        links={"evidence/archive-link": "replaced.txt"},
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    protected = outside / "safe.txt"
    protected.write_text("do not overwrite")
    batch.evidence_dir.mkdir(parents=True)
    batch.logs_dir.mkdir()
    (batch.evidence_dir / "replaced.txt").symlink_to(protected)
    (batch.evidence_dir / "sub").symlink_to(outside, target_is_directory=True)
    (batch.logs_dir / "lint.log").write_text("old log")
    (batch.logs_dir / "keep.log").write_text("existing log")

    remote_steps._fetch_outputs(host, executable, batch)

    assert (batch.evidence_dir / "sub/result.txt").read_text() == "artifact"
    replaced = batch.evidence_dir / "replaced.txt"
    assert not replaced.is_symlink() and replaced.read_text() == "new artifact"
    assert not (batch.evidence_dir / "archive-link").is_symlink()
    assert (batch.logs_dir / "lint.log").read_text() == "new log"
    assert (batch.logs_dir / "keep.log").read_text() == "existing log"
    assert protected.read_text() == "do not overwrite"
    assert not (outside / "result.txt").exists()
    assert not (batch.evidence_dir.parent / "elsewhere.txt").exists()


def test_fetch_rejects_escaping_archive(batch, tmp_path, ssh_log):
    host = hosts.Host("lab", "dev@lab", 22, 1, tmp_path, None)
    executable = _fetch_executable(
        tmp_path / "fetch", {"evidence/result.txt": b"not published", "../escape": b"bad"}
    )
    with pytest.raises(tarfile.FilterError):
        remote_steps._fetch_outputs(host, executable, batch)
    assert not batch.evidence_dir.exists()
    assert not batch.logs_dir.exists()
