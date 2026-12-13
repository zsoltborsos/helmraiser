"""Remote host registry and SSH access for Helmraiser."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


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
            or not re.fullmatch(r"[^@\s\x00]+@[^@\s\x00]+", ssh)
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
