"""Local client for running a governed run's step batch on a remote host."""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import re
import selectors
import shlex
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import time
import zlib
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from string import Template
from typing import Any, BinaryIO, Literal, TypedDict

from helmraiser import hosts
from helmraiser.ledger.db import IDLE_RUN_STATUSES, LIVE_RUN_STATUSES, Ledger
from helmraiser.loop.evidence import EvidenceResult
from helmraiser.loop.verify import VerifyResult
from helmraiser.pipeline.run_identity import resolve_run_id
from helmraiser.task.model import EvidenceStep, VerifyStep
from helmraiser.task.project import ServiceSpec

_EVENT = Callable[[str, dict[str, Any]], None]
_HOST_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    RuntimeError,
    OverflowError,
    subprocess.SubprocessError,
)
_EXECUTABLES: dict[tuple[str, str], Path] = {}
DROP_REASON_LIMIT = 600
DROP_ATTEMPT_LIMIT = 5


class StepSetup(TypedDict):
    command: str
    key: str
    sandbox: str | None
    write: tuple[str, ...]
    allowed_domains: tuple[str, ...]


@dataclass(frozen=True)
class StepBatch:
    run_id: str
    project: Path
    head: str
    base: str
    kind: Literal["verify", "evidence"]
    log_prefix: str
    steps: tuple[VerifyStep | EvidenceStep, ...]
    env: dict[str, str]
    setup: StepSetup | None
    services: tuple[ServiceSpec, ...]
    allowed_domains: tuple[str, ...]
    deny_read: tuple[str, ...]
    tail_lines: int
    excerpt_lines: int
    excerpt_chars: int
    isolation_level: str
    evidence_dir: Path
    logs_dir: Path
    remote_refs: tuple[str, ...] = ()

    def request(self) -> dict[str, Any]:
        from helmraiser.loop.host_exec import PROTOCOL

        steps = []
        for step in self.steps:
            raw = asdict(step)
            if isinstance(step, EvidenceStep):
                raw["artifacts"] = list(step.artifacts)
            steps.append(raw)
        setup = self.setup
        return {
            "protocol": PROTOCOL,
            "run_id": self.run_id,
            "project": project_key(self.project),
            "head": self.head,
            "base": self.base,
            "kind": self.kind,
            "log_prefix": self.log_prefix,
            "steps": steps,
            "env": dict(self.env),
            "setup": (
                {
                    **setup,
                    "write": list(setup["write"]),
                    "allowed_domains": list(setup["allowed_domains"]),
                }
                if setup is not None
                else None
            ),
            "services": [
                {**asdict(service), "command": list(service.command), "ready": list(service.ready)}
                for service in self.services
            ],
            "allowed_domains": list(self.allowed_domains),
            "deny_read": list(self.deny_read),
            "tail_lines": self.tail_lines,
            "excerpt_lines": self.excerpt_lines,
            "excerpt_chars": self.excerpt_chars,
        }


def project_key(project: Path) -> str:
    """Name a primary checkout on the host, even if its basename is shared."""
    resolved = project.resolve()
    name = re.sub(r"[^A-Za-z0-9._-]", "-", resolved.name) or "project"
    if not name[0].isalnum():
        name = f"project-{name}"
    return f"{name}-{hashlib.sha1(str(resolved).encode()).hexdigest()[:10]}"


def ineligible_reason(batch: StepBatch) -> str | None:
    """Say why this batch needs the local environment, without expanding templates."""
    if batch.isolation_level != "process":
        return "requires process isolation"
    if any(step.sandbox == "host" for step in batch.steps):
        return "step uses sandbox: host"

    templates = [(key == "PATH", value) for key, value in batch.env.items()]
    for service in batch.services:
        templates.extend((False, value) for value in service.env.values())
    if (setup := batch.setup) is not None:
        templates.extend(
            (False, value)
            for value in (
                setup["command"],
                setup["key"],
                *setup["write"],
                *setup["allowed_domains"],
            )
        )
    for allows_path, template in templates:
        for match in Template.pattern.finditer(template):
            name = match["named"] or match["braced"]
            if not name or name.startswith("HELMRAISER_") or (allows_path and name == "PATH"):
                continue
            return f"references local variable {name}"

    probe = subprocess.run(
        ["git", "--no-replace-objects", "cat-file", "-e", f"{batch.head}:.gitmodules"],
        cwd=batch.project,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=5,
        check=False,
    )
    return ".gitmodules in head commit" if probe.returncode == 0 else None


def acquire_slot(host: hosts.Host, data_dir: Path) -> BinaryIO | None:
    """Lock the first free host slot; closing the returned file releases it."""
    directory = data_dir / "hosts" / host.name
    directory.mkdir(parents=True, exist_ok=True)
    for index in range(host.slots):
        slot = (directory / f"slot-{index}.lock").open("ab")
        try:
            fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            slot.close()
        except BaseException:
            slot.close()
            raise
        else:
            return slot
    return None


def _run_lock_path(host: hosts.Host, data_dir: Path, run_id: str) -> Path:
    return data_dir / "hosts" / host.name / f"run-{resolve_run_id(run_id)}.lock"


def _open_run_lock(host: hosts.Host, data_dir: Path, run_id: str) -> BinaryIO:
    """Dispatch and prune flock the same inode; leave the file in place on release."""
    path = _run_lock_path(host, data_dir, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path.open("ab")


def _host_exec_command(host: hosts.Host, executable: Path, *args: str) -> str:
    return shlex.join([str(executable), "host-exec", *args, "--root", str(host.root)])


def _run_batch_command(
    host: hosts.Host, executable: Path, request: dict[str, Any], deadline: float
) -> tuple[dict[str, Any] | None, int, str]:
    """Send one request, keeping stdin open until the host finishes the batch."""
    pending = memoryview((json.dumps(request) + "\n").encode())
    line = bytearray()
    stderr = b""
    result = None

    def remaining() -> float:
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("host batch timed out")
        return seconds

    with (
        subprocess.Popen(
            hosts.ssh_argv(host, _host_exec_command(host, executable, "run")),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc,
        selectors.DefaultSelector() as selector,
    ):
        stdin, stdout, errors = proc.stdin, proc.stdout, proc.stderr
        assert stdin is not None and stdout is not None and errors is not None
        try:
            for pipe in (stdin, stdout, errors):
                os.set_blocking(pipe.fileno(), False)
                selector.register(
                    pipe, selectors.EVENT_WRITE if pipe is stdin else selectors.EVENT_READ
                )

            def close_input() -> None:
                if not stdin.closed:
                    if stdin.fileno() in selector.get_map():
                        selector.unregister(stdin)
                    stdin.close()

            # Use the descriptors directly: buffered readline can block on a
            # partial line or hide lines from the selector.
            while selector.get_map():
                for key, _ in selector.select(remaining()):
                    if key.fileobj is stdin:
                        if stdin.closed:
                            continue  # stdout may have closed it in this same select cycle
                        try:
                            pending = pending[os.write(key.fd, pending) :]
                        except BrokenPipeError:
                            close_input()
                        except BlockingIOError:
                            pass
                        else:
                            if not pending:
                                selector.unregister(stdin)
                        continue

                    try:
                        chunk = os.read(key.fd, 65536)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        selector.unregister(key.fd)
                        if key.fileobj is stdout:
                            close_input()
                            if line:
                                raise ValueError("incomplete host JSON line")
                    elif key.fileobj is errors:
                        stderr = (stderr + chunk)[-4096:]
                    else:
                        parts = chunk.split(b"\n")
                        for part in parts[:-1]:
                            line.extend(part)
                            try:
                                record = json.loads(line)
                            except (ValueError, RecursionError) as exc:
                                raise ValueError("malformed host JSON line") from exc
                            line.clear()
                            if not isinstance(record, dict):
                                raise ValueError("host JSON line is not an object")
                            if result is None and record.get("event") == "result":
                                result = record
                                close_input()
                        line.extend(parts[-1])
            status = proc.wait(timeout=remaining())
            return result, status, stderr.decode(errors="replace")
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("host batch timed out") from exc
        finally:
            stdin.close()  # EOF asks the host to stop, before signalling SSH itself.
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def _failure_reason(status: int, stderr: str, *, limit: int = 240) -> str:
    detail = next((line.strip() for line in reversed(stderr.splitlines()) if line.strip()), "")
    if status == 255:
        return f"unreachable: {detail or 'SSH exit 255'}"[:limit]
    return (detail or f"exit {status}")[:limit]


def _decode_results(
    batch: StepBatch, payload: dict[str, Any]
) -> list[VerifyResult | EvidenceResult]:
    if payload.get("kind") != batch.kind:
        raise ValueError("host result kind does not match batch")
    records = payload.get("results")
    if not isinstance(records, list):
        raise ValueError("host results must be an array")

    result_type = VerifyResult if batch.kind == "verify" else EvidenceResult
    results: list[VerifyResult | EvidenceResult] = []
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("host step result must be an object")
        try:
            result = result_type.from_dict(record)
        except TypeError as exc:
            raise ValueError("host step result is missing required fields") from exc
        if result.log is not None:
            if not isinstance(result.log, str) or Path(result.log).name in ("", ".."):
                raise ValueError("host step result has an invalid log path")
            result = replace(result, log=str(batch.logs_dir / Path(result.log).name))
        results.append(result)
    return results


def _copy_outputs(source: Path, destination: Path) -> None:
    if source.is_symlink() or not source.is_dir():
        return
    if destination.is_symlink() or destination.is_file():
        destination.unlink()
    destination.mkdir(parents=True, exist_ok=True)
    for entry in source.iterdir():
        if entry.is_symlink():
            continue
        target = destination / entry.name
        if entry.is_dir():
            _copy_outputs(entry, target)
        elif entry.is_file():
            if target.is_symlink() or target.is_file():
                target.unlink()
            with entry.open("rb") as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst)


def _check_reported_outputs(staged: Path, results: Sequence[VerifyResult | EvidenceResult]) -> None:
    def require_file(path: Path, label: str) -> None:
        # The overlay skips symlinks, including symlinked parent directories.
        if path.resolve() != path or not path.is_file():
            raise ValueError(f"fetch: a reported {label} could not be published")

    for result in results:
        if result.log is not None:
            require_file(staged / "logs" / Path(result.log).name, "log")
        if not isinstance(result, EvidenceResult):
            continue
        if not isinstance(result.artifacts, list):
            raise ValueError("fetch: invalid reported artifact list")
        for name in result.artifacts:
            if not isinstance(name, str):
                raise ValueError("fetch: invalid reported artifact path")
            relative = Path(name)
            if not relative.parts or relative.is_absolute() or ".." in relative.parts:
                raise ValueError("fetch: invalid reported artifact path")
            require_file(staged / "evidence" / relative, "evidence artifact")


def _fetch_outputs(
    host: hosts.Host,
    executable: Path,
    batch: StepBatch,
    results: Sequence[VerifyResult | EvidenceResult],
) -> None:
    result = subprocess.run(
        hosts.ssh_argv(host, _host_exec_command(host, executable, "fetch", batch.run_id)),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=300,
        check=False,
    )
    if result.returncode:
        detail = _failure_reason(result.returncode, result.stderr.decode(errors="replace"))
        raise RuntimeError(f"fetch: {detail}")

    with tempfile.TemporaryDirectory() as staging:
        with tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r:gz") as archive:
            archive.errorlevel = 2  # Treat extraction warnings as failures too.
            try:
                archive.extractall(staging, filter="data")
            except KeyError as exc:
                raise tarfile.ExtractError("fetch: archive link target is missing") from exc
        root = Path(staging).resolve()
        _check_reported_outputs(root, results)
        _copy_outputs(root / "evidence", batch.evidence_dir)
        _copy_outputs(root / "logs", batch.logs_dir)


def _host_executable(host: hosts.Host) -> tuple[Path, str]:
    commit, repo = hosts.code_commit()
    key = (host.name, commit)
    if key not in _EXECUTABLES:
        _EXECUTABLES[key] = hosts.ensure_code(host, commit, repo)
    return _EXECUTABLES[key], commit


def _push_mirror(host: hosts.Host, batch: StepBatch) -> None:
    repos = host.root / "repos"
    mirror = repos / f"{project_key(batch.project)}.git"
    mkdir = shlex.join(["mkdir", "-p", "--", str(repos)])
    exists = shlex.join(["test", "-d", str(mirror)])
    init = shlex.join(["git", "init", "--bare", "-q", str(mirror)])
    remote = hosts.run_remote(host, f"{mkdir} && ({exists} || {init})", timeout=30)
    if remote.returncode:
        raise RuntimeError(f"mirror init: {_failure_reason(remote.returncode, remote.stderr)}")

    url = hosts.ssh_url(host, mirror)
    env = {
        **os.environ,
        "GIT_SSH_COMMAND": hosts.git_ssh_command(host),
        "GIT_TERMINAL_PROMPT": "0",
    }

    def push(refspecs: Sequence[str], *, prune: bool = False) -> None:
        # When syncing project refs, neither push should copy tags outside its refspecs.
        options = ["--no-follow-tags"] if batch.remote_refs else []
        if prune:
            options.append("--prune")
        result = subprocess.run(
            ["git", "push", "--quiet", "--no-verify", "--force", *options, url, *refspecs],
            cwd=batch.project,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=300,
            check=False,
        )
        if result.returncode:
            operation = "mirror refs push" if prune else "mirror push"
            raise RuntimeError(f"{operation}: {_failure_reason(result.returncode, result.stderr)}")

    ref = f"refs/helmraiser/runs/{batch.run_id}"
    push((f"{batch.head}:{ref}/head", f"{batch.base}:{ref}/base"))
    if batch.remote_refs:
        # Prune only project refs, never the run refs pushed above.
        push([f"{pattern}:{pattern}" for pattern in batch.remote_refs], prune=True)


def _short_reason(error: Exception, *, limit: int = 240) -> str:
    if isinstance(error, subprocess.TimeoutExpired):
        return f"host command timed out after {error.timeout:g} seconds"
    message = str(error).strip()
    return message.splitlines()[0][:limit] if message else "host operation failed"


def run_remote_batch(
    batch: StepBatch,
    config: Mapping[str, Any],
    data_dir: Path,
    on_event: _EVENT,
) -> list[VerifyResult | EvidenceResult] | None:
    """Run on the first available opted-in host, or return None to run locally."""
    from helmraiser.loop.runner import DEFAULT_SETUP_TIMEOUT

    def fallback(host_name: str | None, reason: str) -> None:
        on_event("host_fallback", {"host": host_name, "kind": batch.kind, "reason": reason})

    try:
        candidates = hosts.hosts_for_project(config, batch.project, batch.kind)
        if not candidates:
            return None
        reason = ineligible_reason(batch)
    except _HOST_ERRORS as exc:
        fallback(None, _short_reason(exc))
        return None
    if reason is not None:
        fallback(None, f"ineligible: {reason}")
        return None

    for host in candidates:
        try:
            slot = acquire_slot(host, data_dir)
        except OSError as exc:
            fallback(host.name, _short_reason(exc))
            return None
        if slot is not None:
            break
    else:
        fallback(None, "no free slot")
        return None

    results: list[VerifyResult | EvidenceResult] | None = None
    event: tuple[str, dict[str, Any]]
    try:
        with slot, _open_run_lock(host, data_dir, batch.run_id) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            started = time.monotonic()
            executable, commit = _host_executable(host)
            _push_mirror(host, batch)
            time_budget = (
                sum(step.timeout for step in batch.steps)
                + int(config.get("setup_timeout", DEFAULT_SETUP_TIMEOUT))
                + 300
            )
            payload, status, stderr = _run_batch_command(
                host, executable, batch.request(), time.monotonic() + time_budget
            )
            error = payload.get("error") if payload is not None else None
            if payload is not None and isinstance(error, str) and error.startswith("setup_failed"):
                if not isinstance(payload.get("setup"), dict):
                    raise ValueError("missing host setup failure details")
                event = ("host_setup_failed", {"host": host.name, "setup": payload["setup"]})
            else:
                if isinstance(error, str) and error.strip():
                    raise RuntimeError(error)
                if status:
                    raise RuntimeError(_failure_reason(status, stderr))
                if payload is None:
                    raise ValueError("missing host result")
                if payload.get("ok") is not True:
                    raise ValueError("host batch did not report success")
                timings = payload.get("timings")
                if not isinstance(timings, dict):
                    raise ValueError("host timings must be an object")
                results = _decode_results(batch, payload)
                _fetch_outputs(host, executable, batch, results)
                event = (
                    "host_batch",
                    {
                        "host": host.name,
                        "kind": batch.kind,
                        "log_prefix": batch.log_prefix,
                        "timings": timings,
                        "seconds": time.monotonic() - started,
                        "code_commit": commit,
                    },
                )
    except (*_HOST_ERRORS, tarfile.TarError, EOFError, zlib.error) as exc:
        fallback(host.name, _short_reason(exc))
        return None

    on_event(*event)
    return results


class _DropRefused(RuntimeError):
    """The host-exec drop command ran and reported failure."""


def _drop_on_host(host: hosts.Host, key: str, run_id: str) -> None:
    executable, _ = _host_executable(host)
    command = _host_exec_command(host, executable, "drop", key, run_id)
    result = hosts.run_remote(host, command, timeout=120)
    if result.returncode:
        reason = _failure_reason(result.returncode, result.stderr, limit=DROP_REASON_LIMIT)
        if result.returncode in (1, 2):
            raise _DropRefused(reason)
        raise RuntimeError(reason)


def _named_hosts(
    config: Mapping[str, Any],
    names: Collection[str],
    failed: Callable[[str, str], None],
) -> Iterable[hosts.Host]:
    """Resolve hosts lazily so unknown-host failures stay in cleanup order."""
    if not names:
        return

    try:
        registry = hosts.load_hosts(config)
    except _HOST_ERRORS as exc:
        for name in names:
            failed(name, f"load hosts: {_short_reason(exc)}")
        return

    for name in names:
        host = registry.get(name)
        if host is None:
            failed(name, "unknown host")
        else:
            yield host


def drop_remote_run(
    config: Mapping[str, Any],
    project: Path,
    run_id: str,
    host_names: Iterable[str],
    on_event: _EVENT,
) -> None:
    """Best-effort cleanup on the named hosts, even if the project opted out."""
    names = dict.fromkeys(host_names)
    if not names:
        return

    def failed(name: str, reason: str) -> None:
        on_event("host_drop_failed", {"host": name, "reason": reason})

    try:
        key = project_key(project)
    except _HOST_ERRORS as exc:
        for name in names:
            failed(name, _short_reason(exc))
        return

    for host in _named_hosts(config, names, failed):
        try:
            _drop_on_host(host, key, run_id)
        except _HOST_ERRORS as exc:
            failed(host.name, _short_reason(exc, limit=DROP_REASON_LIMIT))


def drop_ephemeral_remote_run(
    config: Mapping[str, Any],
    project: Path,
    data_dir: Path,
    run_id: str,
    candidates: Iterable[hosts.Host],
    on_event: _EVENT,
) -> None:
    """Drop a one-shot check on touched hosts and retire its successful markers."""
    for host in {host.name: host for host in candidates}.values():
        path = _run_lock_path(host, data_dir, run_id)
        drop_failed = False

        def forward(event: str, payload: dict[str, Any]) -> None:
            nonlocal drop_failed
            drop_failed |= event == "host_drop_failed"
            on_event(event, payload)

        try:
            try:
                lock = path.open("r+b")
            except FileNotFoundError:
                continue
            with lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                drop_remote_run(config, project, run_id, [host.name], forward)
                if not drop_failed:
                    path.unlink(missing_ok=True)
        except OSError as exc:
            on_event("host_drop_failed", {"host": host.name, "reason": _short_reason(exc)})


def _list_directories(host: hosts.Host, pattern: str, *, parents: bool = False) -> list[str]:
    """List basenames from a shell-quoted glob, optionally taking each match's parent."""
    parent = "entry=${entry%/*}; " if parents else ""
    script = (
        f'for entry in {pattern}; do [ -d "$entry" ] && [ ! -L "$entry" ] || continue; '
        + parent
        + r"""printf '%s\000' "${entry##*/}"; done"""
    )
    # POSIX sh leaves an unmatched glob literal instead of failing the listing (zsh NOMATCH).
    result = hosts.run_remote(host, shlex.join(["sh", "-c", script]), timeout=30)
    if result.returncode:
        raise RuntimeError(_failure_reason(result.returncode, result.stderr))
    return result.stdout.split("\0")[:-1]


def _prunable_keys(host: hosts.Host, ledger: Ledger, run_id: str) -> list[str]:
    """Called under the run lock: a retry may have started since the directory listing."""
    row = ledger.get_run(run_id)
    if row is not None:
        if row["status"] in LIVE_RUN_STATUSES | IDLE_RUN_STATUSES | {"queued"}:
            return []
        return [project_key(Path(row["project"]))]

    root = shlex.quote(str(host.root))
    keys = [
        key
        for key in _list_directories(host, f"{root}/worktrees/*/{run_id}", parents=True)
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*-[0-9a-f]{10}", key)
    ]
    # With no worktree, a key that no project can generate drops just the run dir.
    return keys or ["orphan"]


def _read_drop_attempts(path: Path) -> tuple[int, bool]:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 0, False
    if isinstance(state, dict):
        attempts, abandoned = state.get("attempts"), state.get("abandoned")
        if type(attempts) is int and attempts >= 0 and isinstance(abandoned, bool):
            return attempts, abandoned
    raise ValueError(f"invalid drop attempts file: {path}")


def _write_drop_attempts(path: Path, attempts: int, abandoned: bool) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, encoding="utf-8", delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump({"attempts": attempts, "abandoned": abandoned}, stream)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def prune_remote_runs(
    config: Mapping[str, Any],
    ledger: Ledger,
    host_names: Iterable[str],
    on_event: _EVENT,
) -> None:
    """Best-effort cleanup of finished and unknown runs on the named hosts.

    Another data dir may use the same host root, so an unknown run is pruned only when
    this data dir once dispatched it, which its lock file records."""
    data_dir = ledger.db_path.parent

    def failed(name: str, reason: str) -> None:
        on_event("host_drop_failed", {"host": name, "reason": reason})

    for host in _named_hosts(config, dict.fromkeys(host_names), failed):
        name = host.name
        root = shlex.quote(str(host.root))
        try:
            entries = _list_directories(host, f"{root}/runs/*")
        except _HOST_ERRORS as exc:
            failed(name, f"list runs: {_short_reason(exc)}")
            continue
        for entry in entries:
            try:
                run_id = resolve_run_id(entry)
            except ValueError:
                continue
            try:
                lock_path = _run_lock_path(host, data_dir, run_id)
                unknown = ledger.get_run(run_id) is None
                lock: BinaryIO
                if unknown:
                    # One-shot checks can retire the marker after the host listing.
                    try:
                        lock = lock_path.open("r+b")
                    except FileNotFoundError:
                        continue
                else:
                    lock = _open_run_lock(host, data_dir, run_id)
                with lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue  # Busy batch or another pruner; don't wait for it.
                    if unknown and not lock_path.exists():
                        continue  # The check removed it before we acquired the lock.
                    attempts_path = lock_path.with_name(f"drop-{run_id}.json")
                    attempts, abandoned = _read_drop_attempts(attempts_path)
                    if abandoned:
                        continue
                    keys = _prunable_keys(host, ledger, run_id)
                    if not keys:
                        continue

                    all_succeeded = True
                    last_refusal = None
                    for key in keys:
                        try:
                            _drop_on_host(host, key, run_id)
                        except _HOST_ERRORS as exc:
                            all_succeeded = False
                            detail = _short_reason(exc, limit=DROP_REASON_LIMIT)
                            reason = f"drop run {run_id}: {detail}"[:DROP_REASON_LIMIT]
                            failed(name, reason)
                            if isinstance(exc, _DropRefused):
                                last_refusal = reason
                    if last_refusal is not None:
                        attempts += 1  # Count once per pass, even if several keys were refused.
                        abandoned = attempts >= DROP_ATTEMPT_LIMIT
                        _write_drop_attempts(attempts_path, attempts, abandoned)
                        if abandoned:
                            on_event(
                                "host_drop_abandoned",
                                {
                                    "host": name,
                                    "run_id": run_id,
                                    "attempts": attempts,
                                    "reason": last_refusal,
                                },
                            )
                    elif all_succeeded:
                        attempts_path.unlink(missing_ok=True)
            except (*_HOST_ERRORS, sqlite3.Error) as exc:
                failed(name, f"prune run {run_id}: {_short_reason(exc)}")
