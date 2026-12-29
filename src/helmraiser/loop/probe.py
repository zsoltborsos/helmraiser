"""Compare preflight checks on a governed run's recorded base and head."""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from helmraiser.loop.preflight import (
    PreflightError,
    command_steps,
    public_command_result,
    run_preflight_steps,
)
from helmraiser.task.model import VerifyStep


class ProbeValidationError(Exception):
    """The requested run or files cannot be probed."""


class _GitError(Exception):
    """Git plumbing failed."""


def _git(
    repo: Path, *args: str, env: dict[str, str] | None = None, data: bytes | None = None
) -> bytes:
    result: subprocess.CompletedProcess[bytes] = subprocess.run(
        ["git", *args], cwd=repo, env=env, input=data, capture_output=True, check=False
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).decode(errors="replace").strip()
        raise _GitError(detail or f"git exited {result.returncode}")
    return result.stdout


def _resolve_commits(repo: Path, row: dict[str, Any]) -> tuple[str, str]:
    try:
        top = _git(repo, "rev-parse", "--show-toplevel")
    except (_GitError, OSError) as exc:
        raise ProbeValidationError(f"project {repo} is not a Git checkout root: {exc}") from exc
    if Path(os.fsdecode(top.removesuffix(b"\n"))) != repo.resolve():
        raise ProbeValidationError(f"project {repo} is not a Git checkout root")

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

    return resolve("base"), resolve("head")


_REGULAR_MODES = ("100644", "100755")


@dataclass(frozen=True)
class _OverlayFile:
    path: str
    data: bytes
    mode: str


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


def _prepare_files(repo: Path, base: str, head: str, files: Sequence[str]) -> list[_OverlayFile]:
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
                data = _read_local_file(source)
        except (_GitError, OSError) as exc:
            raise ProbeValidationError(f"could not read --file {name!r}: {exc}") from exc
        mode = next((mode for mode in (head_mode, base_mode) if mode in _REGULAR_MODES), "100644")
        prepared.append(_OverlayFile(name, data, mode))
    return prepared


def _overlay_commit(repo: Path, ref: str, files: Sequence[_OverlayFile]) -> str:
    with tempfile.TemporaryDirectory(prefix="helmraiser-probe-index-") as temp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temp) / "index")}

        def git(*args: str, data: bytes | None = None) -> bytes:
            return _git(
                repo,
                "-c",
                "core.splitIndex=false",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=/dev/null",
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


def _probe_side(
    repo: Path,
    steps: Sequence[VerifyStep],
    *,
    recorded: str,
    ref: str,
    files: Sequence[_OverlayFile],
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
        "error": None,
        "warnings": [],
    }
    try:
        if files:
            try:
                ref = _overlay_commit(repo, ref, files)
            except (_GitError, OSError) as exc:
                raise PreflightError(f"could not build file overlay: {exc}") from exc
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
    except (PreflightError, OSError) as exc:
        side["error"] = str(exc)
        return side, {}
    side.update({key: payload[key] for key in side if key != "commit"})
    return side, {result["name"]: result for result in payload["commands"]}


def _compare(base: dict[str, Any] | None, head: dict[str, Any] | None) -> str:
    for result in (base, head):
        if (
            result is None
            or result["timed_out"]
            or result["error"] is not None
            or result["exit_code"] is None
        ):
            return "unknown"
    assert base is not None and head is not None
    if base["passed"]:
        return "passes" if head["passed"] else "regression"
    return "fixed" if head["passed"] else "fails_on_both"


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
) -> dict[str, Any]:
    """Run independent preflight checks, base first, and compare the numbered steps."""
    base_ref, head_ref = _resolve_commits(repo, row)
    prepared = _prepare_files(repo, base_ref, head_ref, files)
    steps = command_steps(commands, timeout)

    def check(side: str, ref: str) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        return _probe_side(
            repo,
            steps,
            recorded=row[f"{side}_commit"],
            ref=ref,
            files=prepared,
            config=config,
            data_dir=data_dir,
            tail=tail,
            task=row["task_id"],
            wait=wait,
            progress=lambda message: progress(f"{side}: {message}"),
            on_wait=on_wait,
        )

    base, base_results = check("base", base_ref)
    head, head_results = check("head", head_ref)
    comparisons = []
    for step in steps:
        left, right = base_results.get(step.name), head_results.get(step.name)
        comparisons.append(
            {
                "command": step.run,
                "result": _compare(left, right),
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
        "warnings": list(warnings),
        "ok": base["error"] is None
        and head["error"] is None
        and all(command["result"] != "unknown" for command in comparisons),
    }
