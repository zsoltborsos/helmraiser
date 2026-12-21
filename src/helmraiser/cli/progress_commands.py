"""Read-only per-project progress command."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

import typer

from helmraiser.cli import commands


def progress(
    repo: Path = typer.Argument(..., help="Path to the project repository"),
    since: str = typer.Option("24h", "--since", help="Window: 24h, 7d or 30d"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    as_html: bool = typer.Option(False, "--html", help="Self-contained HTML output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Show what moved one project in a window, labelled by source."""
    if as_html and as_json:
        raise typer.BadParameter("Use either --html or --json, not both.")

    from helmraiser.loop.progress import ProgressProjectError, build_progress, render_progress
    from helmraiser.loop.report import parse_since

    now = time.time()
    try:
        # The cutoff must also fit in a UTC ISO timestamp for the report.
        datetime.fromtimestamp(now - parse_since(since), UTC)
    except (ValueError, OverflowError, OSError) as exc:
        commands._fail(str(exc), as_json=as_json, code=commands.EXIT_VALIDATION)
    try:
        with commands._ledger(data_dir, read_only=True) as ledger:
            data = build_progress(ledger, repo, since=since, now=now)
    except ProgressProjectError as exc:
        commands._fail(str(exc), as_json=as_json, code=commands.EXIT_VALIDATION)
    except (sqlite3.Error, OSError, ValueError) as exc:
        commands._fail(str(exc), as_json=as_json, code=commands.EXIT_ERROR)
    if as_html:
        from helmraiser.loop.progress_html import render_progress_html

        typer.echo(render_progress_html(data))
    else:
        typer.echo(json.dumps(data) if as_json else render_progress(data))
