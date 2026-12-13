"""Remote host registry, transport, and readiness tests."""

import fcntl
import json
import os
import shlex
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from pathlib import Path
from threading import Event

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
    assert [host.name for host in hosts.hosts_for_project(config, alias)] == ["second", "first"]
    assert hosts.hosts_for_project(config, tmp_path) == []
    copy = hosts.load_remote_projects(config)
    copy[str(project.resolve())].clear()
    assert config["remote_projects"][str(project.resolve())] == ["second", "stale", "first"]


@pytest.mark.parametrize("projects", [[], {1: []}, {"/project": "lab"}, {"/project": [False]}])
def test_invalid_remote_projects(projects):
    with pytest.raises(ValueError, match="remote_projects"):
        hosts.load_remote_projects({"remote_projects": projects})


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


def test_code_commit_from_checkout(tmp_project, tmp_path, monkeypatch):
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
    assert hosts.BUILD_VENV.splitlines() == [
        'python3 -m venv "$dest/.venv"',
        '"$dest/.venv/bin/pip" install -q "$dest"',
    ]


def test_ensure_code(lab, fake_ssh, package_commit, tmp_project, tmp_path, monkeypatch):
    base = lab.root / "code"
    current = base / package_commit
    current.mkdir(parents=True)
    (current / "partial").touch()
    (current / ".ready").touch()  # A marker without its executable must not be reused.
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
        'mkdir -p "$dest/.venv/bin"\n'
        'printf "#!/bin/sh\\nexit 0\\n" > "$entrypoint"\n'
        'chmod +x "$entrypoint"\n'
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
    assert sum(call[-1].startswith("git-receive-pack ") for call in calls) == 2


def test_overlapping_first_pushes(lab, fake_ssh, package_commit, tmp_project, monkeypatch):
    store = lab.root / "code.git"
    _git(tmp_project, "init", "--bare", str(store))
    # Both receivers must see a missing ref. Hold the first in pre-receive
    # (before its ref transaction) until the second has published that ref.
    hook = store / "hooks/pre-receive"
    hook.write_text("""#!/bin/sh
read -r old new ref || exit 1
echo "$old" >> old-refs
if mkdir first-receiver 2>/dev/null; then
    timeout 15 sh -c 'until git show-ref --verify --quiet "$1"; do sleep 0.02; done' sh "$ref"
fi
""")
    hook.chmod(0o755)
    monkeypatch.setattr(
        hosts,
        "BUILD_VENV",
        'mkdir -p "$dest/.venv/bin"\ntouch "$entrypoint"\nchmod +x "$entrypoint"\n',
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(hosts.ensure_code, lab, package_commit, tmp_project) for _ in range(2)]
        paths = [call.result() for call in calls]
    assert (store / "old-refs").read_text().splitlines() == ["0" * len(package_commit)] * 2
    assert paths[0] == paths[1] and paths[0].is_file()
    ref = f"refs/helmraiser/code/{package_commit}"
    assert _git(store, "show-ref", "--hash", "--verify", ref) == package_commit


@pytest.mark.parametrize("existing_ref", [False, True])
def test_rejected_push_needs_matching_ref(lab, fake_ssh, package_commit, tmp_project, existing_ref):
    store = lab.root / "code.git"
    _git(tmp_project, "init", "--bare", str(store))
    if existing_ref:
        # The ref exists, but it points to a different commit.
        _git(tmp_project, "push", str(store), f"HEAD^:refs/helmraiser/code/{package_commit}")
    hook = store / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(RuntimeError, match="code sync push failed: .*pre-receive hook declined"):
        hosts.ensure_code(lab, package_commit, tmp_project)
    assert not (lab.root / "code" / package_commit).exists()


@pytest.mark.parametrize("same_commit", [True, False])
def test_concurrent_code_syncs(
    lab, fake_ssh, package_commit, tmp_project, tmp_path, monkeypatch, same_commit
):
    other = package_commit
    if not same_commit:
        _git(tmp_project, "commit", "--allow-empty", "-m", "Another code commit")
        other = _git(tmp_project, "rev-parse", "HEAD")
    paused, resume, builds = (tmp_path / name for name in ("paused", "resume", "builds"))
    monkeypatch.setattr(
        hosts,
        "BUILD_VENV",
        f'if [ "$commit" = {package_commit} ]; then\n'
        f"    touch {shlex.quote(str(paused))}\n"
        f"    while [ ! -f {shlex.quote(str(resume))} ]; do sleep 0.01; done\n"
        "fi\n"
        'mkdir -p "$dest/.venv/bin"\n'
        'touch "$entrypoint"\n'
        'chmod +x "$entrypoint"\n'
        f'echo "$commit" >> {shlex.quote(str(builds))}\n',
    )
    # Pruning runs after the build shell exits. Probe the lock from the prune
    # process too, then run the real pruning code.
    check_prune_lock = """\
import fcntl
import sys
from pathlib import Path

with (Path(sys.argv[1]).parent / 'code.lock').open('a') as contender:
    try:
        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        pass
    else:
        raise RuntimeError('pruning without the code cache lock')
"""
    monkeypatch.setattr(hosts, "_PRUNE_CODE", check_prune_lock + hosts._PRUNE_CODE)
    second_started = Event()

    def sync_second():
        second_started.set()
        return hosts.ensure_code(lab, other, tmp_project, timeout=20)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(hosts.ensure_code, lab, package_commit, tmp_project, timeout=20)
        try:
            deadline = time.monotonic() + 10
            while not paused.exists() and not first.done() and time.monotonic() < deadline:
                time.sleep(0.01)
            if first.done():
                first.result()
            assert paused.is_file(), "first caller never reached its cold build"
            # Observe the remote shell's lock from a separate descriptor while its build
            # is paused, rather than guessing whether another process had time to race.
            with (lab.root / "code.lock").open("a") as contender:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            second = pool.submit(sync_second)
            assert second_started.wait(10)
        finally:
            resume.touch()
        for future, commit in ((first, package_commit), (second, other)):
            entrypoint = future.result()
            dest = lab.root / "code" / commit
            assert entrypoint == dest / ".venv/bin/helmraiser"
            assert entrypoint.is_file() and (dest / ".ready").is_file()
    assert builds.read_text().splitlines() == (
        [package_commit] if same_commit else [package_commit, other]
    )


@pytest.mark.parametrize(
    ("source_format", "existing_format"),
    [("sha256", None), ("sha1", None), ("sha256", "sha1"), ("sha1", "sha256")],
)
def test_code_sync_store_format(
    lab, fake_ssh, tmp_path, monkeypatch, source_format, existing_format
):
    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init", f"--object-format={source_format}")
    (repo / "sample.py").write_text("# Committed source\n")
    _git(repo, "add", "sample.py")
    _git(
        repo, "-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-m", "Source"
    )
    commit = _git(repo, "rev-parse", "HEAD")
    # The remote Git default differs from the source repository's actual format.
    monkeypatch.setenv("GIT_DEFAULT_HASH", "sha1" if source_format == "sha256" else "sha256")
    monkeypatch.setattr(
        hosts,
        "BUILD_VENV",
        'mkdir -p "$dest/.venv/bin"\ntouch "$entrypoint"\nchmod +x "$entrypoint"\n',
    )
    store = lab.root / "code.git"
    if existing_format:
        _git(tmp_path, "init", "--bare", f"--object-format={existing_format}", str(store))
        with pytest.raises(
            RuntimeError,
            match=rf"code sync init failed: .* uses {existing_format}; expected {source_format}",
        ):
            hosts.ensure_code(lab, commit, repo)
        assert _git(store, "rev-parse", "--show-object-format") == existing_format
        assert not any("git-receive-pack " in line for line in fake_ssh.read_text().splitlines())
    else:
        entrypoint = hosts.ensure_code(lab, commit, repo)
        assert entrypoint.is_file()
        assert _git(store, "rev-parse", "--show-object-format") == source_format
        assert _git(store, "rev-parse", f"refs/helmraiser/code/{commit}") == commit


def test_ensure_code_build_failure(lab, fake_ssh, package_commit, tmp_project, monkeypatch):
    monkeypatch.setattr(hosts, "BUILD_VENV", "echo 'pip failed' >&2\nexit 2\n")
    with pytest.raises(RuntimeError, match="code sync build failed: pip failed"):
        hosts.ensure_code(lab, package_commit, tmp_project)
    assert not (lab.root / "code" / package_commit / ".ready").exists()
    assert not list((lab.root / "code").glob("*.archive.*"))


def test_ensure_code_rejects_invalid_commit(lab, fake_ssh, tmp_project):
    with pytest.raises(RuntimeError, match="invalid code sync commit"):
        hosts.ensure_code(lab, "../code.git", tmp_project)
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
