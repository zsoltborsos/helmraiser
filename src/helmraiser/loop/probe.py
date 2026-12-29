"""Compare preflight checks on a governed run's recorded base and head."""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Any

from helmraiser.loop.discarded_fixes import FIX_GIT_NO_HOOKS
from helmraiser.loop.preflight import (
    PreflightError,
    command_steps,
    public_command_result,
    require_primary_checkout,
    run_preflight_steps,
)
from helmraiser.task.model import VerifyStep


class ProbeValidationError(Exception):
    """The requested run or files cannot be probed."""


class _GitError(Exception):
    """Git plumbing failed."""

    def __init__(self, message: str, returncode: int | None = None):
        super().__init__(message)
        self.returncode = returncode


class ProbeOutcome(StrEnum):
    PASSES = "passes"
    REGRESSION = "regression"
    FIXED = "fixed"
    FAILS_ON_BOTH = "fails_on_both"
    UNKNOWN = "unknown"


def _git(
    repo: Path, *args: str, env: dict[str, str] | None = None, data: bytes | None = None
) -> bytes:
    result: subprocess.CompletedProcess[bytes] = subprocess.run(
        ["git", *args], cwd=repo, env=env, input=data, capture_output=True, check=False
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).decode(errors="replace").strip()
        raise _GitError(detail or f"git exited {result.returncode}", result.returncode)
    return result.stdout


def _resolve_commits(repo: Path, row: dict[str, Any]) -> tuple[str, str]:
    try:
        top = _git(repo, "rev-parse", "--show-toplevel")
    except (_GitError, OSError) as exc:
        raise ProbeValidationError(f"project {repo} is not a Git checkout root: {exc}") from exc
    if Path(os.fsdecode(top.removesuffix(b"\n"))) != repo.resolve():
        raise ProbeValidationError(f"project {repo} is not a Git checkout root")
    try:
        require_primary_checkout(repo, command="probe")
    except PreflightError as exc:
        raise ProbeValidationError(str(exc)) from exc

    def resolve(side: str) -> str:
        recorded = row.get(f"{side}_commit")
        if not recorded:
            raise ProbeValidationError(f"run {row['run_id']} has no recorded {side} commit")
        try:
            sha = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{recorded}^{{commit}}")
        except (_GitError, OSError) as exc:
            raise ProbeValidationError(
                f"{side} commit {recorded} is unavailable in {repo}: {exc}"
            ) from exc
        return sha.decode("ascii").strip()

    base, head = resolve("base"), resolve("head")
    try:
        _git(repo, "merge-base", "--is-ancestor", base, head)
    except _GitError as exc:
        if exc.returncode == 1:
            raise ProbeValidationError(
                f"base commit {base} is not an ancestor of head {head}; "
                "the run is being reworked or its base has moved"
            ) from exc
        raise ProbeValidationError(f"could not check base/head ancestry: {exc}") from exc
    return base, head


def _other_landed_heads(
    repo: Path, base: str, head: str, landed_heads: Collection[str]
) -> list[str]:
    if not landed_heads:
        return []
    try:
        between = _git(repo, "rev-list", f"{base}..{head}").decode("ascii").splitlines()
    except (_GitError, OSError) as exc:
        raise ProbeValidationError(f"could not read base..head history: {exc}") from exc
    return sorted(sha for sha in set(between).intersection(landed_heads) if sha != head)


_REGULAR_MODES = ("100644", "100755")


@dataclass(frozen=True)
class _OverlayFile:
    path: str
    data: bytes
    mode: str
    local: bool


def _tree_entry(repo: Path, ref: str, path: str) -> tuple[str, str]:
    output = _git(repo, "--literal-pathspecs", "ls-tree", "-z", "--full-tree", ref, "--", path)
    wanted = os.fsencode(path)
    for entry in output.split(b"\0"):
        metadata, _, name = entry.partition(b"\t")
        if name == wanted:
            mode, _, oid = metadata.decode("ascii").split()
            return mode, oid
    return "", ""


def _read_local_file(source: str) -> bytes:
    path = os.path.expanduser(source)

    def no_follow(name: str, flags: int) -> int:
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    try:
        if not stat.S_ISREG(os.stat(path, follow_symlinks=False).st_mode):
            raise ValueError("not a regular file")
        with open(path, "rb", opener=no_follow) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("not a regular file")
            return stream.read()
    except (OSError, ValueError) as exc:
        raise ProbeValidationError(
            f"--file source {source!r} is not a readable regular file: {exc}"
        ) from exc


def _require_unfiltered(
    repo: Path, side: str, ref: str, name: str, *, env: dict[str, str] | None = None
) -> None:
    attr = _git(repo, "check-attr", "-z", f"--source={ref}", "filter", "--", name, env=env)
    if attr.split(b"\0")[2] not in (b"unspecified", b"unset"):
        raise ProbeValidationError(
            f"--file destination {name!r} has a Git filter on {side}; "
            "checkout may change the supplied file"
        )


def _prepare_files(repo: Path, base: str, head: str, files: Sequence[str]) -> list[_OverlayFile]:
    if not files:
        return []
    try:
        sparse = _git(
            repo, "config", "--type=bool", "--default=false", "--get", "core.sparseCheckout"
        )
    except (_GitError, OSError) as exc:
        raise ProbeValidationError(f"could not check sparse checkout for --file: {exc}") from exc
    if sparse.strip() == b"true":
        raise ProbeValidationError(
            "--file is not supported with sparse checkout; added files may be omitted"
        )

    sources: dict[PurePosixPath, str | None] = {}
    for raw in files:
        destination, equals, local = raw.partition("=")
        path = PurePosixPath(destination)
        if (
            not path.parts
            or path.is_absolute()
            or destination.endswith("/")
            or "\0" in destination
            or any(part.lower() in ("..", ".git") for part in path.parts)
        ):
            raise ProbeValidationError(f"invalid --file destination {destination!r}")
        if path in sources:
            raise ProbeValidationError(f"duplicate --file destination {str(path)!r}")
        sources[path] = local if equals else None

    prepared = []
    for path, source in sources.items():
        name = path.as_posix()
        try:
            for parent in path.parents:
                if parent == PurePosixPath("."):
                    break
                if parent in sources:
                    raise ProbeValidationError(
                        f"overlapping --file destinations {str(parent)!r} and {name!r}"
                    )
                for side, ref in (("base", base), ("head", head)):
                    mode, _ = _tree_entry(repo, ref, str(parent))
                    if mode not in ("", "040000"):
                        raise ProbeValidationError(
                            f"--file destination {name!r} is below non-directory {str(parent)!r} on {side}"
                        )
            base_mode, _ = _tree_entry(repo, base, name)
            head_mode, oid = _tree_entry(repo, head, name)
            for side, mode in (("base", base_mode), ("head", head_mode)):
                if mode == "040000":
                    raise ProbeValidationError(
                        f"--file destination {name!r} is a directory on {side}"
                    )
            if source is None:
                if head_mode not in _REGULAR_MODES:
                    raise ProbeValidationError(f"--file {name!r} is not a regular file on head")
                data = _git(repo, "cat-file", "blob", oid)
            else:
                for side, ref in (("base", base), ("head", head)):
                    _require_unfiltered(repo, side, ref, name)
                data = _read_local_file(source)
        except (_GitError, OSError) as exc:
            raise ProbeValidationError(f"could not read --file {name!r}: {exc}") from exc
        mode = next((mode for mode in (head_mode, base_mode) if mode in _REGULAR_MODES), "100644")
        prepared.append(_OverlayFile(name, data, mode, local=source is not None))
    return prepared


def _overlay_commit(repo: Path, side: str, ref: str, files: Sequence[_OverlayFile]) -> str:
    with tempfile.TemporaryDirectory(prefix="helmraiser-probe-index-") as temp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temp) / "index")}

        def git(*args: str, data: bytes | None = None) -> bytes:
            return _git(
                repo,
                "-c",
                "core.splitIndex=false",
                "-c",
                "core.fsmonitor=false",
                *FIX_GIT_NO_HOOKS,
                *args,
                env=env,
                data=data,
            )

        git("read-tree", ref)
        for file in files:
            oid = (
                git("hash-object", "-w", "--no-filters", "--stdin", data=file.data)
                .decode("ascii")
                .strip()
            )
            git("update-index", "--add", "--cacheinfo", f"{file.mode},{oid},{file.path}")
        tree = git("write-tree").decode("ascii").strip()
        for file in files:
            if not file.local:
                continue
            try:
                # The overlay itself may supply .gitattributes. Never run an external filter.
                _require_unfiltered(repo, side, tree, file.path, env=env)
                checkout = git(
                    f"--attr-source={tree}", "cat-file", "--filters", f"{tree}:{file.path}"
                )
            except (_GitError, OSError) as exc:
                raise ProbeValidationError(
                    f"could not check checkout bytes for --file {file.path!r} on {side}: {exc}"
                ) from exc
            if checkout != file.data:
                raise ProbeValidationError(f"checkout would change --file {file.path!r} on {side}")
        env.update(
            GIT_AUTHOR_NAME="Helmraiser",
            GIT_AUTHOR_EMAIL="helmraiser@localhost",
            GIT_COMMITTER_NAME="Helmraiser",
            GIT_COMMITTER_EMAIL="helmraiser@localhost",
        )
        return (
            git(
                "-c",
                "commit.gpgSign=false",
                "commit-tree",
                tree,
                "-p",
                ref,
                "--no-gpg-sign",
                "-m",
                "Helmraiser probe files",
            )
            .decode("ascii")
            .strip()
        )


def _prepare_ref(
    repo: Path, side: str, ref: str, files: Sequence[_OverlayFile]
) -> tuple[str, str | None]:
    if not files:
        return ref, None
    try:
        return _overlay_commit(repo, side, ref, files), None
    except (_GitError, OSError) as exc:
        return ref, f"could not build file overlay: {exc}"


def _probe_side(
    repo: Path,
    steps: Sequence[VerifyStep],
    *,
    recorded: str,
    ref: str,
    overlay_error: str | None,
    config: dict[str, Any],
    data_dir: Path,
    tail: int,
    task: str,
    wait: bool,
    progress: Callable[[str], None],
    on_wait: Callable[[dict[str, Any]], None] | None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    side: dict[str, Any] = {
        "commit": recorded,
        "setup": None,
        "services": [],
        "host": None,
        "error": overlay_error,
        "warnings": [],
    }
    if overlay_error is not None:
        return side, {}
    try:
        payload = run_preflight_steps(
            repo,
            steps,
            config=config,
            data_dir=data_dir,
            tail=tail,
            progress=progress,
            ref=ref,
            task=task,
            wait=wait,
            on_wait=on_wait,
        )
    except (PreflightError, OSError, RuntimeError) as exc:
        side["error"] = str(exc)
        return side, {}
    side.update({key: payload[key] for key in side if key != "commit"})
    return side, {result["name"]: result for result in payload["commands"]}


def incomplete_reason(result: dict[str, Any] | None) -> str | None:
    if result is None:
        return "not run"
    if result["timed_out"]:
        return "timed out"
    if result["error"] is not None or result["exit_code"] is None:
        return "could not start"
    return None


def _compare(base: dict[str, Any] | None, head: dict[str, Any] | None) -> ProbeOutcome:
    if incomplete_reason(base) or incomplete_reason(head):
        return ProbeOutcome.UNKNOWN
    assert base is not None and head is not None
    if base["passed"]:
        return ProbeOutcome.PASSES if head["passed"] else ProbeOutcome.REGRESSION
    return ProbeOutcome.FIXED if head["passed"] else ProbeOutcome.FAILS_ON_BOTH


def run_probe(
    repo: Path,
    row: dict[str, Any],
    commands: Sequence[str],
    *,
    files: Sequence[str] = (),
    config: dict[str, Any],
    data_dir: Path,
    timeout: int = 600,
    tail: int = 40,
    wait: bool = True,
    progress: Callable[[str], None] = lambda _message: None,
    on_wait: Callable[[dict[str, Any]], None] | None = None,
    warnings: Sequence[str] = (),
    landed_heads: Collection[str] = (),
) -> dict[str, Any]:
    """Run independent preflight checks, base first, and compare the numbered steps."""
    base_ref, head_ref = _resolve_commits(repo, row)
    notices = list(warnings)
    if other_heads := _other_landed_heads(repo, base_ref, head_ref, landed_heads):
        shas = ", ".join(sha[:12] for sha in other_heads)
        notices.append(
            f"Base..head includes other landed work ({shas}); differences may come from that work."
        )
    prepared = _prepare_files(repo, base_ref, head_ref, files)
    # Validate both overlay trees before either check can create a worktree.
    base_ref, base_error = _prepare_ref(repo, "base", base_ref, prepared)
    head_ref, head_error = _prepare_ref(repo, "head", head_ref, prepared)
    steps = command_steps(commands, timeout)

    def check(
        side: str, ref: str, overlay_error: str | None
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        return _probe_side(
            repo,
            steps,
            recorded=row[f"{side}_commit"],
            ref=ref,
            overlay_error=overlay_error,
            config=config,
            data_dir=data_dir,
            tail=tail,
            task=row["task_id"],
            wait=wait,
            progress=lambda message: progress(f"{side}: {message}"),
            on_wait=on_wait,
        )

    base, base_results = check("base", base_ref, base_error)
    head, head_results = check("head", head_ref, head_error)
    base_host = (base["host"] or {}).get("name")
    head_host = (head["host"] or {}).get("name")
    # A fallback names its placement even when setup stopped before the commands.
    different_hosts = base_host != head_host and all(
        side["host"] is not None or side["setup"] is not None or side["services"] or results
        for side, results in ((base, base_results), (head, head_results))
    )
    if different_hosts:
        notices.append(
            "Cannot compare checks run in different places: "
            f"base ran on {base_host or 'the local machine'}; "
            f"head ran on {head_host or 'the local machine'}."
        )
    comparisons = []
    for step in steps:
        left, right = base_results.get(step.name), head_results.get(step.name)
        comparisons.append(
            {
                "command": step.run,
                "result": ProbeOutcome.UNKNOWN if different_hosts else _compare(left, right),
                "base": public_command_result(left) if left is not None else None,
                "head": public_command_result(right) if right is not None else None,
            }
        )
    return {
        "run_id": row["run_id"],
        "task_id": row["task_id"],
        "project": row["project"],
        "files": [file.path for file in prepared],
        "base": base,
        "head": head,
        "commands": comparisons,
        "warnings": notices,
        "ok": base["error"] is None
        and head["error"] is None
        and all(command["result"] != ProbeOutcome.UNKNOWN for command in comparisons),
    }
