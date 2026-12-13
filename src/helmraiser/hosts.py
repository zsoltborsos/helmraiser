"""Remote host registry and SSH access for Helmraiser."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict
from urllib.parse import quote

from helmraiser import code_snapshot


@dataclass(frozen=True)
class Host:
    name: str
    ssh: str
    port: int
    slots: int
    root: Path
    identity: Path | None

    def as_dict(self) -> dict[str, str | int | None]:
        return {
            "name": self.name,
            "ssh": self.ssh,
            "port": self.port,
            "slots": self.slots,
            "root": str(self.root),
            "identity": str(self.identity) if self.identity is not None else None,
        }


def _absolute_path(value: object, field: str, *, expand_user: bool = False) -> Path:
    if isinstance(value, str) and "\0" not in value:
        path = Path(value)
        if expand_user:
            try:
                path = path.expanduser()
            except RuntimeError as exc:
                raise ValueError(f"{field}: {exc}") from exc
        if path.is_absolute():
            return path
    raise ValueError(f"{field} must be an absolute path")


def load_hosts(config: Mapping[str, object]) -> dict[str, Host]:
    registry = config.get("hosts", {})
    if not isinstance(registry, dict):
        raise ValueError("hosts must be an object")

    hosts = {}
    for name, entry in registry.items():
        label = f"host {name!r}"
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
            raise ValueError(f"{label}: invalid name (expected [A-Za-z0-9][A-Za-z0-9._-]*)")
        if not isinstance(entry, dict):
            raise ValueError(f"{label}: hosts entry must be an object")

        ssh = entry.get("ssh")
        if (
            not isinstance(ssh, str)
            or ssh.startswith("-")
            or not re.fullmatch(r"[^@/\s\x00]+@[^@/\s\x00]+", ssh)
        ):
            raise ValueError(f"{label}: ssh must be user@address with no whitespace")
        port = entry.get("port", 22)
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            raise ValueError(f"{label}: port must be an integer in 1–65535")
        slots = entry.get("slots", 1)
        if not isinstance(slots, int) or isinstance(slots, bool) or slots < 1:
            raise ValueError(f"{label}: slots must be a positive integer")

        root = _absolute_path(entry.get("root"), f"{label}: root")
        identity = entry.get("identity")
        key = (
            None
            if identity is None
            else _absolute_path(identity, f"{label}: identity", expand_user=True)
        )
        hosts[name] = Host(name, ssh, port, slots, root, key)
    return hosts


def load_remote_projects(config: Mapping[str, object]) -> dict[str, list[str]]:
    projects = config.get("remote_projects", {})
    if not isinstance(projects, dict):
        raise ValueError("remote_projects must be an object")

    result = {}
    for project, names in projects.items():
        if (
            not isinstance(project, str)
            or not isinstance(names, list)
            or not all(isinstance(name, str) for name in names)
        ):
            raise ValueError(
                f"remote_projects: expected a project path and a list of names at {project!r}"
            )
        result[project] = list(names)
    return result


def hosts_for_project(config: Mapping[str, object], project: Path) -> list[Host]:
    """Look up the hosts opted in for a primary checkout, in opt-in order."""
    hosts = load_hosts(config)
    names = load_remote_projects(config).get(str(project.expanduser().resolve()), [])
    return [hosts[name] for name in names if name in hosts]


def ssh_bin() -> str:
    return os.environ.get("HELMRAISER_SSH", "ssh")


def _ssh_options(host: Host) -> list[str]:
    argv = [ssh_bin(), "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-p", str(host.port)]
    if host.identity is not None:
        argv.extend(["-i", str(host.identity), "-o", "IdentitiesOnly=yes"])
    return argv


def ssh_argv(host: Host, remote_command: str) -> list[str]:
    return [*_ssh_options(host), host.ssh, remote_command]


def git_ssh_command(host: Host) -> str:
    return shlex.join(_ssh_options(host))


def _timeout_text(value: bytes | str | None) -> str:
    return value.decode(errors="replace") if isinstance(value, bytes) else value or ""


def _run_text(
    argv: list[str],
    *,
    timeout: float,
    input: str | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            argv,
            input=input,
            stdin=subprocess.DEVNULL if input is None else None,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
            cwd=cwd,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        partial = _timeout_text(exc.stderr).rstrip()
        stderr = f"{partial}\n" if partial else ""
        return subprocess.CompletedProcess(
            argv, 124, _timeout_text(exc.stdout), f"{stderr}timed out after {timeout:g} seconds"
        )
    except OSError as exc:
        return subprocess.CompletedProcess(argv, 127, "", str(exc))


def run_remote(
    host: Host, remote_command: str, *, input: str | None = None, timeout: float
) -> subprocess.CompletedProcess[str]:
    return _run_text(ssh_argv(host, remote_command), input=input, timeout=timeout)


def _is_commit_id(value: str) -> bool:
    return re.fullmatch(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", value) is not None


def _failure_detail(result: subprocess.CompletedProcess[str]) -> str:
    lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
    return "; ".join(lines[-3:]) or f"exit {result.returncode}"


def code_commit() -> tuple[str, Path]:
    """Find the source repository and commit of the loaded Helmraiser code."""
    snapshot = os.environ.get(code_snapshot.SNAPSHOT_ENV)
    if snapshot is not None and not _is_commit_id(snapshot):
        raise RuntimeError(f"invalid Helmraiser code snapshot commit: {snapshot!r}")
    repo = code_snapshot.source_repo() if snapshot is not None else code_snapshot.source_repo({})
    if repo is None:
        raise RuntimeError("cannot find the source repository of the loaded Helmraiser code")
    try:
        repo = repo.resolve()
    except OSError as exc:
        raise RuntimeError(f"cannot resolve Helmraiser source repository {repo}: {exc}") from exc

    revision = snapshot.lower() if snapshot is not None else "HEAD"
    result = _run_text(
        ["git", "rev-parse", "--verify", f"{revision}^{{commit}}"], cwd=repo, timeout=10
    )
    if result.returncode:
        raise RuntimeError(
            f"cannot resolve Helmraiser code commit {revision} in {repo}: "
            f"{_failure_detail(result)}"
        )
    commit = result.stdout.strip()
    if not _is_commit_id(commit) or (snapshot is not None and commit != revision):
        raise RuntimeError(f"invalid Helmraiser code commit {revision} in {repo}")
    return commit, repo


_CODE_LOCK = """\
import fcntl
import os
import sys
from pathlib import Path

root = Path(sys.argv[1])
root.mkdir(parents=True, exist_ok=True)
# Keep the same inode across calls and across SSH clients. The descriptor follows
# the command through exec so the lock lasts until the remote work actually exits.
with (root / 'code.lock').open('a') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    os.set_inheritable(lock.fileno(), True)
    os.execvp(sys.argv[2], sys.argv[2:])
"""
_INIT_STORE = """\
set -e
store=$1
expected=$2
if [ -f "$store/HEAD" ]; then
    actual=$(git --git-dir "$store" rev-parse --show-object-format)
    if [ "$actual" != "$expected" ]; then
        printf '%s uses %s; expected %s\\n' "$store" "$actual" "$expected" >&2
        exit 1
    fi
fi
git init --bare -q --object-format="$expected" "$store"
"""
_BUILD_ARCHIVE = """\
set -e
store=$1
dest=$2
commit=$3
entrypoint="$dest/.venv/bin/helmraiser"
if [ -f "$dest/.ready" ] && [ -f "$entrypoint" ] && [ -x "$entrypoint" ]; then
    exit 0
fi
rm -rf -- "$dest"
mkdir -p -- "$dest"
# Check the archive producer as well as tar in a shell without pipefail.
status=$(mktemp "$dest.archive.XXXXXX")
trap 'rm -f -- "$status"' EXIT
(git --git-dir "$store" archive "$commit" && printf ok > "$status") | tar -x -C "$dest"
if [ ! -s "$status" ]; then
    echo 'git archive failed' >&2
    exit 1
fi
"""
BUILD_VENV = """\
python3 -m venv "$dest/.venv"
"$dest/.venv/bin/pip" install -q "$dest"
"""
_BUILD_READY = """\
if [ ! -f "$entrypoint" ] || [ ! -x "$entrypoint" ]; then
    echo "missing executable $entrypoint" >&2
    exit 1
fi
touch "$dest/.ready"
"""
_PRUNE_CODE = """\
import shutil
import sys
from pathlib import Path


def by_ready(path):
    try:
        mtime = (path / '.ready').lstat().st_mtime_ns
    except FileNotFoundError:
        mtime = float('-inf')
    return mtime, path.name


base, current = sys.argv[1:]
others = [p for p in Path(base).iterdir()
          if p.name != current and not p.is_symlink() and p.is_dir()]
for old in sorted(others, key=by_ready, reverse=True)[3:]:
    shutil.rmtree(old)
"""
_UPDATE_CACHE = """\
build=$1
prune=$2
store=$3
base=$4
commit=$5
# Run the build in its own shell so its set -e and early cache-hit exit stay local.
sh -c "$build" helmraiser-build "$store" "$base/$commit" "$commit" || exit 10
python3 -c "$prune" "$base" "$commit" || exit 11
"""


def _locked_code_command(
    host: Host, argv: list[str], *, timeout: float
) -> subprocess.CompletedProcess[str]:
    command = shlex.join(["python3", "-c", _CODE_LOCK, str(host.root), *argv])
    return run_remote(host, command, timeout=timeout)


def _require_success(step: str, result: subprocess.CompletedProcess[str]) -> None:
    if result.returncode:
        raise RuntimeError(f"code sync {step} failed: {_failure_detail(result)}")


def ensure_code(host: Host, commit: str, repo: Path, *, timeout: float = 900) -> Path:
    """Sync a Helmraiser commit and return its executable path on the remote host."""
    if not _is_commit_id(commit):
        raise RuntimeError(f"invalid code sync commit: {commit!r}")
    commit = commit.lower()
    store = host.root / "code.git"
    base = host.root / "code"
    dest = base / commit

    source_format = _run_text(
        ["git", "rev-parse", "--show-object-format"], cwd=repo, timeout=timeout
    )
    _require_success("source object format", source_format)
    object_format = source_format.stdout.strip()
    if object_format not in ("sha1", "sha256"):
        raise RuntimeError(f"unsupported source Git object format: {object_format!r}")

    init = ["sh", "-c", _INIT_STORE, "helmraiser-init", str(store), object_format]
    _require_success("init", _locked_code_command(host, init, timeout=timeout))

    user, address = host.ssh.split("@", 1)
    if ":" in address and not address.startswith("["):
        address = f"[{address}]"
    url = (
        f"ssh://{quote(user, safe='')}@{quote(address, safe='[]:')}:{host.port}{quote(str(store))}"
    )
    ref = f"refs/helmraiser/code/{commit}"
    push = _run_text(
        ["git", "push", "--quiet", "--no-verify", url, f"{commit}:{ref}"],
        cwd=repo,
        env={**os.environ, "GIT_SSH_COMMAND": git_ssh_command(host)},
        timeout=timeout,
    )
    if push.returncode:
        # Another receiver may have created the ref after Git advertised it as absent.
        lookup = shlex.join(["git", "--git-dir", str(store), "show-ref", "--verify", "--hash", ref])
        published = run_remote(host, lookup, timeout=timeout)
        if published.returncode or published.stdout.strip() != commit:
            _require_success("push", push)

    update = [
        "sh",
        "-c",
        _UPDATE_CACHE,
        "helmraiser-cache",
        _BUILD_ARCHIVE + BUILD_VENV + _BUILD_READY,
        _PRUNE_CODE,
        str(store),
        str(base),
        commit,
    ]
    result = _locked_code_command(host, update, timeout=timeout)
    step = {10: "build", 11: "prune"}.get(result.returncode, "build/prune")
    _require_success(step, result)
    return dest / ".venv/bin/helmraiser"


_TOOLS = ("srt", "bwrap", "socat", "rg", "python3")
_PROBE = """\
report() {
    key=$1
    shift
    if value=$("$@" 2>/dev/null) && [ -n "$value" ]; then
        printf '%s=%s\\n' "$key" "$value"
    fi
}
report arch uname -m
report cores nproc
report memory_bytes awk '/^MemTotal:/ {printf "%.0f\\n", $2 * 1024; exit}' /proc/meminfo
report git git --version
report docker docker version --format '{{.Server.Version}}'
for tool do
    report "$tool" command -v "$tool"
done
"""


class HostCheck(TypedDict):
    name: str
    reachable: bool
    arch: str | None
    cores: int | None
    memory_bytes: int | None
    git: str | None
    docker: str | None
    tools: dict[str, str | None]
    code_commit: str
    helmraiser: str | None
    ok: bool
    problems: list[str]


def _int_or_none(value: str) -> int | None:
    try:
        return int(value)
    except ValueError:
        return None


def check_host(host: Host, *, commit: str, repo: Path, timeout: float = 60) -> HostCheck:
    """Probe host readiness and try syncing the requested Helmraiser code."""
    report: HostCheck = {
        "name": host.name,
        "reachable": False,
        "arch": None,
        "cores": None,
        "memory_bytes": None,
        "git": None,
        "docker": None,
        "tools": dict.fromkeys(_TOOLS),
        "code_commit": commit,
        "helmraiser": None,
        "ok": False,
        "problems": [],
    }
    probe = shlex.join(["sh", "-c", _PROBE, "helmraiser-probe", *_TOOLS])
    result = run_remote(host, probe, timeout=timeout)
    problems = report["problems"]
    if result.returncode:
        problems.append(f"SSH probe failed: {_failure_detail(result)}")
        return report

    fields = {}
    for line in result.stdout.splitlines():
        name, sep, value = line.partition("=")
        if sep and value:
            fields[name] = value
    report["reachable"] = True
    report["arch"] = fields.get("arch")
    report["cores"] = _int_or_none(fields.get("cores", ""))
    report["memory_bytes"] = _int_or_none(fields.get("memory_bytes", ""))
    report["git"] = fields.get("git")
    report["docker"] = fields.get("docker")
    if report["docker"] is None:
        problems.append("Docker server version unavailable")
    for tool in _TOOLS:
        report["tools"][tool] = fields.get(tool)
        if report["tools"][tool] is None:
            problems.append(f"missing tool: {tool}")
    try:
        report["helmraiser"] = str(ensure_code(host, commit, repo))
    except RuntimeError as exc:
        problems.append(str(exc))
    report["ok"] = not problems
    return report
