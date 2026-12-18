"""Remote host registry, transport, and readiness tests."""

import json
import os
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from helmraiser import code_snapshot, hosts


def test_load_hosts(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    loaded = hosts.load_hosts(
        {
            "hosts": {
                "Linux-1.dev": {
                    "ssh": "dev@lab",
                    "root": "/srv/helmraiser",
                    "identity": "~/.ssh/lab key",
                    "port": 2222,
                    "slots": 2,
                },
                "other": {"ssh": "dev@other", "root": "/home/dev/cache"},
            }
        }
    )
    host = loaded["Linux-1.dev"]
    assert host.as_dict() == {
        "name": "Linux-1.dev",
        "ssh": "dev@lab",
        "root": "/srv/helmraiser",
        "identity": str(tmp_path / ".ssh/lab key"),
        "port": 2222,
        "slots": 2,
    }
    with pytest.raises(FrozenInstanceError):
        host.slots = 3
    assert loaded["other"] == hosts.Host("other", "dev@other", 22, 1, Path("/home/dev/cache"), None)
    assert hosts.load_hosts({}) == {}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", "-lab"),
        ("name", "lab\n"),
        ("ssh", None),
        ("ssh", "lab"),
        ("ssh", "@lab"),
        ("ssh", "dev@"),
        ("ssh", "dev@@lab"),
        ("ssh", "dev@my lab"),
        ("ssh", "dev@la\0b"),
        ("ssh", "-dev@lab"),
        ("ssh", "dev@lab/path"),
        ("port", 0),
        ("port", 65536),
        ("port", "22"),
        ("port", True),
        ("slots", 0),
        ("slots", 1.5),
        ("slots", True),
        ("root", "~/cache"),
        ("root", "/srv/\0cache"),
        ("root", None),
        ("identity", "local-key"),
        ("identity", "/home/dev/key\0"),
        ("identity", "~helmraiser-test-no-such-user/key"),
    ],
)
def test_invalid_host_field(field, value):
    name = value if field == "name" else "lab"
    entry = {"ssh": "dev@lab", "root": "/srv/cache", field: value}
    with pytest.raises(ValueError) as exc:
        hosts.load_hosts({"hosts": {name: entry}})
    assert repr(name) in str(exc.value)
    assert f": {field}" in str(exc.value) or f"invalid {field}" in str(exc.value)


def test_invalid_registry():
    with pytest.raises(ValueError, match="hosts must be an object"):
        hosts.load_hosts({"hosts": []})
    with pytest.raises(ValueError, match="'lab': hosts entry must be an object"):
        hosts.load_hosts({"hosts": {"lab": []}})


def test_hosts_for_project(tmp_path):
    project = tmp_path / "checkout"
    project.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(project, target_is_directory=True)
    config = {
        "hosts": {
            "first": {"ssh": "dev@first", "root": "/srv/cache"},
            "second": {"ssh": "dev@second", "root": "/srv/cache"},
        },
        "remote_projects": {str(project.resolve()): ["second", "stale", "first"]},
    }
    assert [host.name for host in hosts.hosts_for_project(config, alias, "verify")] == [
        "second",
        "first",
    ]
    assert hosts.hosts_for_project(config, tmp_path, "verify") == []
    copy = hosts.load_remote_projects(config)
    copy[str(project.resolve())]["verify"].clear()
    assert config["remote_projects"][str(project.resolve())] == ["second", "stale", "first"]


@pytest.mark.parametrize("projects", [[], {1: []}, {"/project": "lab"}, {"/project": [False]}])
def test_invalid_remote_projects(projects):
    with pytest.raises(ValueError, match="remote_projects"):
        hosts.load_remote_projects({"remote_projects": projects})


def test_remote_stage_normalization_and_copy():
    projects = {"/legacy": ["second", "first"], "/split": {"evidence": ["first"]}}
    normalized = hosts.load_remote_projects({"remote_projects": projects})
    assert normalized == {
        "/legacy": {"verify": ["second", "first"], "evidence": ["second", "first"]},
        "/split": {"verify": [], "evidence": ["first"]},
    }
    normalized["/legacy"]["verify"].clear()
    assert normalized["/legacy"]["evidence"] == ["second", "first"]
    normalized["/split"]["evidence"].append("second")
    normalized["/split"].pop("verify")
    normalized.pop("/legacy")
    assert projects == {"/legacy": ["second", "first"], "/split": {"evidence": ["first"]}}


def test_remote_stage_host_order_skips_stale_names(tmp_path):
    config = {
        "hosts": {
            "first": {"ssh": "dev@first", "root": "/srv/cache"},
            "second": {"ssh": "dev@second", "root": "/srv/cache"},
        },
        "remote_projects": {
            str(tmp_path.resolve()): {"verify": ["first"], "evidence": ["second", "stale", "first"]}
        },
    }
    assert [host.name for host in hosts.hosts_for_project(config, tmp_path, "evidence")] == [
        "second",
        "first",
    ]
    assert [host.name for host in hosts.hosts_for_project(config, tmp_path, "verify")] == ["first"]


@pytest.mark.parametrize(
    "entry", [{"deploy": ["lab"]}, {"verify": "lab"}, {"evidence": [False]}, "lab"]
)
def test_remote_stage_invalid_entry(entry):
    with pytest.raises(ValueError, match="remote_projects.*'/project'"):
        hosts.load_remote_projects({"remote_projects": {"/project": entry}})


@pytest.fixture
def lab(tmp_path):
    return hosts.Host("lab", "dev@lab", 2222, 1, tmp_path / "lab's code cache", None)


@pytest.fixture
def fake_ssh(monkeypatch, tmp_path):
    script = Path(__file__).resolve().parent / "mocks" / "fake_ssh.py"
    log = tmp_path / "ssh.jsonl"
    monkeypatch.setenv("HELMRAISER_SSH", str(script))
    monkeypatch.setenv("FAKE_SSH_LOG", str(log))
    monkeypatch.delenv("FAKE_SSH_UNREACHABLE", raising=False)
    return log


@pytest.mark.parametrize("with_key", [False, True])
def test_ssh_argv(monkeypatch, tmp_path, with_key):
    binary = str(tmp_path / "my ssh")
    identity = tmp_path / "a 'key'" if with_key else None
    host = hosts.Host("lab", "dev@lab", 2222, 2, Path("/srv/cache"), identity)
    monkeypatch.delenv("HELMRAISER_SSH", raising=False)
    assert hosts.ssh_bin() == "ssh"
    monkeypatch.setenv("HELMRAISER_SSH", binary)
    expected = [binary, "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-p", "2222"]
    if identity:
        expected.extend(["-i", str(identity), "-o", "IdentitiesOnly=yes"])
    command = "printf '%s\\n' 'a b'"
    assert hosts.ssh_argv(host, command) == [*expected, "dev@lab", command]
    assert shlex.split(hosts.git_ssh_command(host)) == expected


def test_ssh_url():
    path = Path("/srv/lab's cache/code.git")
    ordinary = hosts.Host("lab", "dev%ops@lab", 22, 1, path.parent, None)
    ipv6 = hosts.Host("ipv6", "dev@2001:db8::1", 2222, 1, path.parent, None)
    assert hosts.ssh_url(ordinary, path) == "ssh://dev%25ops@lab:22/srv/lab%27s%20cache/code.git"
    assert hosts.ssh_url(ipv6, path) == "ssh://dev@[2001:db8::1]:2222/srv/lab%27s%20cache/code.git"


@pytest.mark.parametrize("input", [None, "", "message\n"])
def test_run_remote(lab, fake_ssh, input):
    command = "cat; echo problem >&2; exit 7"
    result = hosts.run_remote(lab, command, input=input, timeout=5)
    assert result.returncode == 7
    assert result.stdout == (input or "")
    assert result.stderr == "problem\n"
    assert json.loads(fake_ssh.read_text()) == hosts.ssh_argv(lab, command)[1:]


def test_run_remote_timeout(lab, monkeypatch):
    def timed_out(argv, **kwargs):
        assert kwargs["timeout"] == 0.5
        assert kwargs["stdin"] == subprocess.DEVNULL
        raise subprocess.TimeoutExpired(argv, 0.5, output=b"partial", stderr=b"warning: \xff")

    monkeypatch.setattr(hosts.subprocess, "run", timed_out)
    result = hosts.run_remote(lab, "true", timeout=0.5)
    assert result.returncode == 124
    assert result.stdout == "partial"
    assert "warning:" in result.stderr
    assert "timed out after 0.5 seconds" in result.stderr


def test_run_remote_missing_binary(lab, monkeypatch, tmp_path):
    monkeypatch.setenv("HELMRAISER_SSH", str(tmp_path / "no-ssh"))
    result = hosts.run_remote(lab, "true", timeout=5)
    assert result.returncode != 0
    assert "no-ssh" in result.stderr


def _git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.mark.parametrize("snapshot", [None, ""])
def test_code_commit_from_checkout(tmp_project, tmp_path, monkeypatch, snapshot):
    if snapshot is not None:
        monkeypatch.setenv(code_snapshot.SNAPSHOT_ENV, snapshot)
    package = tmp_project / "src/helmraiser"
    package.mkdir(parents=True)
    monkeypatch.setattr(code_snapshot, "package_dir", lambda: package.resolve())
    monkeypatch.setenv(code_snapshot.SOURCE_REPO_ENV, str(tmp_path / "not-the-repo"))
    assert hosts.code_commit() == (_git(tmp_project, "rev-parse", "HEAD"), tmp_project.resolve())


def test_code_commit_from_snapshot(tmp_project, tmp_path, monkeypatch):
    commit = _git(tmp_project, "rev-parse", "HEAD")
    _git(tmp_project, "commit", "--allow-empty", "-m", "HEAD has moved")
    assert commit != _git(tmp_project, "rev-parse", "HEAD")
    monkeypatch.setattr(code_snapshot, "package_dir", lambda: tmp_path / "exported/src/helmraiser")
    monkeypatch.setenv(code_snapshot.SNAPSHOT_ENV, commit)
    monkeypatch.setenv(code_snapshot.SOURCE_REPO_ENV, str(tmp_project))
    assert hosts.code_commit() == (commit, tmp_project.resolve())


def test_code_commit_unresolved(tmp_project, tmp_path, monkeypatch):
    monkeypatch.setattr(code_snapshot, "package_dir", lambda: tmp_path)
    with pytest.raises(RuntimeError, match="cannot find the source repository"):
        hosts.code_commit()
    monkeypatch.setenv(code_snapshot.SOURCE_REPO_ENV, str(tmp_project))
    monkeypatch.setenv(code_snapshot.SNAPSHOT_ENV, "0" * 40)
    with pytest.raises(RuntimeError, match="cannot resolve Helmraiser code commit"):
        hosts.code_commit()
    monkeypatch.setenv(code_snapshot.SNAPSHOT_ENV, "HEAD")
    with pytest.raises(RuntimeError, match="invalid Helmraiser code snapshot commit"):
        hosts.code_commit()


@pytest.fixture
def package_commit(tmp_project):
    (tmp_project / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools"]\nbuild-backend = "setuptools.build_meta"\n'
        '[project]\nname = "sample"\nversion = "1.0"\n'
        '[project.scripts]\nhelmraiser = "sample:main"\n'
    )
    (tmp_project / "sample.py").write_text("def main():\n    return 0\n")
    _git(tmp_project, "add", "pyproject.toml", "sample.py")
    _git(tmp_project, "commit", "-m", "Add minimal console package")
    return _git(tmp_project, "rev-parse", "HEAD")


def test_build_venv_command():
    dest = shlex.quote("/srv/code cache/commit")
    assert hosts.BUILD_VENV.format(dest=dest) == (
        "python3 -m venv '/srv/code cache/commit'/.venv && "
        "'/srv/code cache/commit'/.venv/bin/pip install -q '/srv/code cache/commit'\n"
    )


def test_ensure_code(lab, fake_ssh, package_commit, tmp_project, tmp_path, monkeypatch):
    base = lab.root / "code"
    current = base / package_commit
    current.mkdir(parents=True)
    (current / "partial").touch()
    for index, name in enumerate(("oldest", "old", "recent-1", "recent-2", "recent-3")):
        other = base / name
        other.mkdir()
        marker = other / ".ready"
        marker.touch()
        os.utime(marker, (index, index))
    (base / "missing-marker").mkdir()
    link = base / "link"
    link.symlink_to(tmp_project, target_is_directory=True)

    builds = tmp_path / "builds"
    monkeypatch.setattr(
        hosts,
        "BUILD_VENV",
        "mkdir -p {dest}/.venv/bin\n"
        'printf "#!/bin/sh\\nexit 0\\n" > {dest}/.venv/bin/helmraiser\n'
        "chmod +x {dest}/.venv/bin/helmraiser\n"
        f"echo built >> {shlex.quote(str(builds))}\n",
    )
    entrypoint = hosts.ensure_code(lab, package_commit, tmp_project)
    assert entrypoint == current / ".venv/bin/helmraiser"
    assert entrypoint.is_file() and os.access(entrypoint, os.X_OK)
    assert (current / ".ready").is_file()
    assert not (current / "partial").exists()
    assert (current / "sample.py").read_text() == (tmp_project / "sample.py").read_text()
    assert (
        _git(lab.root, "--git-dir=code.git", "rev-parse", f"refs/helmraiser/code/{package_commit}")
        == package_commit
    )
    assert hosts.ensure_code(lab, package_commit, tmp_project) == entrypoint
    assert builds.read_text().splitlines() == ["built"]
    assert {p.name for p in base.iterdir()} == {
        package_commit,
        "recent-1",
        "recent-2",
        "recent-3",
        "link",
    }
    assert link.is_symlink() and (tmp_project / "sample.py").is_file()
    calls = [json.loads(line) for line in fake_ssh.read_text().splitlines()]
    assert sum(call[-1].startswith("git-receive-pack ") for call in calls) == 1


def test_concurrent_code_syncs(lab, fake_ssh, package_commit, tmp_project, tmp_path, monkeypatch):
    store = lab.root / "code.git"
    _git(tmp_project, "init", "--bare", str(store))
    # Both receivers must see a missing ref. Hold the first in pre-receive
    # (before its ref transaction) until the second has published that ref.
    # The claim uses the shell's exclusive create: uutils mkdir (Ubuntu 26.04)
    # can report success to both of two racing calls.
    hook = store / "hooks/pre-receive"
    hook.write_text("""#!/bin/sh
read -r old new ref || exit 1
echo "$old" >> old-refs
if (set -C; : > first-receiver) 2>/dev/null; then
    timeout 15 sh -c 'until git show-ref --verify --quiet "$1"; do sleep 0.02; done' sh "$ref"
fi
""")
    hook.chmod(0o755)
    builds = tmp_path / "builds"
    lock = shlex.quote(str(lab.root / "code.lock"))
    monkeypatch.setattr(
        hosts,
        "BUILD_VENV",
        f"if flock -n {lock} true; then echo 'build lacks cache lock' >&2; exit 1; fi\n"
        "mkdir -p {dest}/.venv/bin\n"
        "touch {dest}/.venv/bin/helmraiser\n"
        "chmod +x {dest}/.venv/bin/helmraiser\n"
        f"echo built >> {shlex.quote(str(builds))}\n",
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(hosts.ensure_code, lab, package_commit, tmp_project, timeout=30)
            for _ in range(2)
        ]
        paths = [future.result() for future in futures]
    assert (store / "old-refs").read_text().splitlines() == ["0" * len(package_commit)] * 2
    assert paths[0] == paths[1] and paths[0].is_file()
    assert (lab.root / "code" / package_commit / ".ready").is_file()
    assert builds.read_text().splitlines() == ["built"]
    calls = [json.loads(line) for line in fake_ssh.read_text().splitlines()]
    assert sum(call[-1].startswith("git-receive-pack ") for call in calls) == 2


def test_code_sync_rebuilds_if_evicted_before_prune(
    lab, fake_ssh, package_commit, tmp_project, monkeypatch
):
    monkeypatch.setattr(
        hosts,
        "BUILD_VENV",
        "mkdir -p {dest}/.venv/bin\ntouch {dest}/.venv/bin/helmraiser\n"
        "chmod +x {dest}/.venv/bin/helmraiser\n",
    )
    entrypoint = hosts.ensure_code(lab, package_commit, tmp_project)
    base = lab.root / "code"
    ready = base / package_commit / ".ready"
    os.utime(ready, (1, 1))
    for name in ("newer-a", "newer-b", "newer-c"):
        peer = base / name
        peer.mkdir()
        (peer / ".ready").touch()
    _git(tmp_project, "commit", "--allow-empty", "-m", "Another code commit")
    other_commit = _git(tmp_project, "rev-parse", "HEAD")

    run_remote = hosts.run_remote
    evicted = False

    def interleave(host, command, *, timeout):
        nonlocal evicted
        args = shlex.split(command)
        if not evicted and "helmraiser-prune" in args and package_commit in args:
            evicted = True
            assert entrypoint.is_file() and ready.is_file()
            # Run the competing sync after the first caller released its build lock
            # but before it takes its prune lock. The first entry is still oldest.
            assert hosts.ensure_code(lab, other_commit, tmp_project).is_file()
            assert not entrypoint.exists()
        return run_remote(host, command, timeout=timeout)

    monkeypatch.setattr(hosts, "run_remote", interleave)
    assert hosts.ensure_code(lab, package_commit, tmp_project) == entrypoint
    assert evicted and ready.is_file()
    assert entrypoint.is_file() and os.access(entrypoint, os.X_OK)


def test_code_sync_accepts_ref_published_by_racing_sync(
    lab, fake_ssh, package_commit, tmp_project, monkeypatch
):
    run = hosts._run_text
    sleep = hosts.time.sleep
    push_attempts = []
    racer = []

    def lose_race(argv, **kwargs):
        if argv[:2] != ["git", "push"]:
            return run(argv, **kwargs)
        push_attempts.append(argv)
        racer.append(lambda: run(argv, **kwargs))
        return subprocess.CompletedProcess(argv, 1, "", "failed to lock ref")

    def finish_racer(seconds):
        # ``time.sleep`` is global: subprocess polls with it on a busy machine.
        if seconds != hosts.PUSH_RETRY_SECONDS:
            return sleep(seconds)
        while racer:
            assert racer.pop()().returncode == 0

    monkeypatch.setattr(hosts, "_run_text", lose_race)
    monkeypatch.setattr(hosts.time, "sleep", finish_racer)
    monkeypatch.setattr(
        hosts,
        "BUILD_VENV",
        "mkdir -p {dest}/.venv/bin\ntouch {dest}/.venv/bin/helmraiser\n"
        "chmod +x {dest}/.venv/bin/helmraiser\n",
    )
    path = hosts.ensure_code(lab, package_commit, tmp_project)
    assert len(push_attempts) == 1
    assert not racer
    assert path == lab.root / "code" / package_commit / ".venv/bin/helmraiser"
    assert (lab.root / "code" / package_commit / ".ready").is_file()


def test_code_sync_reports_push_failure(lab, fake_ssh, package_commit, tmp_project, monkeypatch):
    run = hosts._run_text
    push_attempts = []

    def fail_push(argv, **kwargs):
        if argv[:2] != ["git", "push"]:
            return run(argv, **kwargs)
        push_attempts.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", f"transport failed {len(push_attempts)}")

    monkeypatch.setattr(hosts, "_run_text", fail_push)
    monkeypatch.setattr(hosts.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(hosts, "BUILD_VENV", "echo 'build should not run' >&2\nexit 1\n")
    with pytest.raises(RuntimeError, match="code sync push failed: transport failed 3"):
        hosts.ensure_code(lab, package_commit, tmp_project)
    assert len(push_attempts) == hosts.PUSH_ATTEMPTS and push_attempts[0] == push_attempts[-1]
    assert not (lab.root / "code" / package_commit).exists()


def test_ensure_code_build_failure(lab, fake_ssh, package_commit, tmp_project, monkeypatch):
    monkeypatch.setattr(hosts, "BUILD_VENV", "echo 'pip failed' >&2\nexit 2\n")
    with pytest.raises(RuntimeError, match="code sync build failed: pip failed"):
        hosts.ensure_code(lab, package_commit, tmp_project)
    assert not (lab.root / "code" / package_commit / ".ready").exists()
    assert not list((lab.root / "code").glob("*.archive.*"))


@pytest.mark.parametrize("commit", ["../code.git", "a" * 64])
def test_ensure_code_rejects_invalid_commit(lab, fake_ssh, tmp_project, commit):
    with pytest.raises(RuntimeError, match="invalid code sync commit"):
        hosts.ensure_code(lab, commit, tmp_project)
    assert not fake_ssh.exists()


@pytest.mark.parametrize("sync_failure", [False, True])
def test_check_host(lab, tmp_project, monkeypatch, sync_failure):
    commit = "a" * 40
    tools = {tool: f"/usr/bin/{tool}" for tool in ("srt", "bwrap", "socat", "rg", "python3")}
    fields = {
        "arch": "aarch64",
        "cores": "8",
        "memory_bytes": str(16 * 1024**3),
        "git": "git version 2.50.0",
        "docker": "28.0.0",
        **tools,
    }
    probe_calls = []

    def probe(host, command, *, timeout):
        assert host == lab
        assert timeout == 42
        assert shlex.split(command)[:2] == ["sh", "-c"]
        probe_calls.append(command)
        stdout = "\n".join(f"{key}={value}" for key, value in fields.items())
        return subprocess.CompletedProcess([], 0, stdout, "")

    entrypoint = lab.root / "code" / commit / ".venv/bin/helmraiser"
    sync_calls = []

    def sync(host, commit, repo):
        sync_calls.append((host, commit, repo))
        if sync_failure:
            raise RuntimeError("code sync build failed: pip failed")
        return entrypoint

    monkeypatch.setattr(hosts, "run_remote", probe)
    monkeypatch.setattr(hosts, "ensure_code", sync)
    report = hosts.check_host(lab, commit=commit, repo=tmp_project, timeout=42)
    assert len(probe_calls) == 1
    assert sync_calls == [(lab, commit, tmp_project)]
    assert report == {
        "name": "lab",
        "reachable": True,
        "arch": "aarch64",
        "cores": 8,
        "memory_bytes": 16 * 1024**3,
        "git": "git version 2.50.0",
        "docker": "28.0.0",
        "tools": tools,
        "code_commit": commit,
        "helmraiser": None if sync_failure else str(entrypoint),
        "ok": not sync_failure,
        "problems": ["code sync build failed: pip failed"] if sync_failure else [],
    }
