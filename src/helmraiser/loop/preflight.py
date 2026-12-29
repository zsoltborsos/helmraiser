"""``helmraiser preflight``: run a project's commands the way verify would, before queueing.

Use the project's verify host when opted in, with local fallback. In a throwaway
worktree of the requested commit, run the project's ``setup`` under its own sandbox
settings, its ``[[services]]``, then each command under the verify sandbox settings
with the runner's own helpers. Known sandbox signatures in a command's output get
a one-line hint (``loop/hints.py``; a refused loopback port that a service provides gets
none). Services, worktree and run directory are always removed, also on an error or
Ctrl-C. Nothing is written to the ledger.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from threading import current_thread, main_thread
from types import FrameType
from typing import Any, Literal, cast

from helmraiser import hosts
from helmraiser.isolation.process import ProcessIsolation, tracked_denial_warnings, tracked_denials
from helmraiser.isolation.setup import prepare_setup
from helmraiser.ledger.rundir import RunDir
from helmraiser.loop.excerpt import DEFAULT_EXCERPT_CHARS, DEFAULT_EXCERPT_LINES
from helmraiser.loop.hints import SETUP_READONLY_HINT, sandbox_hints, setup_readonly_line
from helmraiser.loop.preflight_slot import PreflightBusy as PreflightBusy
from helmraiser.loop.preflight_slot import PreflightError as PreflightError
from helmraiser.loop.preflight_slot import _check_slot
from helmraiser.loop.remote_steps import (
    StepBatch,
    StepSetup,
    drop_ephemeral_remote_run,
    project_key,
    run_remote_batch,
)
from helmraiser.loop.services import RunningService, ServiceError, stop_services
from helmraiser.loop.shell import SANDBOX_SRT, run_shell, tail_lines
from helmraiser.loop.verify import VerifyResult, run_step
from helmraiser.pipeline.run_identity import resolve_run_id
from helmraiser.task.model import VerifyStep
from helmraiser.task.project import ProjectDefaults, load_project_defaults, worktree_manager

# Kept whole so the hints see every line; the report shows only the tail.
FULL_OUTPUT_LINES = 1_000_000


# Keep raw words so an escaped or partly quoted directory cannot look literal.
_SHELL_TOKENS = re.compile(
    r""";;[&]? | ;&
        | (?P<boundary>[\n;(]|&&)
        | (?P<skip>[ \t]+|\#[^\n]*)
        | [|&<>)]
        | (?P<word>(?:[^ \t\n;|&<>()'"`\\]+ | '[^']*' | "(?:[^"\\]|\\[\s\S])*"
                    | `(?:[^`\\]|\\[\s\S])*` | \\[\s\S])+)
    """,
    re.VERBOSE,
)


def _literal_cd_directories(command: str) -> set[PurePosixPath]:
    """Collect literal cd arguments without tracking the shell's working directory."""
    directories: set[PurePosixPath] = set()
    at_start, after_cd = True, False
    pos = 0
    while pos < len(command):
        token = _SHELL_TOKENS.match(command, pos)
        if token is None:  # Unterminated quote or escape; don't infer a directory.
            return set()
        pos = token.end()
        if token.lastgroup == "skip":
            continue
        word = token.group("word")
        directory = word if after_cd else None
        after_cd = at_start and word == "cd"
        at_start = token.lastgroup == "boundary"
        if directory is None:
            continue
        if directory[0] in "'\"":
            quote = directory[0]
            if not directory.endswith(quote) or quote in directory[1:-1]:
                continue
            directory = directory[1:-1]
        elif "'" in directory or '"' in directory:
            continue
        if not directory or directory.startswith("-") or any(c in directory for c in "$`~*?[]{}\\"):
            continue
        path = PurePosixPath(directory)
        if not path.is_absolute() and ".." not in path.parts:
            directories.add(path)
    return directories


def _is_missing_target_diagnostic(line: str, path: str, *, exact_target: bool) -> bool:
    """Whether ``line`` is a known diagnostic whose missing target is ``path``.

    Anchoring diagnostics avoids treating prose and assertion messages that quote a
    diagnostic (for example, ``AssertionError: Could not find ... in response``) as
    evidence that the task-created file itself is missing.
    """
    escaped = re.escape(path)
    pytest_end = r"\s*$" if exact_target else r"(?:\s|$)"
    diagnostic_patterns = (
        rf"^\s*(?:Error:\s*)?Could not find\s+(['\"]){escaped}\1(?:\s|$)",
        rf"^\s*ERROR:\s+file or directory not found:\s*(['\"]?){escaped}(?:::\S.*?)?\1{pytest_end}",
        rf"^\s*(?:Error:\s*)?Cannot find module\s+(['\"]){escaped}\1(?:\s|$)",
    )
    python_open = r"^\s*\S*python\S*:\s+can't open file"
    python_os_error = r"^\s*(?:FileNotFoundError|OSError):"
    if exact_target:
        errno = r"(?:\[Errno \d+\]\s+)?"
        python_patterns = (
            rf"{python_open}\s+(['\"]){escaped}\1:\s*{errno}No such file or directory\s*$",
            rf"{python_os_error}\s*{errno}No such file or directory:\s*(['\"]){escaped}\1(?:\s|$)",
        )
    else:
        # Keep the existing match for repo-relative names in absolute Python diagnostics.
        python_patterns = (
            rf"{python_open}[^\n]*{escaped}[^\n]*No such file or directory",
            rf"{python_os_error}[^\n]*No such file or directory[^\n]*{escaped}",
        )
    return any(
        re.search(pattern, line) is not None for pattern in diagnostic_patterns + python_patterns
    )


def _path_exists_at_head(repo: Path, path: str) -> bool:
    result = subprocess.run(
        ["git", "cat-file", "-e", f"HEAD:{path}"],
        cwd=repo,
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


def classify_preflight_step(
    repo: Path, result: dict[str, Any], candidate_files: tuple[str, ...]
) -> str:
    """Classify one preflight command, requiring same-line missing-target evidence."""
    if result.get("passed") or result.get("exit_code") == 0:
        return "fail" if result.get("red_on_base") else "green"
    if result.get("hints"):
        return "sandbox"
    if result.get("error") is not None:
        return "fail"
    if result.get("red_on_base"):
        if result.get("timed_out") or result.get("exit_code") is None:
            return "fail"
        marker = result.get("red_output")
        return (
            "expected red"
            if isinstance(marker, str) and marker and marker in str(result.get("output") or "")
            else "fail"
        )
    command = result.get("command")
    directories = _literal_cd_directories(command) if isinstance(command, str) else set()
    spellings: dict[str, set[str]] = {}
    for path in candidate_files:
        candidate = PurePosixPath(path)
        spellings[path] = {path} | {
            candidate.relative_to(directory).as_posix()
            for directory in directories
            if candidate != directory and candidate.is_relative_to(directory)
        }
    output = str(result.get("output") or "")
    for line in output.splitlines():
        for path, names in spellings.items():
            if any(
                _is_missing_target_diagnostic(line, name, exact_target=(name != path))
                for name in names
            ):
                if not _path_exists_at_head(repo, path):
                    return "expected red"
    return "fail"


def normalize_scout_preflight(
    repo: Path, payload: dict[str, Any], candidate_files: tuple[str, ...]
) -> dict[str, Any]:
    """Reduce internal preflight output to persistent scout-draft metadata."""
    steps = []
    for result in payload.get("commands") or []:
        classification = classify_preflight_step(repo, result, candidate_files)
        hints = result.get("hints") or []
        tail = str(result.get("tail") or "")
        if (
            classification == "fail"
            and result.get("red_on_base")
            and (result.get("passed") or result.get("exit_code") == 0)
        ):
            diagnostic = (
                "Step was declared red on base but passed on the unchanged code, "
                "so it cannot detect the change."
            )
            tail = f"{tail}\n{diagnostic}" if tail else diagnostic
        if (
            classification == "fail"
            and result.get("red_on_base")
            and not result.get("passed")
            and result.get("exit_code") not in (None, 0)
            and not result.get("timed_out")
            and result.get("error") is None
        ):
            diagnostic = (
                "Step was declared red on base but has no red_output."
                if not result.get("red_output")
                else "Step was declared red on base but the expected red_output text was not in the output."
            )
            tail = f"{tail}\n{diagnostic}" if tail else diagnostic
        steps.append(
            {
                "name": str(result.get("name") or result.get("command") or "command"),
                "exit_code": result.get("exit_code"),
                "seconds": float(result.get("seconds") or 0.0),
                "class": classification,
                "hint": str(hints[0]) if hints else None,
                "tail": tail,
            }
        )
    error = payload.get("error")
    counts = {
        classification: sum(step["class"] == classification for step in steps)
        for classification in ("fail", "sandbox")
    }
    if error and not steps:
        summary = "fail(1)"
    elif counts["fail"]:
        summary = f"fail({counts['fail']})"
    elif counts["sandbox"]:
        summary = f"sandbox({counts['sandbox']})"
    elif any(step["class"] == "expected red" for step in steps):
        summary = "expected red"
    else:
        summary = "green"
    return {"summary": summary, "error": str(error) if error else None, "steps": steps}


def failed_scout_preflight(error: str) -> dict[str, Any]:
    return {"summary": "fail(1)", "error": error, "steps": []}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)


def require_primary_checkout(
    repo: Path, *, command: Literal["preflight", "probe"] = "preflight"
) -> None:
    """Refuse a linked worktree: ``.helmraiser/project.toml`` is read from the primary checkout.

    A path that is not a repository passes; ``run_preflight_steps`` reports that.
    """
    dirs = _git(repo, "rev-parse", "--absolute-git-dir", "--git-common-dir")
    lines = dirs.stdout.splitlines()
    if dirs.returncode != 0 or len(lines) != 2:
        return
    if Path(lines[0]).resolve() == (repo / lines[1]).resolve():
        return
    listed = _git(repo, "worktree", "list", "--porcelain").stdout.splitlines()
    primary = next(
        (line[len("worktree ") :] for line in listed if line.startswith("worktree ")), None
    )
    if primary is None:
        primary = str((repo / lines[1]).resolve().parent)
    if command == "probe":
        raise PreflightError(
            f"{repo} is a linked worktree: probe requires the run's project to be the primary "
            f"checkout {primary}, where .helmraiser/project.toml is read"
        )
    raise PreflightError(
        f"{repo} is a linked worktree: preflight tries the primary checkout's HEAD and reads "
        f"its .helmraiser/project.toml, so run `helmraiser preflight {primary} --run <cmd>` instead"
    )


def _resolve_preflight_head(repo: Path, ref: str) -> str:
    head_result = _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if head_result.returncode != 0:
        detail = (head_result.stderr or head_result.stdout).strip()
        raise PreflightError(f"git rev-parse {ref} failed: {detail}")
    return head_result.stdout.strip()


def create_throwaway_worktree(
    repo: Path, purpose: str, run_id: str, ref: str = "HEAD"
) -> tuple[Path, str]:
    """Create a detached worktree at ``ref`` and return its path and commit."""
    head = _resolve_preflight_head(repo, ref)
    worktree = worktree_manager(repo).path_for(purpose, run_id)
    worktree.parent.mkdir(parents=True, exist_ok=True)
    added = _git(repo, "worktree", "add", "--detach", str(worktree), head)
    if added.returncode != 0:
        detail = (added.stderr or added.stdout).strip()
        raise PreflightError(f"worktree: {detail}")
    return worktree, head


def remove_throwaway_worktree(repo: Path, worktree: Path) -> str | None:
    """``git worktree remove --force``; else delete it and prune. The reason on failure."""
    if _git(repo, "worktree", "remove", "--force", str(worktree)).returncode == 0:
        return None
    shutil.rmtree(worktree, ignore_errors=True)
    _git(repo, "worktree", "prune")
    return None if not worktree.exists() else f"could not remove the worktree {worktree}"


@contextmanager
def interrupt_on_sigterm() -> Iterator[None]:
    """Let preflight and scout unwind on SIGTERM, then restore the caller's handler."""
    if current_thread() is not main_thread():
        yield  # Only the main thread can install signal handlers.
        return

    interrupted = False

    def interrupt(_signum: int, _frame: FrameType | None) -> None:
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, interrupt)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def run_preflight_steps(
    repo: Path,
    steps: Sequence[VerifyStep],
    *,
    config: dict[str, Any],
    data_dir: Path,
    tail: int = 40,
    progress: Callable[[str], None] = lambda _message: None,
    ref: str = "HEAD",
    task: str | None = None,
    wait: bool = True,
    on_wait: Callable[[dict[str, Any]], None] | None = None,
    on_admitted: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Run named verify ``steps`` in a throwaway worktree at ``ref``, as verify would."""
    top = _git(repo, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        raise PreflightError(f"{repo} is not a git repository")
    repo = Path(top.stdout.strip())
    try:
        defaults = load_project_defaults(repo)
    except ValueError as exc:
        raise PreflightError(str(exc)) from exc
    isolation = ProcessIsolation(config, data_dir=data_dir)
    isolation.set_project_deny_read(defaults.deny_read, repo)
    reason = isolation.check_available()
    if reason is not None:
        raise PreflightError(f"process isolation is unavailable: {reason}")
    with (
        interrupt_on_sigterm(),
        _check_slot(
            data_dir,
            repo,
            max_checks=config.get("max_preflight_checks", 2),
            task=task,
            wait=wait,
            on_wait=on_wait,
        ) as waited,
    ):
        if on_admitted is not None:
            on_admitted()
        payload = _run_preflight_in_slot(
            repo,
            steps,
            config=config,
            data_dir=data_dir,
            tail=tail,
            progress=progress,
            ref=ref,
            defaults=defaults,
            isolation=isolation,
        )
        payload["wait"] = waited
        return payload


def _preflight_batch(
    repo: Path,
    steps: Sequence[VerifyStep],
    head: str,
    rundir: RunDir,
    defaults: ProjectDefaults,
    isolation: ProcessIsolation,
    config: dict[str, Any],
) -> StepBatch:
    setup: StepSetup | None = None
    if defaults.setup:
        digest = hashlib.sha1(defaults.setup.encode()).hexdigest()[:12]
        setup = StepSetup(
            command=defaults.setup,
            key=f"{rundir.run_id}:{digest}",
            sandbox=defaults.setup_config.sandbox,
            write=defaults.setup_config.write,
            allowed_domains=defaults.setup_config.allowed_domains,
        )
    return StepBatch(
        run_id=rundir.run_id,
        project=repo,
        head=head,
        base=head,
        kind="verify",
        log_prefix="preflight",
        steps=tuple(steps),
        env=defaults.env,
        setup=setup,
        services=defaults.services,
        allowed_domains=isolation.allowed_domains,
        deny_read=isolation.configured_deny_read(),
        tail_lines=int(config.get("verify_tail_lines", 120)),
        excerpt_lines=int(config.get("verify_excerpt_lines", DEFAULT_EXCERPT_LINES)),
        excerpt_chars=int(config.get("verify_excerpt_chars", DEFAULT_EXCERPT_CHARS)),
        isolation_level="process",
        evidence_dir=rundir.path,
        logs_dir=rundir.path,
        remote_refs=defaults.remote_refs,
    )


def _command_payload(
    step: VerifyStep, result: VerifyResult, output: str, tail: int, hints: list[str]
) -> dict[str, Any]:
    return {
        "name": step.name,
        "command": step.run,
        "exit_code": result.exit_code,
        "passed": result.passed,
        "timed_out": result.timed_out,
        "error": result.error,
        **({"red_on_base": True} if step.red_on_base else {}),
        **({"red_output": step.red_output} if step.red_output is not None else {}),
        "seconds": result.seconds,
        "sandbox": result.sandbox,
        "output": output,
        "tail": tail_lines(output, tail),
        "hints": hints,
    }


def _remote_command_payload(step: VerifyStep, result: VerifyResult, tail: int) -> dict[str, Any]:
    try:
        output = Path(result.log).read_text(encoding="utf-8") if result.log else result.tail
    except (OSError, UnicodeError) as exc:
        raise PreflightError(f"could not read remote preflight log: {exc}") from exc
    return _command_payload(step, result, output, tail, result.hints)


def _run_preflight_in_slot(
    repo: Path,
    steps: Sequence[VerifyStep],
    *,
    config: dict[str, Any],
    data_dir: Path,
    tail: int,
    progress: Callable[[str], None],
    ref: str,
    defaults: ProjectDefaults,
    isolation: ProcessIsolation,
) -> dict[str, Any]:
    from helmraiser.loop.runner import (
        DEFAULT_SETUP_TIMEOUT,
        command_env,
        command_wrap,
        helmraiser_env,
        start_services,
        step_env,
    )

    run_id = resolve_run_id(None)
    configured_tmpdir = config.get("isolation", {}).get("tmpdir")
    temp_root = (
        Path(configured_tmpdir).expanduser() if configured_tmpdir else Path(tempfile.gettempdir())
    )
    rundir = RunDir(run_id, path=temp_root / f"helmraiser-preflight-{run_id}")
    worktree = worktree_manager(repo).path_for("preflight", run_id)
    warnings = tracked_denial_warnings(tracked_denials(repo, isolation.configured_deny_read()))
    payload: dict[str, Any] = {
        "repo": str(repo),
        "head": "",
        "run_id": run_id,
        "worktree": str(worktree),
        "setup": None,
        "services": [],
        "host": None,
        "commands": [],
        "warnings": warnings,
        "error": None,
        "ok": False,
    }

    def on_event(event: str, detail: dict[str, Any]) -> None:
        if event == "host_batch":
            payload["host"] = {
                "name": detail["host"],
                "seconds": detail["seconds"],
                "timings": detail["timings"],
            }
        elif event == "host_fallback":
            payload["host"] = {"name": None, "fallback": detail["reason"]}
        elif event == "host_setup_failed":
            payload["host"] = {"name": None, "fallback": "setup failed on the host"}
        elif event == "host_drop_failed":
            warnings.append(f"{detail['host']}: preflight cleanup failed ({detail['reason']})")

    candidates: list[hosts.Host] | None = []
    running: list[RunningService] = []
    local = worktree_created = False
    rundir_created = False
    try:
        try:
            temp_root.mkdir(parents=True, exist_ok=True)
            os.mkdir(rundir.path, 0o700)
        except OSError as exc:
            payload["error"] = f"could not create preflight temporary directory: {exc}"
            return payload
        rundir_created = True
        try:
            candidates = hosts.hosts_for_project(config, repo, "verify")
        except (OSError, RuntimeError, ValueError):
            candidates = None  # Let run_remote_batch report its configuration fallback.
        if candidates is None or candidates:
            try:
                head = _resolve_preflight_head(repo, ref)
            except PreflightError as exc:
                payload["error"] = str(exc)
                return payload
            batch = _preflight_batch(repo, steps, head, rundir, defaults, isolation, config)
            remote = run_remote_batch(batch, config, data_dir, on_event)
            if remote is not None:
                results = cast(list[VerifyResult], remote)  # Decoded as verify for this batch.
                if len(results) != len(steps):
                    raise PreflightError("remote preflight returned the wrong number of results")
                host = next(h for h in (candidates or ()) if h.name == payload["host"]["name"])
                payload["worktree"] = str(host.root / "worktrees" / project_key(repo) / run_id)
                payload["head"] = head
                payload["commands"] = [
                    _remote_command_payload(step, result, tail)
                    for step, result in zip(steps, results, strict=True)
                ]
                payload["ok"] = all(result.passed for result in results)
                return payload

        local = True
        try:
            worktree, head = create_throwaway_worktree(repo, "preflight", run_id, ref)
        except PreflightError as exc:
            payload["error"] = str(exc)
            return payload
        payload["worktree"] = str(worktree)
        payload["head"] = head
        worktree_created = True
        rundir.evidence.mkdir(parents=True, exist_ok=True)
        helmraiser = helmraiser_env(run_id, worktree, rundir.evidence, head)
        env = command_env(helmraiser, defaults.env)
        if defaults.setup:
            progress(f"setup: {defaults.setup}")
            setup_timeout = int(config.get("setup_timeout", DEFAULT_SETUP_TIMEOUT))
            setup_sandbox = "host" if defaults.setup_config.sandbox == "host" else "srt"
            if setup_sandbox == "srt":
                setup_env, write, cache = prepare_setup(repo, data_dir, defaults.setup_config, env)

                def wrap_setup(argv: list[str]) -> list[str]:
                    return isolation.wrap_setup(
                        argv,
                        worktree,
                        rundir.path,
                        write,
                        defaults.setup_config.allowed_domains,
                        setup_cache=cache,
                    )

                res = run_shell(defaults.setup, worktree, setup_timeout, setup_env, wrap_setup)
            else:
                res = run_shell(defaults.setup, worktree, setup_timeout, env)
            output = res.output
            if res.timed_out:
                output += f"\n[helmraiser] setup timed out after {setup_timeout}s"
            payload["setup"] = {
                "run": defaults.setup,
                "ok": res.exit_code == 0,
                "exit_code": res.exit_code,
                "seconds": res.seconds,
                "tail": tail_lines(output, tail),
                "sandbox": setup_sandbox,
            }
            if res.exit_code != 0:
                if (
                    setup_sandbox == "srt"
                    and not res.timed_out
                    and setup_readonly_line(res.output) is not None
                ):
                    payload["setup"]["hints"] = [SETUP_READONLY_HINT]
                payload["error"] = "setup: " + (
                    "timed out" if res.timed_out else f"exit {res.exit_code}"
                )
                return payload
        if defaults.services:
            progress("services: " + ", ".join(spec.name for spec in defaults.services))
            try:
                start_services(run_id, defaults.services, helmraiser, lambda *_: None, running)
            except ServiceError as exc:
                payload["error"] = str(exc)
                return payload
            finally:
                payload["services"] = [service.as_dict() for service in running]
        wrap = command_wrap(isolation, worktree, rundir.path, "verify", running)
        verify_env = step_env(env, running)
        for step in steps:
            progress(f"$ {step.run}")
            result = run_step(step, worktree, run_id, FULL_OUTPUT_LINES, verify_env, wrap)
            hints = sandbox_hints(
                result.tail,
                [s.host_port for s in running],
                sandboxed=result.sandbox == SANDBOX_SRT,
            )
            payload["commands"].append(_command_payload(step, result, result.tail, tail, hints))
        payload["ok"] = all(item["passed"] for item in payload["commands"])
        return payload
    finally:
        try:
            try:
                if local and defaults.services:
                    try:
                        _removed, error = stop_services(run_id)
                    except Exception as exc:  # cleanup must not mask the result
                        error = f"{type(exc).__name__}: {exc}"
                    if error is not None:
                        warnings.append(
                            f"services: cleanup failed ({error}); `helmraiser work` removes them later"
                        )
                if local and (worktree_created or worktree.exists()):
                    error = remove_throwaway_worktree(repo, worktree)
                    if error is not None:
                        warnings.append(error)
            finally:
                drop_ephemeral_remote_run(
                    config, repo, data_dir, run_id, candidates or (), on_event
                )
        finally:
            if rundir_created:
                shutil.rmtree(rundir.path, ignore_errors=True)


def command_steps(commands: Sequence[str], timeout: int) -> list[VerifyStep]:
    return [VerifyStep(f"command-{n}", command, timeout) for n, command in enumerate(commands, 1)]


def public_command_result(result: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in result.items() if key not in ("name", "output")}


def run_preflight(
    repo: Path,
    commands: list[str],
    *,
    config: dict[str, Any],
    data_dir: Path,
    timeout: int = 600,
    tail: int = 40,
    progress: Callable[[str], None] = lambda _message: None,
    task: str | None = None,
    wait: bool = True,
    on_wait: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run ``helmraiser preflight``'s command strings as numbered verify steps."""
    require_primary_checkout(repo)
    payload = run_preflight_steps(
        repo,
        command_steps(commands, timeout),
        config=config,
        data_dir=data_dir,
        tail=tail,
        progress=progress,
        task=task,
        wait=wait,
        on_wait=on_wait,
    )
    payload["commands"] = [public_command_result(result) for result in payload["commands"]]
    return payload
