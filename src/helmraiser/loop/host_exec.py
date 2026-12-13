"""Host-side protocol for one governed run's verify or evidence batch."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable, Generator, Iterator, Set
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from threading import current_thread, main_thread
from types import FrameType
from typing import Any, BinaryIO, Literal, Self
from uuid import UUID

from helmraiser.isolation.environment import command_environment
from helmraiser.isolation.process import (
    COMMAND_SETTINGS_FILENAME,
    SETUP_SETTINGS_FILENAME,
    ProcessIsolation,
)
from helmraiser.isolation.setup import prepare_setup
from helmraiser.ledger.rundir import RunDir
from helmraiser.loop.evidence import run_evidence
from helmraiser.loop.excerpt import FailureReport
from helmraiser.loop.services import (
    RunningService,
    ServiceError,
    remove_containers,
    run_containers,
    stop_services,
)
from helmraiser.loop.shell import Wrap, run_shell, tail_lines
from helmraiser.loop.verify import run_verify
from helmraiser.task.model import EvidenceStep, VerifyStep
from helmraiser.task.project import (
    ENV_NAME,
    SERVICE_NAME,
    ServiceSpec,
    SetupConfig,
    _services,
    setup_write_paths,
)

PROTOCOL = 1
FETCH_MAX_BYTES = 200_000_000
_SERVICES_USED = "services-used"

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SHA = re.compile(r"[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?")
_HOST_ENV = {
    "HELMRAISER_RUN_ID",
    "HELMRAISER_WORKTREE",
    "HELMRAISER_EVIDENCE_DIR",
    "HELMRAISER_BASE_SHA",
}
_REQUEST_FIELDS = {
    "protocol",
    "run_id",
    "project",
    "head",
    "base",
    "kind",
    "log_prefix",
    "steps",
    "env",
    "setup",
    "services",
    "allowed_domains",
    "deny_read",
    "tail_lines",
    "excerpt_lines",
    "excerpt_chars",
}


class _ProtocolMismatch(ValueError):
    pass


@dataclass(frozen=True)
class _Setup:
    command: str
    key: str
    config: SetupConfig


@dataclass(frozen=True)
class _BatchRequest:
    run_id: str
    project: str
    head: str
    base: str
    kind: Literal["verify", "evidence"]
    log_prefix: str
    verify_steps: tuple[VerifyStep, ...]
    evidence_steps: tuple[EvidenceStep, ...]
    env: dict[str, str]
    setup: _Setup | None
    services: tuple[ServiceSpec, ...]
    allowed_domains: tuple[str, ...]
    deny_read: tuple[str, ...]
    tail_lines: int
    excerpt_lines: int
    excerpt_chars: int


def _object(value: object, field: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"{field} must be an object with string keys")
    return value


def _fields(
    value: dict[str, Any], field: str, required: Set[str], optional: Set[str] = frozenset()
) -> None:
    missing = required - value.keys()
    unknown = value.keys() - required - optional
    if missing:
        raise ValueError(f"{field} missing: {', '.join(sorted(missing))}")
    if unknown:
        raise ValueError(f"{field} has unknown fields: {', '.join(sorted(unknown))}")


def _text(value: object, field: str, *, nonempty: bool = False) -> str:
    if not isinstance(value, str) or "\0" in value or re.search(r"[\ud800-\udfff]", value):
        raise ValueError(f"{field} must be a string without NULs or invalid Unicode")
    if nonempty and not value.strip():
        raise ValueError(f"{field} must not be empty")
    return value


def _array(value: object, field: str) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be an array")
    return value


def _strings(value: object, field: str, *, nonempty: bool = False) -> tuple[str, ...]:
    return tuple(_text(item, field, nonempty=nonempty) for item in _array(value, field))


def _integer(value: object, field: str, minimum: int | None = None) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{field} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{field} must be >= {minimum}")
    return value


def _safe_name(value: object, field: str) -> str:
    name = _text(value, field)
    if not _NAME.fullmatch(name):
        raise ValueError(f"invalid {field}")
    return name


def _project_name(value: object) -> str:
    return _safe_name(value, "project")


def _run_id(value: object) -> str:
    try:
        return str(UUID(_text(value, "run_id")))
    except ValueError:
        raise ValueError("run_id must be a UUID") from None


def _root_path(root: Path) -> Path:
    if not root.is_absolute():
        raise ValueError("root must be absolute")
    return root.resolve()


def _sha(value: object, field: str) -> str:
    sha = _text(value, field)
    if not _SHA.fullmatch(sha):
        raise ValueError(f"{field} must be a full hexadecimal commit SHA")
    return sha.lower()


def _env(value: object, field: str, *, reserved: bool = True) -> dict[str, str]:
    result = {}
    for name, item in _object(value, field).items():
        if not ENV_NAME.fullmatch(name):
            raise ValueError(f"{field}: invalid environment variable name {name!r}")
        if reserved and name in _HOST_ENV:
            raise ValueError(f"{field}: {name} is reserved")
        result[name] = _text(item, f"{field}.{name}")
    return result


def _parse_step(value: object, kind: Literal["verify", "evidence"]) -> VerifyStep | EvidenceStep:
    step = _object(value, "step")
    required = {"name", "run", "timeout"}
    if kind == "evidence":
        required |= {"artifacts", "criteria"}
    _fields(step, "step", required, {"sandbox", "red_on_base", "red_output"})
    if step.get("sandbox") is not None:
        raise ValueError("step.sandbox must be null (remote steps cannot run on the host)")
    name = _text(step["name"], "step.name", nonempty=True)
    run = _text(step["run"], "step.run", nonempty=True)
    timeout = _integer(step["timeout"], "step.timeout", 1)
    red_on_base = step.get("red_on_base", False)
    if not isinstance(red_on_base, bool):
        raise ValueError("step.red_on_base must be a boolean")
    red_output = step.get("red_output")
    if red_output is not None:
        red_output = _text(red_output, "step.red_output")
    if kind == "verify":
        return VerifyStep(name, run, timeout, red_on_base=red_on_base, red_output=red_output)
    artifacts = _strings(step["artifacts"], "step.artifacts", nonempty=True)
    for pattern in map(Path, artifacts):
        if not pattern.parts or pattern.is_absolute() or ".." in pattern.parts:
            raise ValueError(
                "step.artifacts must be relative globs with a path component and no '..'"
            )
    criteria = _text(step["criteria"], "step.criteria")
    return EvidenceStep(
        name, run, artifacts, criteria, timeout, red_on_base=red_on_base, red_output=red_output
    )


def _parse_setup(value: object) -> _Setup | None:
    if value is None:
        return None
    setup = _object(value, "setup")
    _fields(setup, "setup", {"command", "key", "allowed_domains", "write", "sandbox"})
    sandbox = setup["sandbox"]
    if sandbox is not None and sandbox != "host":
        raise ValueError('setup.sandbox must be null or "host"')
    return _Setup(
        _text(setup["command"], "setup.command", nonempty=True),
        _text(setup["key"], "setup.key", nonempty=True),
        SetupConfig(
            write=_strings(setup["write"], "setup.write", nonempty=True),
            allowed_domains=_strings(
                setup["allowed_domains"], "setup.allowed_domains", nonempty=True
            ),
            sandbox=sandbox,
        ),
    )


def _parse_services(value: object) -> tuple[ServiceSpec, ...]:
    services = []
    for raw in _array(value, "services"):
        service = _object(raw, "service").copy()
        if not SERVICE_NAME.fullmatch(_text(service.get("name"), "service.name")):
            raise ValueError("invalid service.name")
        if _text(service.get("image"), "service.image").strip().startswith("-"):
            raise ValueError("service.image must not start with '-'")
        _env(service.get("env", {}), "service.env", reserved=False)
        for name, template in _env(service.get("provides", {}), "service.provides").items():
            if re.search(r"[{}]", re.sub(r"\{\{|\}\}|\{host\}|\{port\}", "", template)):
                raise ValueError(f"service.provides.{name} must use only {{host}} or {{port}}")
        _strings(service.get("command", []), "service.command")
        if "ready" in service:
            if not _strings(service["ready"], "service.ready"):
                del service["ready"]  # dataclass JSON uses [] for the omitted readiness argv
        services.append(service)
    return _services(services, Path("request"))


def _parse_request(value: object) -> _BatchRequest:
    raw = _object(value, "request")
    protocol = _integer(raw.get("protocol"), "protocol")
    if protocol != PROTOCOL:
        raise _ProtocolMismatch(f"protocol: host speaks {PROTOCOL}, request {protocol}")
    _fields(raw, "request", _REQUEST_FIELDS)
    kind = raw["kind"]
    if kind not in ("verify", "evidence"):
        raise ValueError('kind must be "verify" or "evidence"')
    steps = [_parse_step(step, kind) for step in _array(raw["steps"], "steps")]
    return _BatchRequest(
        run_id=_run_id(raw["run_id"]),
        project=_project_name(raw["project"]),
        head=_sha(raw["head"], "head"),
        base=_sha(raw["base"], "base"),
        kind=kind,
        log_prefix=_safe_name(raw["log_prefix"], "log_prefix"),
        verify_steps=tuple(step for step in steps if isinstance(step, VerifyStep)),
        evidence_steps=tuple(step for step in steps if isinstance(step, EvidenceStep)),
        env=_env(raw["env"], "env"),
        setup=_parse_setup(raw["setup"]),
        services=_parse_services(raw["services"]),
        allowed_domains=_strings(raw["allowed_domains"], "allowed_domains", nonempty=True),
        deny_read=_strings(raw["deny_read"], "deny_read", nonempty=True),
        tail_lines=_integer(raw["tail_lines"], "tail_lines", 0),
        excerpt_lines=_integer(raw["excerpt_lines"], "excerpt_lines", 0),
        excerpt_chars=_integer(raw["excerpt_chars"], "excerpt_chars", 0),
    )


class _BatchError(Exception):
    def __init__(self, code: int, error: str, **fields: Any):
        super().__init__(error)
        self.code = code
        self.fields = {"error": error, **fields}


class _Disconnected(BaseException):
    """Unwind a running command through its process-group cleanup."""


def run_batch(request: dict, root: Path, emit: Callable[[dict], None]) -> int:
    """Run one validated batch; step failures are results, not protocol errors."""
    try:
        spec = _parse_request(request)
        root = _root_path(root)
    except _ProtocolMismatch as exc:
        error, code = str(exc), 2
    except ValueError as exc:
        error, code = f"bad_request: {exc}", 2
    except (OSError, RuntimeError) as exc:
        error, code = f"host_error: {exc}", 1
    else:
        return _execute_batch(spec, root, emit)
    try:
        emit({"event": "result", "ok": False, "error": error})
    except BrokenPipeError:
        return 130
    return code


def _execute_batch(spec: _BatchRequest, root: Path, emit: Callable[[dict], None]) -> int:
    disconnected = False
    executing = False

    def disconnect(_signum: int, _frame: FrameType | None) -> None:
        nonlocal disconnected
        if not disconnected:
            disconnected = True
            if executing:
                raise _Disconnected

    # Only the CLI's main thread manages the process-wide signal handler.
    previous = signal.getsignal(signal.SIGTERM) if current_thread() is main_thread() else None
    try:
        if previous is not None:
            signal.signal(signal.SIGTERM, disconnect)
        try:
            try:
                executing = True
                if disconnected:
                    raise _Disconnected
                result = {"ok": True, **_run_phases(spec, root, emit)}
                code = 0
            except _BatchError as exc:
                result = {"ok": False, **exc.fields}
                code = exc.code
            except BrokenPipeError:
                raise
            except (
                OSError,
                ValueError,
                RuntimeError,
                OverflowError,
                subprocess.SubprocessError,
            ) as exc:
                result = {"ok": False, "error": f"host_error: {exc}"}
                code = 1
            finally:
                executing = False
                _stop_batch_services(spec.run_id)
            if not disconnected:
                emit({"event": "result", **result})
                return code
        except (_Disconnected, BrokenPipeError):
            pass
        try:
            emit({"event": "result", "ok": False, "error": "disconnected"})
        except BrokenPipeError:
            pass  # The SSH channel may already be gone.
        return 130
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


def _run_phases(spec: _BatchRequest, root: Path, emit: Callable[[dict], None]) -> dict[str, Any]:
    from helmraiser.loop.runner import command_env, command_wrap, helmraiser_env, step_env

    timings: dict[str, float] = {}
    with _phase("sync", timings, emit):
        worktree = _sync_worktree(spec, root)
        rundir = RunDir(spec.run_id, data_dir=root)
        for path in (rundir.evidence, rundir.logs):
            _no_symlinks(root, path)
            path.mkdir(parents=True, exist_ok=True)
        config = _load_host_config(root)
        helmraiser = helmraiser_env(spec.run_id, worktree, rundir.evidence, spec.base)
        env = command_env(helmraiser, spec.env)
        isolation = _HostIsolation(config, root, worktree / Path.home())
        isolation.allowed_domains = spec.allowed_domains
        isolation.set_project_deny_read(spec.deny_read, worktree)
        unavailable = isolation.check_available()
        if unavailable is not None:
            raise RuntimeError(unavailable)

    with _phase("setup", timings, emit):
        setup = _run_setup(spec, root, config, isolation, worktree, rundir, env)
    with _phase("services", timings, emit):
        if spec.services:
            # Record this before Docker can create the first container. A later drop
            # must not forget a disconnected batch just because Docker is offline.
            marker = rundir.path / _SERVICES_USED
            _no_symlinks(root, marker)
            marker.touch()
        running = _start_batch_services(spec, helmraiser)
    with _phase("steps", timings, emit):
        _no_symlinks(root, rundir.path / COMMAND_SETTINGS_FILENAME.format(kind=spec.kind))
        failure = FailureReport(
            spec.excerpt_lines,
            spec.excerpt_chars,
            rundir.logs,
            spec.log_prefix,
            tuple(service.host_port for service in running),
        )
        steps: tuple[VerifyStep | EvidenceStep, ...] = (
            spec.verify_steps if spec.kind == "verify" else spec.evidence_steps
        )
        for index, step in enumerate(steps, 1):
            log = failure.log_path(index, step.name)
            if log is not None:
                _no_symlinks(root, log)
        sandbox = command_wrap(isolation, worktree, rundir.path, spec.kind, running)
        overrides = step_env({name: env[name] for name in spec.env}, running)
        with _payload_wrap(sandbox, overrides, rundir.path) as wrap:
            if spec.kind == "verify":
                verified = run_verify(
                    spec.verify_steps,
                    worktree,
                    spec.run_id,
                    spec.tail_lines,
                    helmraiser,
                    wrap,
                    failure,
                )
                results = [result.as_dict() for result in verified]
            else:
                evidence = run_evidence(
                    spec.evidence_steps,
                    worktree,
                    spec.run_id,
                    _FetchableEvidence(rundir.evidence),
                    spec.tail_lines,
                    helmraiser,
                    wrap,
                    failure,
                )
                results = [result.as_dict() for result in evidence]
    return {"kind": spec.kind, "setup": setup, "results": results, "timings": timings}


@contextmanager
def _payload_wrap(sandbox: Wrap | None, overrides: dict[str, str], run_dir: Path) -> Iterator[Wrap]:
    """Apply project variables after srt (and its relay) have started, never to the launcher."""
    if sandbox is None:
        raise RuntimeError("remote commands require process isolation")
    if not overrides:
        yield sandbox
        return

    # Keep values out of the srt argv and out of the evidence/logs sent back by fetch.
    # A NUL separates assignments so even multiline values are data, not shell source.
    with tempfile.NamedTemporaryFile(dir=run_dir, prefix=".payload-env-") as env_file:
        for key, value in overrides.items():
            env_file.write(os.fsencode(f"{key}={value}\0"))
        env_file.flush()
        prefix = [
            "/bin/bash",
            "-c",
            'mapfile -d "" -t vars < "$1" || exit 125; shift; exec /usr/bin/env -- "${vars[@]}" "$@"',
            "helmraiser-env",
            env_file.name,
        ]
        yield lambda argv: sandbox([*prefix, *argv])


@contextmanager
def _phase(name: str, timings: dict[str, float], emit: Callable[[dict], None]) -> Iterator[None]:
    started = time.monotonic()
    try:
        emit({"event": "phase", "phase": name, "status": "start", "seconds": 0.0})
        yield
    finally:
        timings[name] = time.monotonic() - started
        emit({"event": "phase", "phase": name, "status": "end", "seconds": timings[name]})


class _HostIsolation(ProcessIsolation):
    """Keep host control paths out of both sandbox profiles' writable roots."""

    def __init__(self, config: dict[str, Any], root: Path, home: Path):
        super().__init__(config, data_dir=root)
        self._root = root
        self._state = tuple(
            root / name for name in ("repos", "runs", "worktrees", "setup-cache", "config.json")
        )
        # srt adds these writes under its own (host) HOME. A payload-only HOME
        # under the worktree does not change the launcher's filesystem grants.
        for path in (
            Path("/tmp/claude"),
            Path("/private/tmp/claude"),
            home / ".npm/_logs",
            home / ".claude/debug",
        ):
            if self._overlaps_state(path.resolve()):
                raise ValueError(f"host state overlaps an srt default write directory: {path}")

    def _overlaps_state(self, path: Path) -> bool:
        return any(
            path.is_relative_to(state) or state.is_relative_to(path) for state in self._state
        )

    def _restrict_writes(self, settings: dict[str, Any], *writable: Path) -> dict[str, Any]:
        for path in writable:
            _no_symlinks(self._root, path)
        fs = settings["filesystem"]
        # When /tmp contains host state, retain only the configured scratch directory
        # rather than making the parent writable. Reject other overlapping grants.
        writes = [
            p
            for p in fs["allowWrite"]
            if p != "/tmp" or not self._overlaps_state(Path(p).resolve())
        ]
        writes.append(str(self.tmpdir))
        safe = []
        for write in writes:
            path = Path(write).resolve()
            # srt treats a trailing /** as a grant to the parent, not a literal path.
            if write.endswith("/**") or str(path).endswith("/**"):
                raise ValueError(f"sandbox write path must be literal: {write}")
            if self._overlaps_state(path) and not any(path.is_relative_to(p) for p in writable):
                raise ValueError(f"sandbox write path overlaps protected host state: {path}")
            safe.append(str(path))
        fs["allowWrite"] = list(dict.fromkeys(safe))
        return settings

    def settings(
        self,
        worktree: Path,
        run_dir: Path,
        *,
        command: bool = False,
        service_ports: tuple[int, ...] = (),
        extra_read: tuple[Path, ...] = (),
    ) -> dict[str, Any]:
        settings = super().settings(
            worktree, run_dir, command=command, service_ports=service_ports, extra_read=extra_read
        )
        return self._restrict_writes(settings, worktree, run_dir / "evidence")

    def setup_settings(
        self,
        worktree: Path,
        run_dir: Path,
        write: tuple[Path, ...],
        allowed_domains: tuple[str, ...],
        *,
        setup_cache: Path | None = None,
    ) -> dict[str, Any]:
        settings = super().setup_settings(
            worktree, run_dir, write, allowed_domains, setup_cache=setup_cache
        )
        writable = (worktree, setup_cache) if setup_cache is not None else (worktree,)
        return self._restrict_writes(settings, *writable)


def _run_setup(
    spec: _BatchRequest,
    root: Path,
    config: dict[str, Any],
    isolation: ProcessIsolation,
    worktree: Path,
    rundir: RunDir,
    env: dict[str, str],
) -> dict[str, Any] | None:
    setup = spec.setup
    if setup is None:
        return None
    key_path = rundir.path / "setup-key"
    _no_symlinks(root, key_path)
    key = setup.key.encode("utf-8")
    try:
        if key_path.read_bytes() == key:
            return None
    except FileNotFoundError:
        pass
    from helmraiser.loop.runner import DEFAULT_SETUP_TIMEOUT

    timeout = _integer(config.get("setup_timeout", DEFAULT_SETUP_TIMEOUT), "setup_timeout", 1)
    if setup.config.sandbox == "host":
        # An identity wrap keeps the control stream out of even an unconfined setup's stdin.
        result = run_shell(setup.command, worktree, timeout, env, lambda argv: argv)
    else:
        _no_symlinks(root, rundir.path / SETUP_SETTINGS_FILENAME)
        # Cache identity is the project, but relative write allowances follow the worktree.
        setup_env, cache_write, cache = prepare_setup(
            worktree.parent, root, replace(setup.config, write=()), env
        )
        write = (*setup_write_paths(setup.config, worktree, setup_env), *cache_write)

        def wrap(argv: list[str]) -> list[str]:
            return isolation.wrap_setup(
                argv, worktree, rundir.path, write, setup.config.allowed_domains, setup_cache=cache
            )

        keys = _HOST_ENV | spec.env.keys() | (setup_env.keys() - env.keys())
        overrides = {name: setup_env[name] for name in keys}
        with _payload_wrap(wrap, overrides, rundir.path) as wrapped:
            result = run_shell(setup.command, worktree, timeout, command_environment({}), wrapped)
    output = result.output
    if result.timed_out:
        output += f"\n[helmraiser] setup timed out after {timeout}s"
    summary = {
        "exit_code": result.exit_code,
        "seconds": result.seconds,
        "tail": tail_lines(output, spec.tail_lines),
    }
    if result.exit_code != 0:
        raise _BatchError(4, "setup_failed", setup=summary)
    _no_symlinks(root, key_path)
    key_path.write_bytes(key)
    return summary


def _start_batch_services(spec: _BatchRequest, helmraiser: dict[str, str]) -> list[RunningService]:
    from helmraiser.loop.runner import start_services

    error = _stop_batch_services(spec.run_id)
    if error is not None and spec.services:
        raise _BatchError(5, f"services_failed: {error}")
    running: list[RunningService] = []
    try:
        start_services(spec.run_id, spec.services, helmraiser, lambda *_: None, running)
    except ServiceError as exc:
        raise _BatchError(5, f"services_failed: {exc}") from exc
    return running


def _stop_batch_services(run_id: str) -> str | None:
    try:
        _, error = stop_services(run_id)
    except Exception as exc:  # Cleanup must not mask the batch result.
        error = str(exc)
    if error is not None:
        print(f"host-exec: services cleanup for {run_id}: {error}", file=sys.stderr)
    return error


def _load_host_config(root: Path) -> dict[str, Any]:
    path = root / "config.json"
    _no_symlinks(root, path)
    try:
        config = _object(json.loads(path.read_text(encoding="utf-8")), "host config")
    except FileNotFoundError:
        config = {}
    isolation = config.get("isolation")
    isolation = {} if isolation is None else _object(isolation, "isolation")
    config["isolation"] = isolation
    for field in ("srt", "tmpdir"):
        if field in isolation and not (field == "srt" and isolation[field] is None):
            _text(isolation[field], f"isolation.{field}", nonempty=True)
    for field in ("projects_root", "deny_read", "allowed_domains"):
        value = isolation.get(field)
        if field == "projects_root" and value is None:
            isolation[field] = [str(root / "worktrees")]
        elif field == "projects_root" and isinstance(value, str):
            _text(value, "isolation.projects_root", nonempty=True)
        elif value is not None:
            _strings(value, f"isolation.{field}", nonempty=True)
    return config


def _no_symlinks(root: Path, path: Path) -> None:
    """Do not cross symlinks under the selected root when accessing host state."""
    current = root
    for component in path.relative_to(root).parts:
        current /= component
        if current.is_symlink():
            raise ValueError(f"symlink in host layout: {current}")


def _paths(root: Path, project: str, run_id: str) -> tuple[Path, Path]:
    mirror = root / "repos" / f"{project}.git"
    worktree = root / "worktrees" / project / run_id
    for path in (mirror, worktree):
        _no_symlinks(root, path)
    return mirror, worktree


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "--no-replace-objects", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"},
        check=check,
    )


def _require_linked_worktree(mirror: Path, worktree: Path) -> None:
    if not (worktree / ".git").is_symlink() and (worktree / ".git").is_file():
        admin = Path(_git(worktree, "rev-parse", "--absolute-git-dir").stdout.rstrip("\n"))
        if admin.parent == mirror / "worktrees":
            _no_symlinks(mirror, admin / "gitdir")
            backref = admin / (admin / "gitdir").read_text(encoding="utf-8").rstrip("\n")
            common = _git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")
            if backref.resolve() == worktree / ".git" and common.stdout.rstrip("\n") == str(mirror):
                return
    raise ValueError(f"not a linked worktree of {mirror}: {worktree}")


def _mirror_format(mirror: Path) -> str:
    info = _git(
        mirror, "rev-parse", "--is-bare-repository", "--show-object-format", "--absolute-git-dir"
    )
    bare, object_format, git_dir = info.stdout.rstrip("\n").split("\n", 2)
    if bare != "true" or git_dir != str(mirror):
        raise ValueError(f"not a bare repository: {mirror}")
    return object_format


def _sync_worktree(spec: _BatchRequest, root: Path) -> Path:
    mirror, worktree = _paths(root, spec.project, spec.run_id)
    if not mirror.is_dir():
        raise _BatchError(3, "missing_commit")
    if (
        len(spec.head) != {"sha1": 40, "sha256": 64}.get(_mirror_format(mirror))
        or _git(mirror, "cat-file", "-t", spec.head, check=False).stdout.strip() != "commit"
    ):
        raise _BatchError(3, "missing_commit")
    if worktree.exists():
        _require_linked_worktree(mirror, worktree)
        _git(worktree, "checkout", "--force", "--detach", spec.head)
        _git(worktree, "clean", "-fd")
    else:
        _git(mirror, "worktree", "add", "--detach", str(worktree), spec.head)
    return worktree


class _ArchiveTooLarge(Exception):
    pass


@contextmanager
def _archive_entry_fd(path: Path) -> Iterator[int]:
    """Pin an archive entry without following a symlink in any component."""
    flags = os.O_PATH | os.O_NOFOLLOW
    fd = os.open("/", flags | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        entry = os.open(path.name, flags, dir_fd=fd)
        try:
            yield entry
        finally:
            os.close(entry)
    finally:
        os.close(fd)


class _FetchableEvidence(Path):
    """The evidence runner's glob view: only files that host-exec can actually send."""

    def glob(self, pattern: str, **kwargs: Any) -> Generator[Self, None, None]:
        for path in super().glob(pattern, **kwargs):
            try:
                with _archive_entry_fd(path) as fd:
                    regular = stat.S_ISREG(os.fstat(fd).st_mode)
            except (NotADirectoryError, FileNotFoundError):
                continue  # A directory component was a symlink, or the entry vanished.
            if regular:
                yield path


def _archive_entries(rundir: RunDir) -> list[tuple[Path, int | None]]:
    entries: list[tuple[Path, int | None]] = []
    pending = [rundir.logs, rundir.evidence]
    total = 0
    while pending:
        path = pending.pop()
        try:
            with _archive_entry_fd(path) as fd:
                info = os.fstat(fd)
                if stat.S_ISDIR(info.st_mode):
                    entries.append((path, None))
                    names = os.listdir(f"/proc/self/fd/{fd}")
                    pending.extend(path / name for name in sorted(names, reverse=True))
                elif path.parent != rundir.path and stat.S_ISREG(info.st_mode):
                    total += info.st_size
                    if total > FETCH_MAX_BYTES:
                        raise _ArchiveTooLarge
                    entries.append((path, info.st_size))
        except FileNotFoundError:
            continue
    return entries


def fetch(run_id: str, root: Path, out: BinaryIO) -> int:
    """Stream only the run's evidence and logs, after checking the combined size."""
    try:
        root = _root_path(root)
        run_id = _run_id(run_id)
    except ValueError as exc:
        print(f"host-exec fetch: {exc}", file=sys.stderr)
        return 2
    except (OSError, RuntimeError) as exc:
        print(f"host-exec fetch: {exc}", file=sys.stderr)
        return 1
    rundir = RunDir(run_id, data_dir=root)
    try:
        _no_symlinks(root, rundir.path)
        entries = _archive_entries(rundir)
        with tarfile.open(fileobj=out, mode="w|gz", dereference=True) as archive:
            for path, size in entries:
                with _archive_entry_fd(path) as fd:
                    # The only link we dereference is this descriptor, pinned above.
                    # Never reopen the prewalk path through a possibly replaced symlink.
                    mode = os.fstat(fd).st_mode
                    if not (stat.S_ISDIR(mode) if size is None else stat.S_ISREG(mode)):
                        raise ValueError(f"archive entry changed type: {path}")
                    pinned = f"/proc/self/fd/{fd}"
                    member = archive.gettarinfo(pinned, arcname=str(path.relative_to(rundir.path)))
                    if member is None:
                        raise ValueError(f"not an archiveable entry: {path}")
                    if size is None:
                        archive.addfile(member)
                    else:
                        if member.size != size:
                            raise ValueError(f"archive entry changed size: {path}")
                        with open(pinned, "rb") as data:
                            archive.addfile(member, data)
    except _ArchiveTooLarge:
        print(f"host-exec fetch: evidence and logs exceed {FETCH_MAX_BYTES} bytes", file=sys.stderr)
        return 6
    except (OSError, ValueError, tarfile.TarError) as exc:
        print(f"host-exec fetch: {exc}", file=sys.stderr)
        return 1
    return 0


def drop(project: str, run_id: str, root: Path) -> int:
    """Remove this run's host state without removing its project mirror."""
    try:
        project = _project_name(project)
        run_id = _run_id(run_id)
        root = _root_path(root)
    except ValueError as exc:
        print(f"host-exec drop: {exc}", file=sys.stderr)
        return 2
    except (OSError, RuntimeError) as exc:
        print(f"host-exec drop: {exc}", file=sys.stderr)
        return 1

    try:
        rundir = RunDir(run_id, data_dir=root)
        marker = rundir.path / _SERVICES_USED
        _no_symlinks(root, marker)
        ids = run_containers(run_id)
        if ids is None:
            if marker.exists():
                raise ServiceError("cannot check this run's services: docker ps failed")
        elif error := remove_containers(ids):
            # Even an otherwise unmarked run can have labelled leftovers. Retain
            # the obligation across retries if the daemon goes down after this.
            rundir.path.mkdir(parents=True, exist_ok=True)
            marker.touch()
            raise ServiceError(error)

        mirror, worktree = _paths(root, project, run_id)
        if mirror.exists() or worktree.exists():
            _mirror_format(mirror)
            if worktree.exists():
                _require_linked_worktree(mirror, worktree)
                _git(mirror, "worktree", "remove", "--force", str(worktree))
            _git(mirror, "worktree", "prune", "--expire", "now")
        if rundir.path.exists():
            shutil.rmtree(rundir.path)
    except (OSError, ValueError, ServiceError, subprocess.SubprocessError) as exc:
        print(f"host-exec drop: {exc}", file=sys.stderr)
        return 1
    return 0
