"""Remote host registry and SSH access for Helmraiser."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict
from urllib.parse import quote

from helmraiser import code_snapshot

STAGES = ("verify", "evidence")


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


def load_remote_projects(config: Mapping[str, object]) -> dict[str, dict[str, list[str]]]:
    projects = config.get("remote_projects", {})
    if not isinstance(projects, dict):
        raise ValueError("remote_projects must be an object")

    result = {}
    for project, entry in projects.items():
        label = f"remote_projects: {project!r}"
        if not isinstance(project, str) or not isinstance(entry, (list, dict)):
            raise ValueError(f"{label}: expected a project path and a list or stage object")
        if isinstance(entry, dict) and any(stage not in STAGES for stage in entry):
            raise ValueError(f"{label}: expected only verify and evidence stage keys")
        by_stage = {}
        for stage in STAGES:
            names = entry.get(stage, []) if isinstance(entry, dict) else entry
            if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
                raise ValueError(f"{label}: {stage} must have a list of host names")
            by_stage[stage] = list(names)
        result[project] = by_stage
    return result


def hosts_for_project(config: Mapping[str, object], project: Path, stage: str) -> list[Host]:
    """Look up a primary checkout's hosts for a stage, in opt-in order."""
    hosts = load_hosts(config)
    by_stage = load_remote_projects(config).get(str(project.expanduser().resolve()))
    if by_stage is None:
        return []
    return [hosts[name] for name in by_stage[stage] if name in hosts]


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


def ssh_url(host: Host, path: Path) -> str:
    user, address = host.ssh.split("@", 1)
    if ":" in address and not address.startswith("["):
        address = f"[{address}]"
    return (
        f"ssh://{quote(user, safe='')}@{quote(address, safe='[]:')}:{host.port}{quote(str(path))}"
    )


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
    return re.fullmatch(r"[0-9a-fA-F]{40}", value) is not None


def _failure_detail(result: subprocess.CompletedProcess[str]) -> str:
    lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
    return "; ".join(lines[-3:]) or f"exit {result.returncode}"


def code_commit() -> tuple[str, Path]:
    """Find the source repository and commit of the loaded Helmraiser code."""
    snapshot = os.environ.get(code_snapshot.SNAPSHOT_ENV)
    if snapshot and not _is_commit_id(snapshot):
        raise RuntimeError(f"invalid Helmraiser code snapshot commit: {snapshot!r}")
    repo = code_snapshot.source_repo() if snapshot else code_snapshot.source_repo({})
    if repo is None:
        raise RuntimeError("cannot find the source repository of the loaded Helmraiser code")

    revision = snapshot.lower() if snapshot else "HEAD"
    result = _run_text(
        ["git", "rev-parse", "--verify", f"{revision}^{{commit}}"], cwd=repo, timeout=10
    )
    if result.returncode:
        raise RuntimeError(
            f"cannot resolve Helmraiser code commit {revision} in {repo}: "
            f"{_failure_detail(result)}"
        )
    commit = result.stdout.strip()
    if not _is_commit_id(commit):
        raise RuntimeError(f"invalid Helmraiser code commit {revision} in {repo}")
    return commit, repo


_INIT_STORE = 'if [ ! -e "$1" ]; then git init --bare -q "$1"; fi'
_CODE_READY = """\
code_ready() {
    [ -f "$1/.ready" ] && [ -f "$1/.venv/bin/helmraiser" ] && [ -x "$1/.venv/bin/helmraiser" ]
}
"""
_BUILD_ARCHIVE = """\
set -e
store=$1
dest=$2
commit=$3
entrypoint="$dest/.venv/bin/helmraiser"
if code_ready "$dest"; then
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
BUILD_VENV = "python3 -m venv {dest}/.venv && {dest}/.venv/bin/pip install -q {dest}\n"
_BUILD_READY = """\
if [ ! -f "$entrypoint" ] || [ ! -x "$entrypoint" ]; then
    echo "missing executable $entrypoint" >&2
    exit 1
fi
touch "$dest/.ready"
"""
KEEP_CODE = 3
_CACHE_EVICTED = 75
_PRUNE_CODE = """\
set -e
cd "$1"
if ! code_ready "./$2"; then
    printf 'code cache entry %s is no longer ready\\n' "$2" >&2
    exit "$4"
fi
keep=$3
set -- "./$2"

prunable() {
    [ -d "$1" ] && [ ! -L "$1" ] || return 1
    candidate=$1
    shift
    for kept do
        [ "$candidate" != "$kept" ] || return 1
    done
}

# Select the newest remaining peer each time. A missing .ready sorts last.
# Shell globs preserve paths as individual arguments, including whitespace.
while [ "$keep" -gt 0 ]; do
    newest=
    for dir in ./* ./.[!.]* ./..?*; do
        prunable "$dir" "$@" || continue
        if [ -z "$newest" ] || [ "$dir/.ready" -nt "$newest/.ready" ]; then
            newest=$dir
        fi
    done
    [ -n "$newest" ] || break
    set -- "$@" "$newest"
    keep=$((keep - 1))
done
for dir in ./* ./.[!.]* ./..?*; do
    prunable "$dir" "$@" || continue
    rm -rf -- "$dir"
done
"""


PUSH_ATTEMPTS = 3
PUSH_RETRY_SECONDS = 1.0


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

    locked = ["flock", str(host.root / "code.lock"), "sh", "-c"]
    mkdir = shlex.join(["mkdir", "-p", "--", str(host.root)])
    init = shlex.join([*locked, _INIT_STORE, "helmraiser-init", str(store)])
    _require_success("init", run_remote(host, f"{mkdir} && {init}", timeout=timeout))

    ref = f"refs/helmraiser/code/{commit}"
    lookup = shlex.join(["git", "--git-dir", str(store), "rev-parse", "--verify", "--quiet", ref])

    def published() -> bool:
        result = run_remote(host, lookup, timeout=timeout)
        return result.returncode == 0 and result.stdout.strip() == commit

    argv = ["git", "push", "--quiet", "--no-verify", ssh_url(host, store), f"{commit}:{ref}"]
    env = {**os.environ, "GIT_SSH_COMMAND": git_ssh_command(host)}
    # A concurrent sync of the same commit can reject this push while its own
    # receiver still holds the ref; the ref then appears moments later.
    for attempt in range(PUSH_ATTEMPTS):
        if attempt:
            time.sleep(PUSH_RETRY_SECONDS)
        if published():
            break
        push = _run_text(argv, cwd=repo, env=env, timeout=timeout)
        if push.returncode == 0:
            break
    else:
        _require_success("push", push)

    script = (
        _CODE_READY + _BUILD_ARCHIVE + BUILD_VENV.format(dest=shlex.quote(str(dest))) + _BUILD_READY
    )
    build = shlex.join([*locked, script, "helmraiser-build", str(store), str(dest), commit])
    prune = shlex.join(
        [
            *locked,
            _CODE_READY + _PRUNE_CODE,
            "helmraiser-prune",
            str(base),
            commit,
            str(KEEP_CODE),
            str(_CACHE_EVICTED),
        ]
    )
    # The locks are separate: another prune can evict a ready entry after a
    # cache hit. Rebuild once; repeated eviction is a prune failure, not success.
    for _ in range(2):
        _require_success("build", run_remote(host, build, timeout=timeout))
        result = run_remote(host, prune, timeout=timeout)
        if result.returncode != _CACHE_EVICTED:
            break
    _require_success("prune", result)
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
