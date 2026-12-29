"""Compare preflight checks on a governed run's recorded base and head."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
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


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, check=False)


def _resolve_commits(repo: Path, row: dict[str, Any]) -> tuple[str, str]:
    try:
        top = _git(repo, "rev-parse", "--show-toplevel")
    except OSError as exc:
        raise ProbeValidationError(f"project {repo}: {exc}") from exc
    if top.returncode or Path(os.fsdecode(top.stdout.removesuffix(b"\n"))) != repo.resolve():
        raise ProbeValidationError(f"project {repo} is not a Git checkout root")

    def resolve(side: str) -> str:
        recorded = row.get(f"{side}_commit")
        if not recorded:
            raise ProbeValidationError(f"run {row['run_id']} has no recorded {side} commit")
        result = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{recorded}^{{commit}}")
        if result.returncode:
            detail = result.stderr.decode(errors="replace").strip()
            raise ProbeValidationError(
                f"{side} commit {recorded} is unavailable in {repo}: {detail}"
            )
        return result.stdout.decode("ascii").strip()

    return resolve("base"), resolve("head")


def _probe_side(
    repo: Path,
    steps: Sequence[VerifyStep],
    *,
    recorded: str,
    ref: str,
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
    steps = command_steps(commands, timeout)

    def check(side: str, ref: str) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        return _probe_side(
            repo,
            steps,
            recorded=row[f"{side}_commit"],
            ref=ref,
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
        "files": [],
        "base": base,
        "head": head,
        "commands": comparisons,
        "warnings": list(warnings),
        "ok": base["error"] is None
        and head["error"] is None
        and all(command["result"] != "unknown" for command in comparisons),
    }
