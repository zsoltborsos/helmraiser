"""Show project progress or publish completed windows as local pages."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import typer

from helmraiser.cli import commands

if TYPE_CHECKING:
    from helmraiser.loop.structure_change import StructureCache


def progress(
    repo: Path | None = typer.Argument(None, help="Path to the project repository"),
    since: str | None = typer.Option(None, "--since", help="Window: 24h (default), 7d or 30d"),
    write: bool = typer.Option(
        False, "--write", help="Write daily and weekly local reports, plus an overview without REPO"
    ),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    as_html: bool = typer.Option(False, "--html", help="Self-contained HTML output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Show what moved one project, or write daily and weekly progress pages."""
    if as_html and as_json:
        raise typer.BadParameter("Use either --html or --json, not both.")
    if write:
        if as_html or since is not None:
            raise typer.BadParameter("--write cannot be combined with --html or --since.")
        _write_progress(repo, data_dir, as_json=as_json)
        return
    if repo is None:
        raise typer.BadParameter("Supply a project repository or use --write.")

    from helmraiser.loop.progress import ProgressProjectError, build_progress, render_progress
    from helmraiser.loop.report import parse_since

    since = "24h" if since is None else since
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


def _write_progress(repo: Path | None, data_dir: Path | None, *, as_json: bool) -> None:
    from helmraiser.ledger.db import ProjectScope
    from helmraiser.loop.preflight import interrupt_on_sigterm
    from helmraiser.loop.progress_write import write_progress_overview, write_progress_reports

    try:
        directory = commands._data_dir(data_dir)
        with interrupt_on_sigterm(), commands._ledger(directory, read_only=True) as ledger:
            scope = None
            if repo is not None:
                # Even an inactive registration is distinct from its symlink target.
                path = os.path.abspath(repo.expanduser())
                registered = (
                    ledger._get_conn()
                    .execute("SELECT 1 FROM tasks WHERE project = ? LIMIT 1", (path,))
                    .fetchone()
                )
                scope = ProjectScope.of([path if registered else Path(path).resolve()]).matches
            now = time.time()
            structure_cache: StructureCache = {}
            results = write_progress_reports(
                ledger, directory, now=now, scope=scope, structure_cache=structure_cache
            )
            if repo is None:
                try:
                    results.append(
                        write_progress_overview(
                            ledger,
                            directory,
                            now=now,
                            projects=[entry["project"] for entry in results],
                            structure_cache=structure_cache,
                        )
                    )
                except Exception as exc:
                    results.append(
                        {
                            "project": None,
                            "written": [],
                            "skipped": [],
                            "error": str(exc) or type(exc).__name__,
                        }
                    )
    except KeyboardInterrupt:
        commands._fail("interrupted", as_json=as_json, code=130)
    except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
        commands._fail(str(exc), as_json=as_json, code=commands.EXIT_ERROR)

    if as_json:
        typer.echo(json.dumps(results))
    elif not results:
        typer.echo("No active projects.")
    else:
        for entry in results:
            label = "Overview" if entry["project"] is None else entry["project"]
            typer.echo(f"{label}:")
            for path in entry["written"]:
                typer.echo(f"  Written: {path}")
            for path in entry["skipped"]:
                typer.echo(f"  Skipped: {path}")
            for path in entry.get("quiet", ()):
                typer.echo(f"  Nothing moved: {path}")
            if entry["error"] is not None:
                typer.echo(f"  Error: {entry['error']}")
    if any(entry["error"] is not None for entry in results):
        raise typer.Exit(code=commands.EXIT_ERROR)
