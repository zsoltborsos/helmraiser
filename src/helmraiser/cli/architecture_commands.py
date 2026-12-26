"""Show a committed architecture map or explain a landed structure change."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NoReturn

import typer

from helmraiser.cli import commands
from helmraiser.ledger.db import default_db_path

if TYPE_CHECKING:
    from helmraiser.ledger.db import Ledger
    from helmraiser.loop.architecture import Architecture

_DIAGNOSTICS: tuple[tuple[str, Literal["unplaced", "stale", "unparsed"]], ...] = (
    ("Unplaced files", "unplaced"),
    ("Stale patterns", "stale"),
    ("Could not parse", "unparsed"),
)


def architecture(
    repo: Path = typer.Argument(..., metavar="REPO", help="Path to the project repository"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    as_html: bool = typer.Option(False, "--html", help="Self-contained HTML output"),
    check: bool = typer.Option(
        False, "--check", help="Check the map for invalid or missing placements"
    ),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Show a project's architecture from its committed map and Python code."""
    if sum((as_json, as_html, check)) > 1:
        raise typer.BadParameter("Use at most one of --json, --html or --check.")

    from helmraiser.loop.architecture import ArchitectureMapMissing, read_architecture

    try:
        data = read_architecture(repo)
        if not check:
            data = _add_activity_if_available(data, repo, data_dir)
    except ArchitectureMapMissing as exc:
        typer.echo(str(exc))
        raise typer.Exit(2) from None
    except (OSError, sqlite3.Error, ValueError) as exc:
        typer.echo(json.dumps({"error": str(exc)}) if as_json else f"Error: {exc}")
        raise typer.Exit(1) from None

    if check:
        _print_check(data)
    elif as_json:
        typer.echo(json.dumps(data))
    elif as_html:
        from helmraiser.loop.architecture_html import render_architecture_html
        from helmraiser.loop.progress import _git

        # Git lists the primary checkout first, even if its directory is not accessible here.
        checkout = repo.expanduser()
        entries = _git(checkout, "worktree", "list", "--porcelain", "-z") or b""
        first = entries.split(b"\0", 1)[0]
        if first.startswith(b"worktree "):
            project = Path(os.fsdecode(first.removeprefix(b"worktree ")))
        else:
            root = _git(checkout, "rev-parse", "--show-toplevel")
            project = Path(os.fsdecode(root.removesuffix(b"\n"))) if root else checkout
        typer.echo(render_architecture_html(data, project=project.name or str(project)))
    else:
        typer.echo(_render_text(data))


def _structure_note_failure(message: str, *, as_json: bool, code: int) -> NoReturn:
    typer.echo(json.dumps({"error": message}) if as_json else f"Error: {message}")
    raise typer.Exit(code) from None


def structure_note(
    run: str | None = typer.Argument(None, metavar="RUN", help="Landed run ID or unique prefix"),
    pending: bool = typer.Option(
        False, "--pending", help="Write missing notes for recent landings"
    ),
    project: list[str] | None = typer.Option(
        None, "--project", metavar="PATH", help="Limit --pending to this project (repeatable)"
    ),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Write short notes and before/after pictures for landed structure changes."""
    if project and not pending:
        _structure_note_failure("--project requires --pending.", as_json=as_json, code=2)
    if run is not None and pending:
        _structure_note_failure("Give RUN or --pending, not both.", as_json=as_json, code=2)
    if run is None and not pending:
        _structure_note_failure("Give RUN or --pending.", as_json=as_json, code=2)

    from helmraiser.loop.structure_note import generate_structure_note

    try:
        with commands._ledger(data_dir) as ledger:
            if pending:
                _write_pending_structure_notes(ledger, project, as_json=as_json)
                return
            assert run is not None
            row = commands._find_run(ledger, run, as_json=as_json, failure=_structure_note_failure)
            run_id = str(row["run_id"])
            result = generate_structure_note(ledger, run_id)
    except typer.Exit:
        raise
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        _structure_note_failure(str(exc), as_json=as_json, code=commands.EXIT_ERROR)
    except KeyboardInterrupt:
        _structure_note_failure("interrupted", as_json=as_json, code=130)

    if as_json:
        typer.echo(json.dumps({"run_id": run_id, **result}))
    elif result["outcome"] == "succeeded":
        typer.echo(f'{result["note"]["title"]}\n{result["note"]["text"]}')
    elif result["outcome"] == "skipped":
        typer.echo(f'Skipped: {result["reason"]}.')
    else:
        typer.echo(f'Error: {result["error"]}')
    if result["outcome"] == "failed":
        raise typer.Exit(commands.EXIT_ERROR)


def _write_pending_structure_notes(
    ledger: Ledger, projects: list[str] | None, *, as_json: bool
) -> None:
    from helmraiser.cli.worker_commands import work_scope
    from helmraiser.config import load_config
    from helmraiser.loop.structure_note import generate_pending_structure_notes

    config = load_config()
    notes, interrupted = generate_pending_structure_notes(
        ledger, config=config, scope=work_scope(projects, config)
    )
    if as_json:
        typer.echo(json.dumps({"notes": notes}))
    else:
        for row in notes:
            if row.get("outcome") == "succeeded":
                detail = row["note"]["title"]
            elif row.get("outcome") == "skipped":
                detail = f'Skipped: {row["reason"]}'
            else:
                detail = f'Error: {row["error"]}'
            typer.echo(" ".join(f'{row["run_id"]} ({row["project"]}): {detail}'.splitlines()))
    if interrupted:
        raise typer.Exit(130)


def _add_activity_if_available(
    data: Architecture, repo: Path, data_dir: Path | None
) -> Architecture:
    from helmraiser.loop.architecture import with_architecture_activity
    from helmraiser.loop.progress import _primary_checkout

    directory = commands._data_dir(data_dir)
    try:
        mode = default_db_path(directory).stat().st_mode
    except FileNotFoundError:
        return data
    except (PermissionError, NotADirectoryError):
        if data_dir is None:
            return data
        raise
    # The sandbox can hide the default database behind a /dev/null mount.
    if data_dir is None and stat.S_ISCHR(mode):
        return data
    try:
        ledger = commands._ledger(directory, read_only=True)
    except PermissionError:
        if data_dir is None:
            return data
        raise
    except sqlite3.OperationalError as exc:
        if (
            data_dir is None
            and (getattr(exc, "sqlite_errorcode", 0) & 0xFF) == sqlite3.SQLITE_CANTOPEN
        ):
            return data
        raise
    with ledger:
        primary = _primary_checkout(repo)
        return with_architecture_activity(
            data, ledger, primary, project_key=str(primary), now=time.time()
        )


def _diagnostics(data: Architecture, *, parsing: bool = True) -> list[str]:
    return [
        title
        + ":\n"
        + "\n".join(f"  {path if path.isprintable() else repr(path)}" for path in data[key])
        for title, key in _DIAGNOSTICS
        if data[key] and (parsing or key != "unparsed")
    ]


def _print_check(data: Architecture) -> None:
    problems = _diagnostics(data, parsing=False)
    if problems:
        typer.echo("\n".join(problems))
        raise typer.Exit(1)
    count = len(data["parts"])
    typer.echo(
        f"Architecture map is valid: {count} {'part' if count == 1 else 'parts'}, "
        "no unplaced files or stale patterns."
    )


def _render_text(data: Architecture) -> str:
    lines = [f'Architecture at {data["revision"]}']
    activity = data["activity"]
    if activity is None:
        lines.append("Landed-run activity is unavailable.")
    else:
        lines.append(
            f'{activity["landed_runs"]} runs landed in the seven days ending {activity["to"]}.'
        )
        if unavailable := activity["unavailable_runs"]:
            lines.append(f"Git ranges were unavailable for {unavailable} of those runs.")
    parts = data["parts"]
    for key in sorted(parts, key=lambda part_id: (-parts[part_id]["busy"], part_id)):
        part = parts[key]
        count = len(part["files"])
        counts = f"{count} {'file' if count == 1 else 'files'}"
        if activity is not None:
            counts += f', {part["busy"]} landed runs touched this part'
        lines.append(f'{part["name"]} ({key}) — {part["summary"]} [{counts}]')
    if data["flows"]:
        lines.append("Declared flows:")
        for flow in data["flows"]:
            label = f' — {flow["label"]}' if flow["label"] else ""
            lines.append(f'  {flow["from"]} → {flow["to"]}{label}')
    if data["imports"]:
        lines.append("Import links (distinct pairs of files):")
        for link in data["imports"]:
            lines.append(f'  {link["from"]} → {link["to"]}: {link["count"]}')
    return "\n".join([*lines, *_diagnostics(data)])
