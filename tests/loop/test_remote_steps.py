"""Local remote-step client tests, without live SSH or services."""

import base64
import fcntl
import hashlib
import io
import json
import os
import shlex
import subprocess
import sys
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from textwrap import dedent

import pytest

from helmraiser import hosts
from helmraiser.loop import host_exec, remote_steps
from helmraiser.loop.evidence import EvidenceResult
from helmraiser.loop.runner import run_record
from helmraiser.loop.verify import VerifyResult
from helmraiser.pipeline.run_identity import resolve_run_id
from helmraiser.task.model import EvidenceStep, VerifyStep
from helmraiser.task.project import ServiceSpec, SetupConfig
from tests.loop.test_host_exec import FAKE_SRT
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
        remote_refs=("refs/tags/*",),
    )
    request = batch.request()
    assert request["protocol"] == host_exec.PROTOCOL
    assert "remote_refs" not in request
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


@pytest.mark.parametrize("reference", ["$PATH", "${PATH}"])
def test_eligibility_allows_batch_env_that_extends_path(batch, reference):
    batch = replace(batch, env={"PATH": f"/opt/node/22/bin:{reference}"})
    assert remote_steps.ineligible_reason(batch) is None


@pytest.mark.parametrize(
    "where", ["env", "service", "command", "key", "write", "allowed_domains", "path"]
)
def test_eligibility_extends_path_rejects_other_references(batch, where):
    batch = replace(batch, env={"PATH": "/opt/node/22/bin:$PATH"})
    variable = "PATH"
    if where == "path":
        batch = replace(batch, env={"PATH": "/opt/node/22/bin:$PATH:$HOME"})
        variable = "HOME"
    elif where == "env":
        batch = replace(batch, env={**batch.env, "OTHER": "$PATH"})
    elif where == "service":
        service = ServiceSpec("cache", "cache:1", 6379, env={"PATH": "$PATH"})
        batch = replace(batch, services=(service,))
    else:
        setup = {
            "command": "true",
            "key": "key",
            "sandbox": None,
            "write": (),
            "allowed_domains": (),
        }
        setup[where] = ("$PATH",) if where in ("write", "allowed_domains") else "$PATH"
        batch = replace(batch, setup=setup)
    assert remote_steps.ineligible_reason(batch) == f"references local variable {variable}"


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


def _fetch_executable(path, files, *, links=None, hard_links=None, status=0):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for name, contents in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(contents)
            archive.addfile(info, io.BytesIO(contents))
        for link_type, targets in ((tarfile.SYMTYPE, links), (tarfile.LNKTYPE, hard_links)):
            for name, link in (targets or {}).items():
                info = tarfile.TarInfo(name)
                info.type = link_type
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

    remote_steps._fetch_outputs(host, executable, batch, ())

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
        remote_steps._fetch_outputs(host, executable, batch, ())
    assert not batch.evidence_dir.exists()
    assert not batch.logs_dir.exists()


@dataclass
class RemoteRun:
    batch: remote_steps.StepBatch
    config: dict
    host: hosts.Host
    data_dir: Path
    ssh_log: Path
    events: list[tuple[str, dict]] = field(default_factory=list)

    @property
    def worktree(self):
        key = remote_steps.project_key(self.batch.project)
        return self.host.root / "worktrees" / key / self.batch.run_id

    @property
    def mirror(self):
        return self.host.root / "repos" / f"{remote_steps.project_key(self.batch.project)}.git"

    @property
    def drop_attempts(self):
        return self.data_dir / "hosts" / self.host.name / f"drop-{self.batch.run_id}.json"

    def on_event(self, kind, payload):
        self.events.append((kind, payload))

    def run(self, batch=None):
        return remote_steps.run_remote_batch(
            batch or self.batch, self.config, self.data_dir, self.on_event
        )


@pytest.fixture
def remote_host(batch, tmp_path, ssh_log, fake_docker, monkeypatch):
    ssh_log.touch()
    (batch.project / ".gitignore").write_text(".venv/\n")
    _git(batch.project, "add", ".gitignore")
    _git(batch.project, "commit", "-m", "Ignore the setup marker")
    batch = replace(batch, head=_git(batch.project, "rev-parse", "HEAD"))
    monkeypatch.setattr(hosts, "code_commit", lambda: (batch.head, batch.project))
    monkeypatch.setattr(remote_steps, "_EXECUTABLES", {})
    entrypoint = f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m helmraiser "$@"\n'
    monkeypatch.setattr(
        hosts,
        "BUILD_VENV",
        "mkdir -p {dest}/.venv/bin\n"
        f"printf %s {shlex.quote(entrypoint)} > {{dest}}/.venv/bin/helmraiser\n"
        "chmod +x {dest}/.venv/bin/helmraiser\n",
    )

    (tmp_path / "sitecustomize.py").write_text(dedent("""\
        import os, sys
        if sys.orig_argv[1:3] == ["-m", "helmraiser"]:
            from helmraiser.isolation.process import ProcessIsolation
            ProcessIsolation.check_available = lambda self: None
            if os.environ.get("HOST_EXEC_TEST_FETCH_LIMIT"):
                from helmraiser.loop import host_exec
                host_exec.FETCH_MAX_BYTES = 0
        """))
    src = Path(host_exec.__file__).resolve().parents[2]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(map(str, (tmp_path, src))))
    monkeypatch.delenv("HOST_EXEC_TEST_FETCH_LIMIT", raising=False)
    log = tmp_path / "srt.log"
    srt = _executable(
        tmp_path / "srt", f"import os\nos.environ['FAKE_SRT_LOG'] = {str(log)!r}\n" + FAKE_SRT
    )
    root = tmp_path / "lab's host root"
    root.mkdir()
    (root / "config.json").write_text(
        json.dumps({"isolation": {"srt": str(srt), "tmpdir": str(tmp_path / "srt-tmp")}})
    )
    config = {
        "hosts": {"lab": {"ssh": "dev@lab", "root": str(root), "port": 2222}},
        "remote_projects": {str(batch.project.resolve()): ["lab"]},
    }
    return RemoteRun(batch, config, hosts.load_hosts(config)["lab"], tmp_path / "local", ssh_log)


def test_verify_runs_on_remote_host(remote_host):
    remote = remote_host
    (remote.batch.project / "not-committed.txt").touch()
    results = remote.run()
    assert results is not None and len(results) == 1, remote.events
    (result,) = results
    assert isinstance(result, VerifyResult) and result.passed
    assert result.tail == str(remote.worktree)
    assert result.sandbox == "srt"
    assert not (remote.worktree / "not-committed.txt").exists()
    ref = f"refs/helmraiser/runs/{remote.batch.run_id}"
    assert remote.batch.head != remote.batch.base
    assert _git(remote.mirror, "rev-parse", f"{ref}/head", f"{ref}/base").splitlines() == [
        remote.batch.head,
        remote.batch.base,
    ]
    assert _git(remote.mirror, "for-each-ref", "--format=%(refname)").splitlines() == [
        f"{ref}/base",
        f"{ref}/head",
    ]
    ((event, payload),) = remote.events
    assert event == "host_batch"
    assert payload["host"] == "lab" and payload["kind"] == "verify"
    assert payload["code_commit"] == remote.batch.head
    assert set(payload["timings"]) == {"sync", "setup", "services", "steps"}
    assert payload["seconds"] >= max(payload["timings"].values())


def test_verify_extends_path_from_host_environment(remote_host, tmp_path, monkeypatch):
    # The literal $PATH in this entry must survive the host's substitution.
    host_path = f"{tmp_path / 'host-$PATH'}:{os.environ['PATH']}"
    monkeypatch.setenv("PATH", str(tmp_path / "client-bin"), prepend=os.pathsep)
    capture = tmp_path / "batch-request.jsonl"
    ssh_argv = hosts.ssh_argv

    def capture_host_request(host, command):
        if shlex.split(command)[1:3] == ["host-exec", "run"]:
            command = f"tee {shlex.quote(str(capture))} | PATH={shlex.quote(host_path)} {command}"
        return ssh_argv(host, command)

    monkeypatch.setattr(hosts, "ssh_argv", capture_host_request)
    tool_dir = tmp_path / "tool-bin"
    tool_dir.mkdir()
    template = f"{tool_dir}:${{PATH}}"
    batch = replace(
        remote_host.batch,
        env={"PATH": template},
        steps=(VerifyStep("path", "printf '%s\\n' \"$PATH\""),),
    )
    results = remote_host.run(batch)

    assert results is not None and len(results) == 1, remote_host.events
    (result,) = results
    assert isinstance(result, VerifyResult) and result.passed
    assert result.sandbox == "srt"
    assert json.loads(capture.read_text())["env"]["PATH"] == template
    assert result.tail == f"{tool_dir}:{host_path}"
    ((event, payload),) = remote_host.events
    assert event == "host_batch" and payload["host"] == remote_host.host.name


@pytest.mark.parametrize("configured", [True, False], ids=["configured", "unconfigured"])
def test_verify_with_and_without_project_refs(remote_host, configured):
    batch = remote_host.batch
    release_ref = "refs/remotes/origin/release/v1"
    tag_ref = "refs/tags/v1"
    sha = _git(batch.project, "commit-tree", f"{batch.base}^{{tree}}", "-p", batch.base, "-m", "v1")
    _git(batch.project, "update-ref", release_ref, sha)
    _git(batch.project, "update-ref", tag_ref, batch.base)
    assert (
        _git(batch.project, "for-each-ref", "--contains", sha, "--format=%(refname)") == release_ref
    )

    command = (
        f"refs=$(git for-each-ref --contains {sha} --format='%(refname)' "
        f'refs/remotes/origin/release/) && test "$refs" = {release_ref}'
    )
    patterns = ("refs/remotes/origin/release/*", "refs/tags/*") if configured else ()
    results = remote_host.run(
        replace(batch, steps=(VerifyStep("release-reachable", command),), remote_refs=patterns)
    )

    assert results is not None, remote_host.events
    (result,) = results
    assert isinstance(result, VerifyResult) and result.passed is configured
    assert [event for event, _ in remote_host.events] == ["host_batch"]
    copied_refs = _git(
        remote_host.mirror, "for-each-ref", "--format=%(refname)", "refs/remotes/", "refs/tags/"
    ).splitlines()
    assert copied_refs == ([release_ref, tag_ref] if configured else [])

    calls = [json.loads(line) for line in remote_host.ssh_log.read_text().splitlines()]
    pushes = [
        call
        for call in calls
        if call[-1].startswith("git-receive-pack ")
        and shlex.split(call[-1])[1] == str(remote_host.mirror)
    ]
    assert len(pushes) == (2 if configured else 1)


@pytest.mark.parametrize("configured", [True, False], ids=["configured", "unconfigured"])
def test_project_refs_do_not_follow_unrequested_tags(remote_host, configured):
    batch = remote_host.batch
    project = batch.project
    release_ref = "refs/remotes/origin/release/v1"
    release_tip = _git(
        project, "commit-tree", f"{batch.base}^{{tree}}", "-p", batch.base, "-m", "v1"
    )
    _git(project, "update-ref", release_ref, release_tip)
    _git(project, "config", "push.followTags", "true")
    _git(project, "tag", "--no-sign", "-a", "-m", "Run tag", "run-tag", batch.head)
    _git(project, "tag", "--no-sign", "-a", "-m", "Release tag", "release-tag", release_tip)

    patterns = ("refs/remotes/origin/release/*",) if configured else ()
    results = remote_host.run(replace(batch, remote_refs=patterns))

    assert results is not None and results[0].passed, remote_host.events
    copied_refs = _git(
        remote_host.mirror, "for-each-ref", "--format=%(refname)", "refs/remotes/", "refs/tags/"
    ).splitlines()
    assert copied_refs == ([release_ref] if configured else ["refs/tags/run-tag"])


def test_project_refs_prune_preserves_other_run_refs(remote_host):
    batch = replace(remote_host.batch, remote_refs=("refs/remotes/origin/release/*",))
    release_ref = "refs/remotes/origin/release/v1"
    run_ref = f"refs/helmraiser/runs/{batch.run_id}"
    _git(batch.project, "update-ref", release_ref, batch.head)

    results = remote_host.run(batch)
    assert results is not None and results[0].passed, remote_host.events
    assert _git(remote_host.mirror, "rev-parse", release_ref) == batch.head
    assert _git(
        remote_host.mirror, "rev-parse", f"{run_ref}/head", f"{run_ref}/base"
    ).splitlines() == [
        batch.head,
        batch.base,
    ]

    _git(batch.project, "update-ref", "-d", release_ref)
    results = remote_host.run(replace(batch, run_id=resolve_run_id()))

    assert results is not None and results[0].passed, remote_host.events
    assert not _git(remote_host.mirror, "for-each-ref", "--format=%(refname)", release_ref)
    assert _git(
        remote_host.mirror, "rev-parse", f"{run_ref}/head", f"{run_ref}/base"
    ).splitlines() == [
        batch.head,
        batch.base,
    ]


def test_project_refs_allow_no_matches(remote_host):
    batch = replace(remote_host.batch, remote_refs=("refs/tags/missing/*",))

    results = remote_host.run(batch)

    assert results is not None and results[0].passed, remote_host.events
    assert [event for event, _ in remote_host.events] == ["host_batch"]


def test_project_refs_push_failure_falls_back(remote_host):
    batch = replace(remote_host.batch, remote_refs=("refs/remotes/origin/release/*",))
    _git(batch.project, "init", "--bare", str(remote_host.mirror))
    _git(remote_host.mirror, "config", "receive.hideRefs", "refs/remotes/origin/release/")
    _git(batch.project, "update-ref", "refs/remotes/origin/release/v1", batch.head)

    assert remote_host.run(batch) is None

    run_ref = f"refs/helmraiser/runs/{batch.run_id}"
    assert _git(
        remote_host.mirror, "rev-parse", f"{run_ref}/head", f"{run_ref}/base"
    ).splitlines() == [
        batch.head,
        batch.base,
    ]
    assert not (remote_host.host.root / "runs" / batch.run_id).exists()
    ((event, payload),) = remote_host.events
    assert (event, payload["host"], payload["kind"]) == ("host_fallback", "lab", "verify")
    assert payload["reason"].startswith("mirror refs push:")


def _evidence_batch(batch):
    step = EvidenceStep(
        "collect",
        'cd "$HELMRAISER_EVIDENCE_DIR"; mkdir -p nested; echo artifact > nested/data.txt; '
        "printf 'line %s\\n' {1..120}; exit 7",
        ("nested/*.txt",),
        "report",
    )
    return replace(batch, kind="evidence", log_prefix="evidence", steps=(step,))


def test_evidence_fetches_artifacts_and_failed_step_log(remote_host):
    batch = _evidence_batch(remote_host.batch)
    results = remote_host.run(batch)
    assert results is not None and len(results) == 1, remote_host.events
    (result,) = results
    assert isinstance(result, EvidenceResult) and not result.ok and result.exit_code == 7
    assert result.artifacts == ["nested/data.txt"] and not result.missing
    assert (batch.evidence_dir / "nested/data.txt").read_text() == "artifact\n"
    log = batch.logs_dir / "evidence-1-collect.log"
    assert result.log == str(log)
    assert log.read_text() == "".join(f"line {n}\n" for n in range(1, 121))
    assert len(result.tail) < len(log.read_text())
    assert [name for name, _ in remote_host.events] == ["host_batch"]


def test_second_batch_can_replace_artifact_file_with_directory(remote_host):
    for command, artifact, expected in (
        ("echo first > report", "report", "first\n"),
        (
            "rm report && mkdir report && echo second > report/index.txt",
            "report/index.txt",
            "second\n",
        ),
    ):
        step = EvidenceStep(
            "collect", f'cd "$HELMRAISER_EVIDENCE_DIR" && {command}', (artifact,), "report"
        )
        batch = replace(remote_host.batch, kind="evidence", steps=(step,))
        results = remote_host.run(batch)
        assert results is not None and len(results) == 1, remote_host.events
        assert results[0].ok and results[0].artifacts == [artifact]
        assert (batch.evidence_dir / artifact).read_text() == expected
    assert [event for event, _ in remote_host.events] == ["host_batch", "host_batch"]


@pytest.mark.parametrize("kind", ["verify", "evidence"])
def test_missing_reported_log_falls_back_before_publishing(remote_host, monkeypatch, kind):
    if kind == "verify":
        batch = replace(remote_host.batch, steps=(VerifyStep("check", "exit 1"),))
    else:
        batch = _evidence_batch(remote_host.batch)
    batch.logs_dir.mkdir(parents=True)
    stale_log = batch.logs_dir / f"{batch.log_prefix}-1-{batch.steps[0].name}.log"
    stale_log.write_text("previous batch")
    fetch = remote_steps._fetch_outputs

    def fetch_without_reported_log(host, executable, batch, results):
        (host.root / "runs" / batch.run_id / "logs" / stale_log.name).unlink()
        fetch(host, executable, batch, results)

    monkeypatch.setattr(remote_steps, "_fetch_outputs", fetch_without_reported_log)
    assert remote_host.run(batch) is None
    ((event, payload),) = remote_host.events
    assert (event, payload["host"], payload["kind"]) == ("host_fallback", "lab", kind)
    assert "log" in payload["reason"]
    assert stale_log.read_text() == "previous batch"
    assert not batch.evidence_dir.exists()


def test_reported_symlink_artifact_falls_back_even_if_a_stale_file_exists(remote_host):
    step = EvidenceStep(
        "collect",
        'cd "$HELMRAISER_EVIDENCE_DIR" && echo fresh > report.json && ln -s report.json latest.json',
        ("latest.json",),
        "current report",
    )
    batch = replace(remote_host.batch, kind="evidence", steps=(step,))
    batch.evidence_dir.mkdir(parents=True)
    local_artifact = batch.evidence_dir / "latest.json"
    local_artifact.write_text("stale\n")

    assert remote_host.run(batch) is None
    remote_artifact = remote_host.host.root / "runs" / batch.run_id / "evidence/latest.json"
    assert remote_artifact.is_symlink() and remote_artifact.read_text() == "fresh\n"
    ((event, payload),) = remote_host.events
    assert (event, payload["host"], payload["kind"]) == ("host_fallback", "lab", "evidence")
    assert "artifact" in payload["reason"]
    assert local_artifact.read_text() == "stale\n"
    assert not (batch.evidence_dir / "report.json").exists()


def test_same_run_reuses_setup_and_synced_executable(remote_host, monkeypatch):
    calls = []
    ensure_code = hosts.ensure_code

    def record_sync(*args):
        calls.append(args)
        return ensure_code(*args)

    monkeypatch.setattr(hosts, "ensure_code", record_sync)
    batch = replace(
        remote_host.batch,
        setup={
            "command": "mkdir -p .venv; echo setup >> .venv/marker",
            "key": "unchanged",
            "sandbox": None,
            "write": (),
            "allowed_domains": (),
        },
    )
    assert remote_host.run(batch), remote_host.events
    assert remote_host.run(batch), remote_host.events
    assert (remote_host.worktree / ".venv/marker").read_text() == "setup\n"
    assert calls == [(remote_host.host, batch.head, batch.project)]


def test_no_opt_in_is_silent(remote_host):
    remote_host.config.pop("remote_projects")
    assert remote_host.run() is None
    assert not remote_host.events
    assert remote_host.ssh_log.read_text() == ""
    assert not (remote_host.data_dir / "hosts").exists()


@pytest.mark.parametrize(
    ("entry", "remote_kinds"),
    [
        ({"verify": ["lab"]}, {"verify"}),
        ({"evidence": ["lab"]}, {"evidence"}),
        (["lab"], {"verify", "evidence"}),
    ],
)
def test_remote_stage_batch_dispatch(remote_host, entry, remote_kinds):
    verify = remote_host.batch
    remote_host.config["remote_projects"][str(verify.project.resolve())] = entry
    step = EvidenceStep(
        "collect",
        'echo artifact > "$HELMRAISER_EVIDENCE_DIR/report.txt"',
        ("report.txt",),
        "report",
    )
    evidence = replace(verify, kind="evidence", log_prefix="evidence", steps=(step,))

    for batch in (verify, evidence):
        events = remote_host.events.copy()
        ssh_log = remote_host.ssh_log.read_text()
        results = remote_host.run(batch)
        if batch.kind not in remote_kinds:
            assert results is None
            assert remote_host.events == events
            assert remote_host.ssh_log.read_text() == ssh_log
            continue

        assert results is not None and len(results) == 1, remote_host.events
        (result,) = results
        if batch.kind == "verify":
            assert isinstance(result, VerifyResult) and result.passed
        else:
            assert isinstance(result, EvidenceResult) and result.ok
            assert result.artifacts == ["report.txt"]
        assert [
            (event, payload["kind"], payload["host"])
            for event, payload in remote_host.events[len(events) :]
        ] == [("host_batch", batch.kind, "lab")]
        assert len(remote_host.ssh_log.read_text()) > len(ssh_log)


@pytest.mark.parametrize("reason", ["GH_TOKEN", "sandbox: host", ".gitmodules"])
def test_ineligible_batch_falls_back_without_ssh(remote_host, reason):
    batch = remote_host.batch
    if reason == "GH_TOKEN":
        batch = replace(batch, env={"TOKEN": "$GH_TOKEN"})
    elif reason == "sandbox: host":
        batch = replace(batch, steps=(replace(batch.steps[0], sandbox="host"),))
    else:
        (batch.project / ".gitmodules").touch()
        _git(batch.project, "add", ".gitmodules")
        _git(batch.project, "commit", "-m", "Add .gitmodules")
        batch = replace(batch, head=_git(batch.project, "rev-parse", "HEAD"))
    assert remote_host.run(batch) is None
    ((event, payload),) = remote_host.events
    assert (event, payload["host"], payload["kind"]) == ("host_fallback", None, "verify")
    assert payload["reason"].startswith("ineligible: ") and reason in payload["reason"]
    assert remote_host.ssh_log.read_text() == ""


def test_no_free_slot_falls_back_without_ssh(remote_host):
    remote = remote_host
    with remote_steps.acquire_slot(remote.host, remote.data_dir):
        assert remote.run() is None
    assert remote.events == [
        ("host_fallback", {"host": None, "kind": "verify", "reason": "no free slot"})
    ]
    assert remote.ssh_log.read_text() == ""


def _add_second_host(remote):
    remote.config["hosts"]["second"] = {"ssh": "dev@second", "root": str(remote.host.root)}
    remote.config["remote_projects"][str(remote.batch.project.resolve())].append("second")


def test_first_free_opted_in_host_is_selected(remote_host):
    remote = remote_host
    _add_second_host(remote)
    with remote_steps.acquire_slot(remote.host, remote.data_dir):
        assert remote.run(), remote.events
    ((event, payload),) = remote.events
    assert event == "host_batch" and payload["host"] == "second"
    ssh_calls = [json.loads(line) for line in remote.ssh_log.read_text().splitlines()]
    assert ssh_calls and all("dev@second" in call for call in ssh_calls)


def test_unreachable_host_falls_back_and_releases_slot(remote_host, monkeypatch):
    remote = remote_host
    _add_second_host(remote)
    monkeypatch.setenv("FAKE_SSH_UNREACHABLE", "1")
    assert remote.run() is None
    ((event, payload),) = remote.events
    assert (event, payload["host"], payload["kind"]) == ("host_fallback", "lab", "verify")
    assert "Connection refused" in payload["reason"]
    assert "dev@second" not in remote.ssh_log.read_text()
    slot = remote_steps.acquire_slot(remote.host, remote.data_dir)
    assert slot is not None
    slot.close()
    assert not remote_steps._EXECUTABLES


def test_setup_failure_event_is_not_generic_fallback(remote_host):
    batch = replace(
        remote_host.batch,
        setup={
            "command": "echo bad setup; exit 13",
            "key": "first",
            "sandbox": None,
            "write": (),
            "allowed_domains": (),
        },
    )
    assert remote_host.run(batch) is None
    ((event, payload),) = remote_host.events
    assert event == "host_setup_failed" and payload["host"] == "lab"
    assert payload["setup"]["exit_code"] == 13 and payload["setup"]["tail"] == "bad setup"
    assert not batch.logs_dir.exists()


@pytest.mark.parametrize(
    ("output", "status", "reason"),
    [
        ("nonsense", 0, "malformed host JSON"),
        (None, 0, "missing host result"),
        (json.dumps({"event": "result", "ok": True}), 9, "exit 9"),
        (
            json.dumps({"event": "result", "ok": False, "error": "missing_commit"}),
            3,
            "missing_commit",
        ),
    ],
)
def test_batch_protocol_failures_fall_back(
    remote_host, tmp_path, monkeypatch, output, status, reason
):
    executable = _executable(
        tmp_path / "bad host",
        f"import sys\nsys.stdin.readline()\nif {output is not None}: print({output!r})\nsys.exit({status})",
    )
    monkeypatch.setattr(hosts, "ensure_code", lambda *args: executable)
    assert remote_host.run() is None
    ((event, payload),) = remote_host.events
    assert event == "host_fallback" and payload["host"] == "lab"
    assert reason in payload["reason"]


def test_failed_fetch_does_not_publish_success(remote_host, monkeypatch):
    monkeypatch.setenv("HOST_EXEC_TEST_FETCH_LIMIT", "1")
    batch = _evidence_batch(remote_host.batch)
    assert remote_host.run(batch) is None
    ((event, payload),) = remote_host.events
    assert event == "host_fallback" and payload["kind"] == "evidence"
    assert "fetch" in payload["reason"] and "exceed" in payload["reason"]
    assert not batch.evidence_dir.exists() and not batch.logs_dir.exists()


def test_fetch_with_missing_hard_link_target_falls_back(remote_host, tmp_path, monkeypatch):
    fetch = _fetch_executable(
        tmp_path / "fetch",
        {"evidence/nested/data.txt": b"not published"},
        hard_links={"evidence/broken": "evidence/missing"},
    )
    executable = _executable(
        tmp_path / "host",
        f"""
        import os, sys
        if sys.argv[2] == "fetch":
            fetch = {str(fetch)!r}
            os.execv(fetch, [fetch, *sys.argv[1:]])
        os.execv(sys.executable, [sys.executable, "-m", "helmraiser", *sys.argv[1:]])
        """,
    )
    monkeypatch.setattr(hosts, "ensure_code", lambda *args: executable)
    batch = _evidence_batch(remote_host.batch)

    assert remote_host.run(batch) is None
    ((event, payload),) = remote_host.events
    assert (event, payload["host"], payload["kind"]) == ("host_fallback", "lab", "evidence")
    assert "archive" in payload["reason"]
    assert not batch.evidence_dir.exists() and not batch.logs_dir.exists()


def test_completed_empty_batch_is_not_fallback(remote_host):
    assert remote_host.run(replace(remote_host.batch, steps=())) == []
    assert [name for name, _ in remote_host.events] == ["host_batch"]


def test_drop_remote_run_is_idempotent(remote_host):
    remote = remote_host
    batch = _evidence_batch(remote.batch)
    assert remote.run(batch), remote.events
    run_dir = remote.host.root / "runs" / batch.run_id
    artifact = batch.evidence_dir / "nested/data.txt"
    assert remote.worktree.is_dir() and run_dir.is_dir()
    assert remote.mirror.is_dir() and artifact.is_file()
    remote.events.clear()
    remote.config.pop("remote_projects")

    for _ in range(2):
        remote_steps.drop_remote_run(
            remote.config, batch.project, batch.run_id, ["lab"], remote.on_event
        )
        assert not remote.worktree.exists() and not run_dir.exists()
        ref = f"refs/helmraiser/runs/{batch.run_id}/head"
        assert _git(remote.mirror, "rev-parse", ref) == batch.head
        assert artifact.read_text() == "artifact\n"
        assert not remote.events


def test_drop_remote_run_continues_after_failure(remote_host):
    remote = remote_host
    assert remote.run(), remote.events
    assert remote.worktree.is_dir()
    remote.events.clear()
    remote.ssh_log.write_text("")
    remote_steps.drop_remote_run(
        remote.config,
        remote.batch.project,
        remote.batch.run_id,
        ["unknown", "unknown", "lab", "lab"],
        remote.on_event,
    )
    assert remote.events == [("host_drop_failed", {"host": "unknown", "reason": "unknown host"})]
    assert not remote.worktree.exists()
    (ssh_call,) = [json.loads(line) for line in remote.ssh_log.read_text().splitlines()]
    assert shlex.split(ssh_call[-1])[1:] == [
        "host-exec",
        "drop",
        remote_steps.project_key(remote.batch.project),
        remote.batch.run_id,
        "--root",
        str(remote.host.root),
    ]


def test_drop_remote_run_reports_registry_load_error(tmp_path):
    events = []
    remote_steps.drop_remote_run(
        {"hosts": "invalid"},
        tmp_path,
        RUN_ID,
        iter(("beta", "alpha", "beta")),
        lambda event, payload: events.append((event, payload)),
    )

    assert events == [
        ("host_drop_failed", {"host": "beta", "reason": "load hosts: hosts must be an object"}),
        ("host_drop_failed", {"host": "alpha", "reason": "load hosts: hosts must be an object"}),
    ]


def test_drop_remote_run_reports_project_key_error_before_registry_error(tmp_path, monkeypatch):
    def fail_project_key(project):
        raise OSError("project path unavailable")

    monkeypatch.setattr(remote_steps, "project_key", fail_project_key)
    events = []
    remote_steps.drop_remote_run(
        {"hosts": "invalid"},
        tmp_path,
        RUN_ID,
        iter(("beta", "alpha", "beta")),
        lambda event, payload: events.append((event, payload)),
    )

    assert events == [
        ("host_drop_failed", {"host": "beta", "reason": "project path unavailable"}),
        ("host_drop_failed", {"host": "alpha", "reason": "project path unavailable"}),
    ]


def test_remote_checks_drop_only_touched_hosts(remote_host, monkeypatch):
    remote = remote_host
    lab = remote.host
    broken = replace(lab, name="broken")
    untouched = replace(lab, name="untouched")
    for host in (lab, broken):
        remote_steps._open_run_lock(host, remote.data_dir, RUN_ID).close()
    calls = []

    def drop(config, project, run_id, names, on_event):
        assert (config, project, run_id) == (remote.config, remote.batch.project, RUN_ID)
        (name,) = names
        calls.append(name)
        if name == broken.name:
            on_event("host_drop_failed", {"host": name, "reason": "refused"})

    monkeypatch.setattr(remote_steps, "drop_remote_run", drop)
    remote_steps.drop_ephemeral_remote_run(
        remote.config,
        remote.batch.project,
        remote.data_dir,
        RUN_ID,
        [lab, untouched, broken, lab],
        remote.on_event,
    )

    assert calls == [lab.name, broken.name]
    assert not remote_steps._run_lock_path(lab, remote.data_dir, RUN_ID).exists()
    assert remote_steps._run_lock_path(broken, remote.data_dir, RUN_ID).is_file()
    assert not remote_steps._run_lock_path(untouched, remote.data_dir, RUN_ID).exists()
    assert remote.events == [("host_drop_failed", {"host": broken.name, "reason": "refused"})]


def test_remote_checks_prune_does_not_recreate_removed_lock(remote_host, ledger, monkeypatch):
    remote = remote_host
    lock_path = remote_steps._run_lock_path(remote.host, ledger.db_path.parent, RUN_ID)
    remote_steps._open_run_lock(remote.host, ledger.db_path.parent, RUN_ID).close()
    open_path = Path.open

    def open_after_cleanup(path, *args, **kwargs):
        if path == lock_path:
            lock_path.unlink()
        return open_path(path, *args, **kwargs)

    def list_stale_run(host, pattern, *, parents=False):
        assert not parents, "prune should not look for the removed run's worktree"
        return [RUN_ID]

    monkeypatch.setattr(Path, "open", open_after_cleanup)
    monkeypatch.setattr(remote_steps, "_list_directories", list_stale_run)
    remote_steps.prune_remote_runs(remote.config, ledger, [remote.host.name], remote.on_event)

    assert not lock_path.exists()
    assert not remote.events
    assert remote.ssh_log.read_text() == ""


def test_prune_remote_runs_drops_finished_and_unknown_runs(remote_host, make_task, ledger):
    remote = remote_host
    remote.data_dir = ledger.db_path.parent
    assert remote.run(), remote.events  # Sets up a real mirror and an unknown linked worktree.
    remote.events.clear()
    remote.config.pop("remote_projects")
    runs = remote.host.root / "runs"
    worktrees = remote.worktree.parent
    unknown_dir = runs / resolve_run_id()
    unknown_dir.mkdir()
    remote_steps._open_run_lock(remote.host, remote.data_dir, unknown_dir.name).close()
    foreign_dir = runs / resolve_run_id()  # Dispatched from another data dir.
    foreign_dir.mkdir()
    invalid_dir = runs / "not-a-run"
    invalid_dir.mkdir()
    symlink = runs / resolve_run_id()
    symlink.symlink_to(invalid_dir, target_is_directory=True)

    paths = {}
    for status in ("landed", "awaiting_approval", "running", "verifying", "reviewing", "resuming"):
        run_id = resolve_run_id()
        task = make_task(task_id=status.replace("_", "-"))
        ledger.create_run(run_record(task, run_id, pi_version="0.87.1", started_at=1000.0))
        ledger.update_run(run_id, status=status)
        run_dir, worktree = runs / run_id, worktrees / run_id
        run_dir.mkdir()
        _git(remote.mirror, "worktree", "add", "--detach", str(worktree), remote.batch.head)
        paths[status] = (run_dir, worktree)

    remote_steps.prune_remote_runs(remote.config, ledger, ["lab", "lab"], remote.on_event)

    assert not remote.events
    assert all(not path.exists() for path in paths.pop("landed"))
    assert all(path.is_dir() for pair in paths.values() for path in pair)
    assert not remote.worktree.exists() and not (runs / remote.batch.run_id).exists()
    assert not unknown_dir.exists()
    assert foreign_dir.is_dir()
    assert invalid_dir.is_dir() and symlink.is_symlink()
    assert remote.mirror.is_dir()


@pytest.fixture
def stray_remote_worktree(remote_host, ledger):
    remote = remote_host
    remote.data_dir = ledger.db_path.parent
    assert remote.run(), remote.events  # Mirror, run directory and local run lock.
    _git(remote.mirror, "worktree", "remove", "--force", str(remote.worktree))
    remote.worktree.mkdir(parents=True)
    (remote.worktree / "keep").touch()
    remote.events.clear()
    remote.ssh_log.write_text("")
    return remote


def test_host_drop_recovery_prune_reports_git_error(stray_remote_worktree, ledger, monkeypatch):
    monkeypatch.setenv("LC_ALL", "C")
    remote = stray_remote_worktree
    run_id = remote.batch.run_id
    remote_steps.prune_remote_runs(remote.config, ledger, [remote.host.name], remote.on_event)

    ((event, payload),) = remote.events
    assert event == "host_drop_failed" and payload["host"] == remote.host.name
    assert payload["reason"].startswith(
        f"drop run {run_id}: host-exec drop: git worktree remove failed (exit 128):"
    )
    assert "is not a working tree" in payload["reason"]
    assert (remote.worktree / "keep").is_file()
    assert (remote.host.root / "runs" / run_id).is_dir()


def test_host_drop_recovery_prune_keeps_long_reason(stray_remote_worktree, ledger, monkeypatch):
    remote = stray_remote_worktree
    run_remote = hosts.run_remote
    detail = "host-exec drop: " + "x" * 250 + "useful detail" + "x" * 650 + "discarded tail"

    def refuse_drop(host, command, **kwargs):
        if shlex.split(command)[1:3] == ["host-exec", "drop"]:
            return subprocess.CompletedProcess([], 1, "", f"{detail}\n")
        return run_remote(host, command, **kwargs)

    monkeypatch.setattr(hosts, "run_remote", refuse_drop)
    remote_steps.prune_remote_runs(remote.config, ledger, [remote.host.name], remote.on_event)

    ((event, payload),) = remote.events
    assert event == "host_drop_failed" and payload["host"] == remote.host.name
    assert "useful detail" in payload["reason"]
    assert payload["reason"] == f"drop run {remote.batch.run_id}: {detail}"[:600]


def test_host_drop_recovery_prune_abandons_and_retries(stray_remote_worktree, ledger):
    remote = stray_remote_worktree
    run_id, host = remote.batch.run_id, remote.host.name
    for n in range(1, 6):
        remote.events.clear()
        remote_steps.prune_remote_runs(remote.config, ledger, [host], remote.on_event)

        abandoned = n == 5
        assert json.loads(remote.drop_attempts.read_text()) == {
            "attempts": n,
            "abandoned": abandoned,
        }
        event, payload = remote.events[0]
        assert event == "host_drop_failed" and payload["host"] == host
        assert payload["reason"].startswith(f"drop run {run_id}: ")
        assert remote.events[1:] == (
            [
                (
                    "host_drop_abandoned",
                    {"host": host, "run_id": run_id, "attempts": 5, "reason": payload["reason"]},
                )
            ]
            if abandoned
            else []
        )

    remote.events.clear()
    remote.ssh_log.write_text("")
    remote_steps.prune_remote_runs(remote.config, ledger, [host], remote.on_event)

    assert not remote.events
    (ssh_call,) = [json.loads(line) for line in remote.ssh_log.read_text().splitlines()]
    argv = shlex.split(ssh_call[-1])
    assert argv[:2] == ["sh", "-c"] and "/runs/*" in argv[2]

    remote.drop_attempts.unlink()
    remote.ssh_log.write_text("")
    remote_steps.prune_remote_runs(remote.config, ledger, [host], remote.on_event)

    assert [event for event, _ in remote.events] == ["host_drop_failed"]
    assert json.loads(remote.drop_attempts.read_text()) == {"attempts": 1, "abandoned": False}
    commands = [
        shlex.split(json.loads(line)[-1]) for line in remote.ssh_log.read_text().splitlines()
    ]
    assert any(argv[1:3] == ["host-exec", "drop"] and argv[4] == run_id for argv in commands)


def test_host_drop_recovery_prune_transport_does_not_count(
    stray_remote_worktree, ledger, monkeypatch
):
    remote = stray_remote_worktree
    run_remote = hosts.run_remote
    drop_calls = []

    def unable_to_drop(host, command, **kwargs):
        if shlex.split(command)[1:3] == ["host-exec", "drop"]:
            drop_calls.append(command)
            return subprocess.CompletedProcess([], 255, "", "Connection refused")
        return run_remote(host, command, **kwargs)

    monkeypatch.setattr(hosts, "run_remote", unable_to_drop)
    for _ in range(6):
        remote_steps.prune_remote_runs(remote.config, ledger, [remote.host.name], remote.on_event)

    assert len(drop_calls) == 6
    assert (
        remote.events
        == [
            (
                "host_drop_failed",
                {
                    "host": remote.host.name,
                    "reason": f"drop run {remote.batch.run_id}: unreachable: Connection refused",
                },
            )
        ]
        * 6
    )
    assert not remote.drop_attempts.exists()


def test_host_drop_recovery_prune_success_clears_attempts(stray_remote_worktree, ledger, make_task):
    remote = stray_remote_worktree
    run_id = remote.batch.run_id
    ledger.create_run(run_record(make_task(), run_id, pi_version="0.87.1", started_at=1000.0))
    ledger.update_run(run_id, status="failed")
    for _ in range(2):
        remote_steps.prune_remote_runs(remote.config, ledger, [remote.host.name], remote.on_event)

    assert [event for event, _ in remote.events] == ["host_drop_failed"] * 2
    assert json.loads(remote.drop_attempts.read_text()) == {"attempts": 2, "abandoned": False}
    (remote.worktree / "keep").unlink()
    remote.worktree.rmdir()
    remote.events.clear()
    remote_steps.prune_remote_runs(remote.config, ledger, [remote.host.name], remote.on_event)

    assert not (remote.host.root / "runs" / run_id).exists()
    assert not remote.drop_attempts.exists()
    assert not remote.events


@pytest.mark.parametrize("orphan", [False, True], ids=["empty-runs", "no-worktree"])
def test_prune_handles_unmatched_globs_under_a_strict_login_shell(
    remote_host, ledger, monkeypatch, orphan
):
    remote = remote_host
    run_dir = remote.host.root / "runs" / remote.batch.run_id
    run_dir.parent.mkdir()
    if orphan:
        run_dir.mkdir()
        remote_steps._open_run_lock(remote.host, ledger.db_path.parent, run_dir.name).close()
    run_remote = hosts.run_remote

    def strict_login_shell(host, command, **kwargs):
        # Bash's failglob reproduces zsh's NOMATCH without requiring zsh in the suite.
        return run_remote(host, shlex.join(["bash", "-O", "failglob", "-c", command]), **kwargs)

    monkeypatch.setattr(hosts, "run_remote", strict_login_shell)
    remote_steps.prune_remote_runs(remote.config, ledger, ["lab"], remote.on_event)

    assert not remote.events
    assert list(run_dir.parent.iterdir()) == []


def test_prune_does_not_drop_a_retried_batch(remote_host, make_task, ledger, monkeypatch):
    remote = remote_host
    remote.data_dir = ledger.db_path.parent
    run_id = remote.batch.run_id
    ledger.create_run(run_record(make_task(), run_id, pi_version="0.87.1", started_at=1000.0))
    assert remote.run(), remote.events
    ledger.update_run(run_id, status="failed")

    # Start the retry after the status check, just as the SSH drop begins. Let the
    # drop proceed once dispatch either waits on a lock or completes without one.
    can_drop = threading.Event()
    flock = fcntl.flock

    def notify_on_contention(fd, op):
        if op == fcntl.LOCK_EX:
            try:
                return flock(fd, op | fcntl.LOCK_NB)
            except BlockingIOError:
                can_drop.set()
        return flock(fd, op)

    drop = remote_steps._drop_on_host
    with ThreadPoolExecutor(max_workers=1) as pool:

        def retry_during_drop(host, key, run_id):
            ledger.update_run(run_id, status="verifying")
            retry = pool.submit(remote.run)
            retry.add_done_callback(lambda _: can_drop.set())
            assert can_drop.wait(30), "retry neither waited for the drop nor ran"
            drop(host, key, run_id)

        monkeypatch.setattr(fcntl, "flock", notify_on_contention)
        monkeypatch.setattr(remote_steps, "_drop_on_host", retry_during_drop)
        remote_steps.prune_remote_runs(remote.config, ledger, [remote.host.name], remote.on_event)

    assert [kind for kind, _ in remote.events] == ["host_batch", "host_batch"]
    assert ledger.get_run(run_id)["status"] == "verifying"
    assert remote.worktree.is_dir() and (remote.host.root / "runs" / run_id).is_dir()


def test_prune_checks_status_after_acquiring_run_lock(remote_host, make_task, ledger, monkeypatch):
    remote = remote_host
    run_id = remote.batch.run_id
    run_dir = remote.host.root / "runs" / run_id
    run_dir.mkdir(parents=True)
    ledger.create_run(run_record(make_task(), run_id, pi_version="0.87.1", started_at=1000.0))
    ledger.update_run(run_id, status="failed")

    flock = fcntl.flock

    def retry_before_lock(fd, op):
        ledger.update_run(run_id, status="resuming")
        return flock(fd, op)

    monkeypatch.setattr(fcntl, "flock", retry_before_lock)
    remote_steps.prune_remote_runs(remote.config, ledger, [remote.host.name], remote.on_event)

    assert run_dir.is_dir() and not remote.events
    assert ledger.get_run(run_id)["status"] == "resuming"


def test_prune_remote_runs_continues_after_listing_failure(remote_host, ledger, monkeypatch):
    remote = remote_host
    remote.data_dir = ledger.db_path.parent
    assert remote.run(), remote.events
    remote.events.clear()
    remote.config["hosts"]["broken"] = {"ssh": "dev@broken", "root": str(remote.host.root)}
    run_remote = hosts.run_remote

    def unable_to_list(host, command, **kwargs):
        if host.name == "broken":
            return subprocess.CompletedProcess([], 255, "", "Connection refused")
        return run_remote(host, command, **kwargs)

    monkeypatch.setattr(hosts, "run_remote", unable_to_list)
    remote_steps.prune_remote_runs(remote.config, ledger, ["broken", "lab"], remote.on_event)

    ((event, payload),) = remote.events
    assert event == "host_drop_failed" and payload["host"] == "broken"
    assert "list runs:" in payload["reason"] and "Connection refused" in payload["reason"]
    assert not remote.worktree.exists()
    assert not (remote.host.root / "runs" / remote.batch.run_id).exists()
