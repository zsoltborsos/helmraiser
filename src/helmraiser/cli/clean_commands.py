"""Manual cleanup of run worktrees and discarded review fixes."""

from __future__ import annotations

import json
import time
from pathlib import Path

import typer

from helmraiser.cli import commands
from helmraiser.loop.cleanup import clean_discarded_fixes, clean_worktrees


def clean(
    project: Path | None = typer.Option(None, "--project", help="Only clean this project"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Report without removing worktrees or refs"
    ),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Remove clean, superseded or old failed/aborted worktrees and expired fix refs; keep branches."""
    try:
        config = commands.load_config()
    except ValueError as exc:
        commands._fail(str(exc), as_json=as_json, code=commands.EXIT_VALIDATION)
    ledger = commands._ledger(data_dir)
    now = time.time()
    if project is not None:
        project = project.expanduser()
    runs = clean_worktrees(ledger, config=config, project=project, dry_run=dry_run, now=now)
    fixes = clean_discarded_fixes(ledger, config=config, project=project, dry_run=dry_run, now=now)
    if as_json:
        typer.echo(json.dumps({"dry_run": dry_run, "runs": runs, "discarded_fixes": fixes}))
        return
    for row in runs:
        detail = f"; {row['detail']}" if row["detail"] else ""
        typer.echo(
            f"{row['action']} {row['project']} {row['run_id']} "
            f"({row['reason']}) {row['worktree_path']}{detail}"
        )
    for row in fixes:
        if row.get("detail"):
            typer.echo(f"kept {row['project']} discarded fix refs; {row['detail']}")
            continue
        subject = f"{row['project']} {row['run_id']}"
        for ref in row["refs"]:
            detail = f"; {ref['detail']}" if ref["detail"] else ""
            typer.echo(f"{ref['action']} {subject} {ref['ref']}{detail}")
    counts = {
        action: sum(r["action"] == action for r in runs)
        for action in ("removed", "would_remove", "kept")
    }
    typer.echo(
        f"{counts['removed']} removed, {counts['would_remove']} would remove, {counts['kept']} kept"
    )
