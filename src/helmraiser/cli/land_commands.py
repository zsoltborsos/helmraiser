"""Owner-facing command to land an approved pull-request run through CI."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

import typer

from helmraiser.cli import commands
from helmraiser.ledger.db import Ledger
from helmraiser.loop import landing
from helmraiser.task.loader import TaskLoadError
from helmraiser.task.model import TaskSpec


def land_event(result: landing.LandingResult) -> dict[str, str | None]:
    """The ``land`` event of a run whose PR is delivered: merged, or the step that stopped
    it and why. The run stays Landed either way, so this tells an open PR from a merged
    one. An attempt refused before approval changes nothing and is not recorded."""
    payload = result.payload
    if payload.get("landed"):
        return {"result": "merged", "step": None, "error": None}
    steps = payload.get("steps") or []
    step = steps[-1] if steps else {}
    return {
        "result": "blocked" if step.get("status") == "blocked" else "failed",
        "step": step.get("name"),
        "error": str(payload.get("error") or ""),
    }


def land(
    run: str = typer.Argument(..., help="Run id (or unique prefix)"),
    timeout: float = typer.Option(1800, "--timeout", help="CI deadline in seconds"),
    interval: float = typer.Option(
        10, "--interval", help="CI polling interval in seconds (0 allowed)"
    ),
    no_ci: bool = typer.Option(
        False, "--no-ci", help="Accept absent checks, never bypass existing checks"
    ),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Approve a PR run, wait for CI, and non-force push its head into its origin base."""

    def fail(message: str, *, as_json: bool = as_json, code: int = 2) -> NoReturn:
        typer.echo(
            json.dumps({"landed": False, "error": message, "steps": []})
            if as_json
            else f"Error: {message}"
        )
        raise typer.Exit(code)

    for name, value in (("timeout", timeout), ("interval", interval)):
        if not math.isfinite(value) or value < 0:
            fail(f"--{name} must be finite and nonnegative")
    config = commands.load_config()
    ledger = commands._ledger(data_dir)
    row = commands._find_run(ledger, run, as_json=as_json, failure=fail)
    row, task, pending = _eligible_run(ledger, row, config, as_json=as_json, failure=fail)
    result = _land_one(
        ledger,
        row,
        task,
        pending,
        data_dir,
        timeout=timeout,
        interval=interval,
        no_ci=no_ci,
        as_json=as_json,
    )
    _print_run_result(result, as_json=as_json)
    raise typer.Exit(result.exit_code)


def _eligible_run(
    ledger: Ledger,
    row: dict[str, Any],
    config: dict[str, Any],
    *,
    as_json: bool,
    failure: Callable[..., NoReturn],
) -> tuple[dict[str, Any], TaskSpec, dict[str, Any] | None]:
    run_id = str(row["run_id"])
    if row["delivery"] != "pr":
        failure(f"run {run_id} has delivery {row['delivery']}, not pr")
    pending = ledger.pending_approval(run_id)
    if row["status"] == "awaiting_approval":
        if pending is None or pending["kind"] != "merge":
            kind = pending["kind"] if pending else "none"
            failure(f"run {run_id} is awaiting_approval with pending approval {kind}, not merge")
        commands._refuse_pair_arm(ledger, run_id, as_json=as_json, failure=failure)
    elif row["status"] != "landed" or not row.get("pr_url"):
        failure(
            f"run {run_id} has status {row['status']}; requires awaiting_approval with merge approval or landed with pr_url"
        )
    try:
        row, task = commands._awaiting_run(
            ledger,
            run_id,
            config,
            as_json=as_json,
            statuses=("awaiting_approval", "landed"),
            failure=failure,
        )
    except TaskLoadError as exc:
        failure(str(exc))
    return row, task, pending


def _land_one(
    ledger: Ledger,
    row: dict[str, Any],
    task: TaskSpec,
    pending: dict[str, Any] | None,
    data_dir: Path | None,
    *,
    timeout: float,
    interval: float,
    no_ci: bool,
    as_json: bool,
) -> landing.LandingResult:
    run_id = str(row["run_id"])
    manager = commands.worktree_manager(task.project)
    manager.command_timeout = landing.COMMAND_TIMEOUT

    def approve() -> tuple[str | None, str]:
        return commands._approve_merge(
            ledger,
            row,
            task,
            pending,
            None,
            commands._data_dir(data_dir),
            manager=manager,
            push=landing.push_branch,
            deliver_pr=lambda base, branch, body: landing.open_pull_request(
                task.project, base=base, head=branch, title=task.title, body=body
            ),
            allow_stale_pr=True,
        )

    def progress(step: dict[str, str]) -> None:
        typer.echo(f"{step['name']}: {step['status']}: {step['detail']}")

    def on_integrated(info: dict[str, Any]) -> None:
        ledger.update_run(run_id, head_commit=info["head"], base_commit=info["base_commit"])
        try:
            manager.adopt_base(run_id, info["base_commit"])
        except RuntimeError:
            pass  # PR delivery normally removes the recoverable worktree state.
        ledger.append_event(
            run_id,
            "helmraiser",
            "rebased",
            {
                "base_branch": row["base_branch"],
                "base_commit": info["base_commit"],
                "previous": info["previous_base"],
                "head": info["head"],
                "previous_head": info["previous_head"],
                "by": "land",
            },
            stage="land",
        )

    result = landing.land_run(
        row,
        task.project,
        manager,
        approve,
        timeout=timeout,
        interval=interval,
        no_ci=no_ci,
        progress=None if as_json else progress,
        on_integrated=on_integrated,
    )
    if (ledger.get_run(run_id) or {}).get("status") == "landed":
        ledger.append_event(run_id, "helmraiser", "land", land_event(result))
    return result


def _print_run_result(result: landing.LandingResult, *, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(result.payload))
    elif result.exit_code == 0:
        typer.echo(f"{result.payload['pr_url']}\n{result.payload['head']}")
