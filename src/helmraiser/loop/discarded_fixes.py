"""Local snapshots of review fixes that did not become the governed result."""

from __future__ import annotations

import stat
import subprocess
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from helmraiser.isolation.placeholders import PLACEHOLDER_NAMES

FIX_REF_NAMESPACE = "refs/helmraiser/fixes"


class FixSaveError(Exception):
    """A save diagnostic safe to include in the ledger (no raw command output)."""


def save_discarded_fix(
    git: Callable[..., subprocess.CompletedProcess[str]],
    worktree: Path,
    run_id: str,
    round_number: int,
    reviewed_commit: str,
) -> tuple[str | None, str | None]:
    """Snapshot onto the current tip, using the index the caller is about to reset."""

    def checked(operation: str, *args: str, config: tuple[str, ...] = ()) -> str:
        try:
            result = git("-c", "core.hooksPath=/dev/null", *config, operation, *args)
        except subprocess.TimeoutExpired as exc:
            raise FixSaveError(f"git {operation} timed out") from exc
        except OSError as exc:
            raise FixSaveError(f"git {operation} failed ({type(exc).__name__})") from exc
        if result.returncode != 0:
            raise FixSaveError(f"git {operation} exited with status {result.returncode}")
        return result.stdout.strip()

    head = checked("rev-parse", "HEAD")
    indexed = checked(
        "ls-files", "--cached", "-z", "--", *(f":(top,literal){name}" for name in PLACEHOLDER_NAMES)
    ).split("\0")
    exclude = []
    for name in PLACEHOLDER_NAMES:
        if any(path == name or path.startswith(name + "/") for path in indexed):
            continue
        try:
            info = (worktree / name).lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise FixSaveError(f"cannot check sandbox placeholders ({type(exc).__name__})") from exc
        if stat.S_ISREG(info.st_mode) and info.st_size == 0:
            exclude.append(f":(top,exclude,literal){name}")
    checked("add", "-A", "--", ".", *exclude)
    tree = checked("write-tree")
    if head == reviewed_commit and tree == checked("rev-parse", "HEAD^{tree}"):
        return None, None
    commit = checked(
        "commit-tree",
        tree,
        "-p",
        head,
        "-m",
        f"Helmraiser: discarded review fix (round {round_number})\n\n"
        f"Reviewed-commit: {reviewed_commit}",
        config=(
            "-c",
            "commit.gpgSign=false",
            "-c",
            "user.name=Helmraiser",
            "-c",
            "user.email=helmraiser@localhost",
        ),
    )
    ref = f"{FIX_REF_NAMESPACE}/{run_id}/round-{round_number}-{uuid4().hex}"
    checked("update-ref", "--no-deref", ref, commit, "")
    return ref, commit
