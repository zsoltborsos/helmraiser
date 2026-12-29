"""Local snapshots of review fixes that did not become the governed result."""

from __future__ import annotations

import stat
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict
from uuid import uuid4

from helmraiser.isolation.placeholders import PLACEHOLDER_NAMES

if TYPE_CHECKING:
    from helmraiser.ledger.db import Ledger

FIX_REF_NAMESPACE = "refs/helmraiser/fixes"
FIX_EVENTS = ("review_round_abandoned", "review_round_skipped")
INSPECT_FIX_HINT = (
    "inspect in the project: `git diff <reviewed commit> <ref>` "
    "(the snapshot message records the reviewed commit)"
)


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


class DiscardedFix(TypedDict):
    round: int | None
    reason: str
    failed_steps: list[str]
    ref: str | None
    commit: str | None
    save_error: str | None
    at: str


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def discarded_fixes(ledger: Ledger, run_id: str) -> list[DiscardedFix]:
    """The current review history, in ledger order, whether or not its refs still exist."""
    fixes: list[DiscardedFix] = []
    for event in ledger.events(run_id, types=("rework_requested", *FIX_EVENTS)):
        if event["source"] != "helmraiser":
            continue
        if event["type"] == "rework_requested":
            fixes.clear()
            continue
        payload = event["payload"]
        reason = _text(payload.get("reason")) or "unknown"
        details = payload if event["type"] == "review_round_abandoned" else {}
        number = details.get("round")
        steps = details.get("failed_steps")
        fixes.append(
            DiscardedFix(
                round=number if type(number) is int else None,
                reason=reason,
                failed_steps=(
                    [step for step in steps if isinstance(step, str)]
                    if isinstance(steps, list)
                    else []
                ),
                ref=_text(details.get("ref")),
                commit=_text(details.get("commit")),
                save_error=_text(details.get("save_error")),
                at=datetime.fromtimestamp(event["ts"], UTC).isoformat(),
            )
        )
    return fixes


def render_discarded_fixes(fixes: list[DiscardedFix]) -> list[str]:
    lines = []
    for fix in fixes:
        label = "skipped" if fix["round"] is None else f"round {fix['round']}"
        line = f"discarded fix: {label}, {fix['reason']}"
        if fix["failed_steps"]:
            line += f" (failed: {', '.join(fix['failed_steps'])})"
        if fix["save_error"]:
            line += f"; save failed: {fix['save_error']}"
        elif fix["ref"]:
            line += f"; kept at {fix['ref']}"
        lines.append(" ".join(line.split()))
    return lines
