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
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from subprocess import SubprocessError
from threading import current_thread, main_thread
from types import FrameType
from typing import Any, BinaryIO, Literal, cast
from uuid import UUID, uuid4

from helmraiser.isolation.placeholders import PLACEHOLDER_NAMES
from helmraiser.isolation.process import ProcessIsolation
from helmraiser.isolation.setup import prepare_setup
from helmraiser.ledger.rundir import RunDir
from helmraiser.loop.evidence import EvidenceResult, run_evidence
from helmraiser.loop.excerpt import FailureReport
from helmraiser.loop.services import RunningService, ServiceError, stop_services
from helmraiser.loop.shell import ShellCancellation, ShellCancelled, run_shell, tail_lines
from helmraiser.loop.verify import VerifyResult, run_verify
from helmraiser.task import project as project_config
from helmraiser.task.model import EvidenceStep, VerifyStep
from helmraiser.task.project import ServiceSpec, SetupConfig

PROTOCOL = 1
FETCH_MAX_BYTES = 200_000_000
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SHA = re.compile(r"[a-fA-F0-9]{40}")
_HOST_ENV = set(
    "HELMRAISER_RUN_ID HELMRAISER_WORKTREE HELMRAISER_EVIDENCE_DIR HELMRAISER_BASE_SHA".split()
)
_HOST_ERRORS = (OSError, ValueError, TypeError, RuntimeError, OverflowError, SubprocessError)


type _Setup = tuple[str, str, SetupConfig]  # command, key, config


@dataclass(frozen=True)
class _BatchRequest:
    run_id: str
    project: str
    head: str
    base: str
    kind: Literal["verify", "evidence"]
    failure: FailureReport
    steps: tuple[VerifyStep | EvidenceStep, ...]
    env: dict[str, str]
    setup: _Setup | None
    services: tuple[ServiceSpec, ...]
    allowed_domains: tuple[str, ...]
    deny_read: tuple[str, ...]
    tail_lines: int


def _object(value: object, field: str, required: str = "") -> dict[str, Any]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"{field} must be an object with string keys")
    missing = sorted(set(required.split()) - value.keys())
    if missing:
        raise ValueError(f"{field} missing: {', '.join(missing)}")
    return value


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
    if type(value) is not int or (minimum is not None and value < minimum):
        requirement = "an integer" if minimum is None else f"an integer >= {minimum}"
        raise ValueError(f"{field} must be {requirement}")
    return value


def _matching(value: object, field: str, pattern: re.Pattern[str] = _NAME) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"invalid {field}")
    return value


def _run_id(value: object) -> str:
    try:
        return str(UUID(_text(value, "run_id")))
    except ValueError:
        raise ValueError("run_id must be a UUID") from None


def _root_path(root: Path) -> Path:
    if not root.is_absolute():
        raise ValueError("root must be absolute")
    return root.resolve()


def _env(value: object, field: str, *, reserved: bool = True) -> dict[str, str]:
    result = {}
    for name, item in _object(value, field).items():
        if not project_config.ENV_NAME.fullmatch(name):
            raise ValueError(f"{field}: invalid environment variable name {name!r}")
        if reserved and name in _HOST_ENV:
            raise ValueError(f"{field}: {name} is reserved")
        result[name] = _text(item, f"{field}.{name}")
    return result


def _parse_step(value: object, kind: str) -> VerifyStep | EvidenceStep:
    required = "name run timeout" if kind == "verify" else "name run timeout artifacts criteria"
    step = _object(value, "step", required)
    if step.get("sandbox") is not None:
        raise ValueError("step.sandbox must be null (remote steps cannot run on the host)")
    name, run = (_text(step[k], f"step.{k}", nonempty=True) for k in ("name", "run"))
    timeout = _integer(step["timeout"], "step.timeout", 1)
    red, output = step.get("red_on_base", False), step.get("red_output")
    if not isinstance(red, bool):
        raise ValueError("step.red_on_base must be a boolean")
    output = None if output is None else _text(output, "step.red_output")
    if kind == "verify":
        return VerifyStep(name, run, timeout, red_on_base=red, red_output=output)
    artifacts = _strings(step["artifacts"], "step.artifacts", nonempty=True)
    if any(not p.parts or p.is_absolute() or ".." in p.parts for p in map(Path, artifacts)):
        raise ValueError("step.artifacts must be relative globs with a path component and no '..'")
    criteria = _text(step["criteria"], "step.criteria")
    return EvidenceStep(name, run, artifacts, criteria, timeout, red_on_base=red, red_output=output)


def _parse_setup(value: object) -> _Setup | None:
    if value is None:
        return None
    setup = _object(value, "setup", "command key sandbox write allowed_domains")
    sandbox = setup["sandbox"]
    if sandbox not in (None, "host"):
        raise ValueError('setup.sandbox must be null or "host"')
    command, key = (_text(setup[k], f"setup.{k}", nonempty=True) for k in ("command", "key"))
    write = _strings(setup["write"], "setup.write", nonempty=True)
    domains = _strings(setup["allowed_domains"], "setup.allowed_domains", nonempty=True)
    return command, key, SetupConfig(write, domains, sandbox)


def _parse_services(value: object) -> tuple[ServiceSpec, ...]:
    services = []
    for raw in _array(value, "services"):
        fields = _object(raw, "service")
        service = {key: fields[key] for key in fields.keys() & project_config.SERVICE_KEYS}
        _matching(service.get("name"), "service.name", project_config.SERVICE_NAME)
        if _text(service.get("image"), "service.image").strip().startswith("-"):
            raise ValueError("service.image must not start with '-'")
        _env(service.get("env", {}), "service.env", reserved=False)
        for name, template in _env(service.get("provides", {}), "service.provides").items():
            if re.search(r"[{}]", re.sub(r"\{\{|\}\}|\{host\}|\{port\}", "", template)):
                raise ValueError(f"service.provides.{name} must use only {{host}} or {{port}}")
        _strings(service.get("command", []), "service.command")
        if "ready" in service and not _strings(service["ready"], "service.ready"):
            del service["ready"]  # dataclass JSON uses [] for omitted readiness argv
        services.append(service)
    return project_config._services(services, Path("request"))


class _BatchError(ValueError):
    def __init__(self, code: int, error: str, **fields: Any):
        super().__init__(error)
        self.code = code
        self.fields = {"error": error, **fields}


def _parse_request(value: object) -> _BatchRequest:
    raw = _object(value, "request")
    protocol = _integer(raw.get("protocol"), "protocol")
    if protocol != PROTOCOL:
        raise _BatchError(2, f"protocol: host speaks {PROTOCOL}, request {protocol}")
    required = (
        "run_id project head base kind log_prefix steps env setup services "
        "allowed_domains deny_read tail_lines excerpt_lines excerpt_chars"
    )
    _object(raw, "request", required)
    kind = raw["kind"]
    if kind not in ("verify", "evidence"):
        raise ValueError('kind must be "verify" or "evidence"')
    steps = tuple(_parse_step(step, kind) for step in _array(raw["steps"], "steps"))
    failure = FailureReport(
        _integer(raw["excerpt_lines"], "excerpt_lines", 0),
        _integer(raw["excerpt_chars"], "excerpt_chars", 0),
        log_prefix=_matching(raw["log_prefix"], "log_prefix"),
    )
    return _BatchRequest(
        _run_id(raw["run_id"]),
        _matching(raw["project"], "project"),
        _matching(raw["head"], "head SHA-1", _SHA).lower(),
        _matching(raw["base"], "base SHA-1", _SHA).lower(),
        kind,
        failure,
        steps,
        _env(raw["env"], "env"),
        _parse_setup(raw["setup"]),
        _parse_services(raw["services"]),
        _strings(raw["allowed_domains"], "allowed_domains", nonempty=True),
        _strings(raw["deny_read"], "deny_read", nonempty=True),
        _integer(raw["tail_lines"], "tail_lines", 0),
    )


def run_batch(request: dict, root: Path, emit: Callable[[dict], None]) -> int:
    """Run a batch; failing steps still count as a completed batch."""
    cancellation = ShellCancellation()
    previous = None

    def disconnect(_signum: int, _frame: FrameType | None) -> None:
        cancellation.request()

    try:
        with suppress(ShellCancelled, BrokenPipeError):
            try:
                try:
                    spec, root = _parse_request(request), _root_path(root)
                except ValueError as exc:
                    if isinstance(exc, _BatchError):
                        raise
                    raise _BatchError(2, f"bad_request: {exc}") from exc
                if current_thread() is main_thread():
                    previous = signal.signal(signal.SIGTERM, disconnect)
                try:
                    with cancellation.activate():
                        payload = _run_phases(spec, root, emit, cancellation)
                    result, code = {"ok": True, **payload}, 0
                finally:
                    _stop_batch_services(spec.run_id)
            except _BatchError as exc:
                result, code = {"ok": False, **exc.fields}, exc.code
            except BrokenPipeError:
                raise
            except _HOST_ERRORS as exc:
                result, code = {"ok": False, "error": f"host_error: {exc}"}, 1
            if not cancellation.cancelled:
                emit({"event": "result", **result})
                return code
        with suppress(BrokenPipeError):
            emit({"event": "result", "ok": False, "error": "disconnected"})
        return 130
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


@contextmanager
def _phase(
    name: str,
    timings: dict[str, float],
    emit: Callable[[dict], None],
    cancellation: ShellCancellation,
) -> Iterator[None]:
    started = time.monotonic()
    try:
        emit({"event": "phase", "phase": name, "status": "start", "seconds": 0.0})
        cancellation.check()
        yield
    finally:
        timings[name] = time.monotonic() - started
        emit({"event": "phase", "phase": name, "status": "end", "seconds": timings[name]})


def _run_phases(
    spec: _BatchRequest, root: Path, emit: Callable[[dict], None], cancellation: ShellCancellation
) -> dict[str, Any]:
    from helmraiser.loop import runner

    timings: dict[str, float] = {}
    with _phase("sync", timings, emit, cancellation):
        worktree = _sync_worktree(spec, root)
        cancellation.check()  # Let Git finish updating the linked worktree first.
        rundir = RunDir(spec.run_id, data_dir=root)
        for path in (rundir.evidence, rundir.logs):
            path.mkdir(parents=True, exist_ok=True)
        config = _load_host_config(root)
        isolation = ProcessIsolation(config, data_dir=root)
        isolation.allowed_domains = spec.allowed_domains
        isolation.set_project_deny_read(spec.deny_read, worktree)
        if unavailable := isolation.check_available():
            raise RuntimeError(unavailable)

    helmraiser = runner.helmraiser_env(spec.run_id, worktree, rundir.evidence, spec.base)
    env = runner.command_env(helmraiser, spec.env)
    with _phase("setup", timings, emit, cancellation):
        setup = _run_setup(spec, root, config, isolation, worktree, rundir, env)
    with _phase("services", timings, emit, cancellation):
        _stop_batch_services(spec.run_id)
        cancellation.check()
        running: list[RunningService] = []
        try:
            runner.start_services(
                spec.run_id, spec.services, helmraiser, lambda *_: cancellation.check(), running
            )
        except ServiceError as exc:
            raise _BatchError(5, f"services_failed: {exc}") from exc
    with _phase("steps", timings, emit, cancellation):
        wrap = runner.command_wrap(isolation, worktree, rundir.path, spec.kind, running)
        ports = tuple(service.host_port for service in running)
        failure = replace(spec.failure, log_dir=rundir.logs, provided_ports=ports)
        options = (spec.tail_lines, runner.step_env(env, running), wrap, failure)
        results: Sequence[VerifyResult | EvidenceResult]
        # The parser builds every step with the validated batch kind.
        if spec.kind == "verify":
            results = run_verify(
                cast(tuple[VerifyStep, ...], spec.steps), worktree, spec.run_id, *options
            )
        else:
            steps = cast(tuple[EvidenceStep, ...], spec.steps)
            results = run_evidence(steps, worktree, spec.run_id, rundir.evidence, *options)
    serialized = [result.as_dict() for result in results]
    return {"kind": spec.kind, "setup": setup, "results": serialized, "timings": timings}


def _run_setup(
    spec: _BatchRequest,
    root: Path,
    config: dict[str, Any],
    isolation: ProcessIsolation,
    worktree: Path,
    rundir: RunDir,
    env: dict[str, str],
) -> dict[str, Any] | None:
    from helmraiser.loop.runner import DEFAULT_SETUP_TIMEOUT

    if spec.setup is None:
        return None
    command, setup_key, setup = spec.setup
    key_path, key = rundir.path / "setup-key", setup_key.encode("utf-8")
    if key_path.exists() and key_path.read_bytes() == key:
        return None
    timeout = _integer(config.get("setup_timeout", DEFAULT_SETUP_TIMEOUT), "setup_timeout", 1)
    key_path.unlink(missing_ok=True)  # A failed replacement may have changed the environment.
    if setup.sandbox == "host":
        # The identity wrap makes run_shell give setup DEVNULL stdin.
        result = run_shell(command, worktree, timeout, env, lambda argv: argv)
    else:
        # Cache identity is the project; relative write allowances follow the worktree.
        env, cache_write, cache = prepare_setup(
            worktree.parent, root, replace(setup, write=()), env
        )
        write = (*project_config.setup_write_paths(setup, worktree, env), *cache_write)

        def wrap(argv: list[str]) -> list[str]:
            return isolation.wrap_setup(
                argv, worktree, rundir.path, write, setup.allowed_domains, setup_cache=cache
            )

        result = run_shell(command, worktree, timeout, env, wrap)
    note = f"\n[helmraiser] setup timed out after {timeout}s" if result.timed_out else ""
    tail = tail_lines(result.output + note, spec.tail_lines)
    summary = {"exit_code": result.exit_code, "seconds": result.seconds, "tail": tail}
    if result.exit_code != 0:
        raise _BatchError(4, "setup_failed", setup=summary)
    key_path.write_bytes(key)
    return summary


def _stop_batch_services(run_id: str) -> None:
    try:
        _, error = stop_services(run_id)
    except Exception as exc:  # Best-effort cleanup must not mask the result.
        error = str(exc)
    if error is not None:
        print(f"host-exec: services cleanup for {run_id}: {error}", file=sys.stderr)


def _load_host_config(root: Path) -> dict[str, Any]:
    config = {}
    path = root / "config.json"
    with suppress(FileNotFoundError):
        config = _object(json.loads(path.read_text(encoding="utf-8")), "host config")
    isolation = _object(config.get("isolation") or {}, "isolation")
    if isolation.get("projects_root") is None:
        isolation["projects_root"] = [str(root / "worktrees")]
    config["isolation"] = isolation
    return config


def _paths(root: Path, project: str, run_id: str) -> tuple[Path, Path]:
    return root / "repos" / f"{project}.git", root / "worktrees" / project / run_id


def _git(repo: Path, *args: str, check: bool = True) -> str:
    return subprocess.run(
        ["git", "--no-replace-objects", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"},
        check=check,
    ).stdout.rstrip("\n")


def _exclude_placeholders(mirror: Path) -> None:
    """Hide srt's mount-point placeholders from untracked-file checks in run worktrees.

    A step sees them while it runs, and ``git ls-files --others`` would list them."""
    path = mirror / "info" / "exclude"
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    present = set(text.splitlines())
    missing = [f"/{name}" for name in PLACEHOLDER_NAMES if f"/{name}" not in present]
    if not missing:
        return
    if text and not text.endswith("\n"):
        text += "\n"
    path.parent.mkdir(exist_ok=True)
    # Batches of one project can run at once; replace the file whole.
    temporary = path.with_name(f"exclude.{uuid4().hex}.tmp")
    temporary.write_text(text + "\n".join(missing) + "\n", encoding="utf-8")
    temporary.replace(path)


def _sync_worktree(spec: _BatchRequest, root: Path) -> Path:
    mirror, worktree = _paths(root, spec.project, spec.run_id)
    if not mirror.is_dir() or _git(mirror, "cat-file", "-t", spec.head, check=False) != "commit":
        raise _BatchError(3, "missing_commit")
    if _git(mirror, "rev-parse", "--is-bare-repository", "--show-object-format") != "true\nsha1":
        raise ValueError(f"not a SHA-1 bare repository: {mirror}")
    _exclude_placeholders(mirror)
    if worktree.exists():
        admin = Path(_git(worktree, "rev-parse", "--absolute-git-dir"))
        # Batches of this run never overlap. A disconnected checkout can leave this lock.
        (admin / "index.lock").unlink(missing_ok=True)
        _git(worktree, "checkout", "--force", "--detach", spec.head)
        _git(worktree, "clean", "-fd")
    else:
        _git(mirror, "worktree", "add", "--detach", str(worktree), spec.head)
    return worktree


def _command_error(action: str, error: Exception | str, code: int = 1) -> int:
    print(f"host-exec {action}: {error}", file=sys.stderr)
    return code


def fetch(run_id: str, root: Path, out: BinaryIO) -> int:
    """Stream a gzip tar of evidence and logs after checking the regular-file size."""
    try:
        rundir = RunDir(_run_id(run_id), data_dir=_root_path(root))
    except (OSError, RuntimeError, ValueError) as exc:
        return _command_error("fetch", exc, 2 if isinstance(exc, ValueError) else 1)
    try:
        pending = [p for p in (rundir.logs, rundir.evidence) if p.is_symlink() or p.exists()]
        entries, size = [], 0
        while pending:
            path = pending.pop()
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                pending.extend(path.iterdir())
            elif stat.S_ISREG(info.st_mode):
                size += info.st_size
                if size > FETCH_MAX_BYTES:
                    error = f"evidence and logs exceed {FETCH_MAX_BYTES} bytes"
                    return _command_error("fetch", error, 6)
            elif not stat.S_ISLNK(info.st_mode):
                continue
            entries.append(path)
        with tarfile.open(fileobj=out, mode="w|gz", dereference=False) as archive:
            for path in entries:
                archive.add(path, arcname=str(path.relative_to(rundir.path)), recursive=False)
    except (OSError, ValueError, tarfile.TarError) as exc:
        return _command_error("fetch", exc)
    return 0


def _drop_error(exc: OSError | SubprocessError, mirror: Path, worktree: Path) -> str:
    if not isinstance(exc, subprocess.CalledProcessError):
        return "; ".join(str(exc).splitlines())
    command = " ".join(exc.cmd[4:6])  # _git's argv after the -C <mirror> option.
    message = f"git {command} failed (exit {exc.returncode})"
    stderr = (
        (exc.stderr or "").replace(str(mirror), "<mirror>").replace(str(worktree), "<worktree>")
    )
    detail = "; ".join(line.strip() for line in stderr.splitlines() if line.strip())
    return f"{message}: {detail}" if detail else message


def _drop_directory_exists(root: Path, path: Path) -> bool:
    directory = root
    for part in path.relative_to(root).parts:
        directory /= part
        try:
            mode = directory.lstat().st_mode
        except FileNotFoundError:
            return False
        if not stat.S_ISDIR(mode):
            raise OSError(f"refusing to drop through a non-directory: {directory}")
    return True


def _is_drop_leftover(mirror: Path, worktree: Path) -> bool:
    with suppress(subprocess.CalledProcessError):
        listing = _git(mirror, "worktree", "list", "--porcelain", "-z")
        if f"worktree {worktree}" in listing.split("\0"):
            return True

    # Git may already have removed the admin entry. The backlink can outlive it.
    gitfile = worktree / ".git"
    try:
        if not stat.S_ISREG(gitfile.lstat().st_mode):
            return False
        with gitfile.open(encoding="utf-8") as fh:
            line = fh.readline().rstrip("\r\n")
        prefix = "gitdir: "
        if not line.startswith(prefix) or not line[len(prefix) :]:
            return False
        target = (worktree / line[len(prefix) :]).resolve()
        if mirror / "worktrees" not in target.parents:
            return False
        try:
            return stat.S_ISDIR(target.stat().st_mode)
        except FileNotFoundError:
            return True  # The admin directory need not survive the failed removal.
    except (OSError, ValueError, RuntimeError):
        return False


def _make_writable_and_remove(path: Path) -> None:
    pending = [path]
    while pending:
        entry = pending.pop()
        mode = entry.lstat().st_mode
        if not stat.S_ISDIR(mode):  # Never chmod files or follow links out of the tree.
            continue
        permissions = stat.S_IMODE(mode)
        if permissions & stat.S_IRWXU != stat.S_IRWXU:
            entry.chmod(permissions | stat.S_IRWXU)
        pending.extend(entry.iterdir())

    def on_error(_function: Callable[..., Any], refused_path: str, exc: BaseException) -> None:
        detail = exc.strerror if isinstance(exc, OSError) else None
        raise OSError(f"{detail or exc}: {refused_path}") from exc

    shutil.rmtree(path, onexc=on_error)


def _remove_drop_worktree(mirror: Path, worktree: Path) -> str | None:
    """Remove the worktree, or return the failure reason."""
    try:
        _git(mirror, "worktree", "remove", "--force", str(worktree))
        return None
    except subprocess.CalledProcessError as exc:
        initial_error = exc

    try:
        with suppress(subprocess.CalledProcessError):  # An unlocked worktree makes this fail.
            _git(mirror, "worktree", "unlock", str(worktree))
        try:
            _git(mirror, "worktree", "remove", "--force", "--force", str(worktree))
        except subprocess.CalledProcessError:
            if not _is_drop_leftover(mirror, worktree):
                raise
            _make_writable_and_remove(worktree)
    except (OSError, SubprocessError) as exc:
        # A partial removal can erase both ownership records. In that case the
        # retry only reports an unknown worktree, not what went wrong initially.
        initial = _drop_error(initial_error, mirror, worktree)
        recovery = _drop_error(exc, mirror, worktree)
        return initial if initial == recovery else f"{initial}; recovery: {recovery}"
    return None


def drop(project: str, run_id: str, root: Path) -> int:
    """Remove this run's host state without removing its project mirror."""
    try:
        project, run_id, root = _matching(project, "project"), _run_id(run_id), _root_path(root)
    except (OSError, RuntimeError, ValueError) as exc:
        return _command_error("drop", exc, 2 if isinstance(exc, ValueError) else 1)
    _stop_batch_services(run_id)
    mirror, worktree = _paths(root, project, run_id)
    try:
        worktree_exists = _drop_directory_exists(root, worktree)
        if mirror.is_dir():
            if worktree_exists:
                error = _remove_drop_worktree(mirror, worktree)
                if error is not None:
                    return _command_error("drop", error)
            _git(mirror, "worktree", "prune", "--expire", "now")
        elif worktree_exists:
            shutil.rmtree(worktree)
        rundir = RunDir(run_id, data_dir=root)
        if _drop_directory_exists(root, rundir.path):
            _make_writable_and_remove(rundir.path)
    except (OSError, SubprocessError) as exc:
        return _command_error("drop", _drop_error(exc, mirror, worktree))
    return 0
