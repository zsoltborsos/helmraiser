"""Manual read-only scouting and owner management of scout drafts."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

import typer

from helmraiser import config as config_module
from helmraiser.cli.model_setup import require_models
from helmraiser.config import (
    load_config,
    missing_models,
    models_not_configured_message,
    scout_auto_queue_enabled,
)
from helmraiser.isolation.process import ProcessIsolation
from helmraiser.ledger.db import Ledger, ScoutRequestUnavailable, default_data_dir
from helmraiser.loop.intake import get_intake_adapter, run_acceptance_check, run_intake
from helmraiser.loop.scout_state import (
    DROP_CLASSES,
    ScoutError,
    configured_focus_projects,
    configured_paused_projects,
    draft_rows,
    draft_staleness,
    scout_gate,
)
from helmraiser.loop.status import write_status
from helmraiser.pi.adapter import PiJsonAdapter
from helmraiser.task.project import load_project_defaults
from helmraiser.task.schema import validate_task

if TYPE_CHECKING:
    from helmraiser.loop.intake import AcceptanceCheck, IntakeOutcome
    from helmraiser.loop.scout import AcceptanceCallback, IntakeCallback
    from helmraiser.loop.scout_auto import AutoQueuePass, AutoQueueResult
    from helmraiser.task.model import TaskSpec

EXIT_ERROR = 1
EXIT_VALIDATION = 2

drafts_app = typer.Typer(
    help="List, request, and manage scout drafts, including automatic queueing"
)


def _fail(
    message: str, *, as_json: bool, code: int = EXIT_ERROR, lens: str | None = None
) -> NoReturn:
    payload = {"error": message}
    if lens is not None:
        payload["lens"] = lens
    typer.echo(json.dumps(payload) if as_json else f"Error: {message}")
    raise typer.Exit(code=code)


settings_app = typer.Typer(help="Per-lens automatic scout settings")
drafts_app.add_typer(settings_app, name="settings")


def _settings(
    lens: str | None,
    auto: str | None,
    cooldown: float | None,
    reset: bool,
    as_json: bool,
    data_dir: Path | None,
) -> None:
    from helmraiser.loop.scout_lenses import lens_text, scout_lens_settings

    try:
        config = load_config()
        base = data_dir.expanduser() if data_dir is not None else default_data_dir()
        with Ledger(base / "helmraiser.db") as ledger:
            if lens is not None:
                lens_text(lens)
                if auto not in (None, "on", "off"):
                    raise ValueError("auto must be on or off")
                prospective = {} if reset else ledger.scout_lens_override(lens)
                if auto is not None:
                    prospective["auto"] = auto == "on"
                if cooldown is not None:
                    prospective["cooldown_hours"] = cooldown
                # Resolve every lens before writing: even unrelated invalid config
                # must not turn a rejected command into a persistent change.
                settings = scout_lens_settings(config, ledger, overrides={lens: prospective})
                if reset:
                    ledger.reset_scout_lens_override(lens)
                else:
                    ledger.set_scout_lens_override(
                        lens, auto=None if auto is None else auto == "on", cooldown_hours=cooldown
                    )
                write_status(ledger, base)
            else:
                settings = scout_lens_settings(config, ledger)
            payload = {"lenses": settings}
    except ValueError as exc:
        _fail(str(exc), as_json=as_json, code=EXIT_VALIDATION)
    if as_json:
        typer.echo(json.dumps(payload))
    else:
        for name, row in payload["lenses"].items():
            typer.echo(
                f"{name}: auto={row['auto']} ({row['source']['auto']}) "
                f"cooldown_hours={row['cooldown_hours']} ({row['source']['cooldown_hours']})"
            )


@settings_app.callback(invoke_without_command=True)
def drafts_settings_default(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    if ctx.invoked_subcommand is None:
        _settings(None, None, None, False, as_json, data_dir)


@settings_app.command("set")
def drafts_settings_set(
    lens: str,
    auto: str | None = typer.Option(None, "--auto"),
    cooldown_hours: float | None = typer.Option(None, "--cooldown-hours"),
    as_json: bool = typer.Option(False, "--json"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    _settings(lens, auto, cooldown_hours, False, as_json, data_dir)


@settings_app.command("reset")
def drafts_settings_reset(
    lens: str,
    as_json: bool = typer.Option(False, "--json"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    _settings(lens, None, None, True, as_json, data_dir)


def _git_root(repo: Path) -> Path:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=repo.expanduser(),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise ScoutError(f"not a git repository: {repo}") from exc
    if result.returncode != 0:
        raise ScoutError(f"not a git repository: {repo}")
    return Path(result.stdout.strip()).resolve()


def get_scout_adapter(config: dict, repo: Path) -> PiJsonAdapter:
    defaults = load_project_defaults(repo)
    isolation = ProcessIsolation(config, readonly=True)
    isolation.set_project_deny_read(defaults.deny_read, repo)
    reason = isolation.check_available()
    if reason is not None:
        raise ScoutError(f"process isolation is unavailable: {reason}")
    return PiJsonAdapter(pi_bin=str(config.get("pi_bin") or "pi"), argv_wrapper=isolation.wrap)


def _intake_callback(config: dict, data_dir: Path) -> IntakeCallback:
    adapter = get_intake_adapter(config)

    def propose(spec: TaskSpec, *, feedback: str | None = None) -> IntakeOutcome:
        missing = missing_models(config, ("intake",), spec)
        if missing and validate_task(replace(spec, status="queued")):
            raise ValueError(models_not_configured_message(missing))
        return run_intake(
            spec,
            config=config,
            adapter=adapter,
            model=spec.models.get("intake"),
            data_dir=data_dir,
            allow_auto=False,
            approve=False,
            feedback=feedback,
        )

    return propose


def _acceptance_callback(config: dict, data_dir: Path) -> AcceptanceCallback:
    def check(spec: TaskSpec) -> AcceptanceCheck:
        return run_acceptance_check(spec, config=config, data_dir=data_dir)

    return check


def _format_age(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _show_changed_since_scout(stale_files: list[str] | None) -> None:
    if stale_files:
        typer.echo(f"  Changed since scout: {', '.join(stale_files)}")


def _list_drafts(
    project: str | None,
    as_json: bool,
    data_dir: Path | None,
    all_kinds: bool = False,
    *,
    reported: bool = False,
) -> None:
    base = data_dir.expanduser() if data_dir is not None else default_data_dir()
    project_key = str(Path(project).expanduser().resolve()) if project else None
    rows = draft_rows(
        Ledger(base / "helmraiser.db", upgrade=False), project=project_key, reported=reported
    )
    if not (all_kinds or reported):
        rows = [row for row in rows if row["kind"] == "scout"]
    if as_json:
        typer.echo(json.dumps(rows))
        return
    for row in rows:
        if reported:
            typer.echo(
                f"{row['task_id']} {row['title']} "
                f"reported at {row['reported_at'] or 'unknown'}: {row['reason'] or '(no reason)'}"
            )
            _show_changed_since_scout(row["stale_files"])
            continue
        preflight = row["preflight"]
        preflight_text = preflight["summary"] if preflight else "not run"
        intake_text = str(row["intake_status"])
        if row["intake_error"]:
            intake_text += f" ({row['intake_error']})"
        typer.echo(
            f"{row['project']} {row['id']} {row['title']} size={row['size']} "
            f"kind={row['kind']} source={row['source']} lens={row['lens']} age={_format_age(row['age'])} "
            f"intake: {intake_text} preflight: {preflight_text}"
        )
        for note in row["intake_notes"]:
            typer.echo(f"  Intake note: {note}")
        _show_changed_since_scout(row["stale_files"])


@drafts_app.callback(invoke_without_command=True)
def drafts_default(
    ctx: typer.Context,
    project: str | None = typer.Option(None, "--project", help="Restrict to one repository"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
    all_kinds: bool = typer.Option(False, "--all", help="Include manual drafts"),
) -> None:
    """List pending drafts when invoked without a subcommand."""
    if ctx.invoked_subcommand is None:
        _list_drafts(project, as_json, data_dir, all_kinds)


@drafts_app.command("list")
def drafts_list(
    project: str | None = typer.Option(None, "--project", help="Restrict to one repository"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
    all_kinds: bool = typer.Option(False, "--all", help="Include manual drafts"),
    reported: bool = typer.Option(False, "--reported", help="List reported tasks instead"),
) -> None:
    """List pending scout drafts or reported tasks."""
    _list_drafts(project, as_json, data_dir, all_kinds, reported=reported)


@drafts_app.command("auto-queue")
def drafts_auto_queue(
    ctx: typer.Context,
    repo: Path = typer.Argument(..., help="Repository whose waiting drafts to consider"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Consider waiting scout drafts and automatically queue at most one."""
    if ctx.parent is not None and ctx.parent.params.get("data_dir") is not None:
        _fail(
            "put --data-dir after drafts auto-queue",
            as_json=as_json or bool(ctx.parent.params.get("as_json")),
        )

    from helmraiser.loop.preflight import interrupt_on_sigterm
    from helmraiser.loop.scout_auto import AUTO_QUEUE_INTERRUPTED, auto_queue_waiting_drafts

    try:
        root = _git_root(repo)
        base = data_dir.expanduser() if data_dir is not None else default_data_dir()
        payload: AutoQueuePass = {
            "project": str(root),
            "reason": AUTO_QUEUE_INTERRUPTED,
            "results": [],
        }
        with (
            suppress(KeyboardInterrupt),
            interrupt_on_sigterm(),
            Ledger(base / "helmraiser.db") as ledger,
        ):
            payload = auto_queue_waiting_drafts(root, ledger, base)
            if any(result["queued"] for result in payload["results"]):
                with suppress(Exception, KeyboardInterrupt):
                    write_status(ledger, base)
    except (ScoutError, OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        _fail(str(exc), as_json=as_json)

    if as_json:
        typer.echo(json.dumps(payload))
    elif payload["reason"] is not None:
        typer.echo(payload["reason"])
    elif payload["results"]:
        for result in payload["results"]:
            reason = " ".join(result["reason"].splitlines())
            typer.echo(f"auto-queue {result['task_id']}: {reason}")
    else:
        typer.echo("No scout draft is waiting for automatic queueing.")


@drafts_app.command("request")
def drafts_request(
    repo: list[Path] = typer.Argument(..., help="Repositories to scout"),
    lens: str | None = typer.Option(None, "--lens", help="Scout method (default: state)"),
    cancel: bool = typer.Option(False, "--cancel", help="Cancel pending scout requests"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Request safe worker-driven scouts, or cancel pending requests."""
    from helmraiser.loop.scout_lenses import lens_text

    try:
        lens_text("state" if lens is None else lens)
        roots = list(dict.fromkeys(_git_root(path) for path in repo))
        base = data_dir.expanduser() if data_dir is not None else default_data_dir()
        if cancel:
            ledger = Ledger(base / "helmraiser.db")
            changed, unchanged = ledger.cancel_scout_requests(
                (str(root) for root in roots), lens=lens
            )
            payload = {"cancelled": changed, "not_pending": unchanged}
            phrases = (("cancelled", changed), ("not pending", unchanged))
        else:
            config = load_config()
            focus = set(configured_focus_projects(config))
            paused = set(configured_paused_projects(config))
            for root in roots:
                if root not in focus:
                    raise ScoutError(f"project is not in routing.scout.focus_projects: {root}")
                if root in paused:
                    raise ScoutError(f"project is paused for scouting: {root}")
            ledger = Ledger(base / "helmraiser.db")
            changed, unchanged = ledger.request_scouts(
                (str(root) for root in roots), lens=lens or "state"
            )
            payload = {"requested": changed, "already_pending": unchanged}
            phrases = (("requested", changed), ("already pending", unchanged))
    except (ScoutError, ValueError) as exc:
        _fail(str(exc), as_json=as_json, code=EXIT_VALIDATION)
    if changed:
        write_status(ledger, base)
    if as_json:
        typer.echo(json.dumps(payload))
        return
    for phrase, projects in phrases:
        for project in projects:
            typer.echo(f"{phrase}: {project}")


@drafts_app.command("drop", context_settings={"ignore_unknown_options": True})
def drafts_drop(
    task: str = typer.Argument(..., help="Full ledger task id or a unique bare id"),
    reason: str = typer.Option(..., "--reason", help="Why the draft is being dropped"),
    drop_class: str | None = typer.Option(
        None, "--class", help=f"Drop classification: {', '.join(DROP_CLASSES)}"
    ),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Keep a draft but mark it dropped with an owner reason."""
    from helmraiser.loop.scout import drop_draft, resolve_draft

    base = data_dir.expanduser() if data_dir is not None else default_data_dir()
    ledger = Ledger(base / "helmraiser.db")
    try:
        row = resolve_draft(ledger, task)
        dropped = drop_draft(ledger, row, reason, drop_class=drop_class)
    except ScoutError as exc:
        _fail(str(exc), as_json=as_json, code=EXIT_VALIDATION)
    write_status(ledger, base)
    payload = {
        "task_id": dropped["task_id"],
        "status": "dropped",
        "reason": dropped["drop_reason"],
        "class": dropped["drop_class"],
        "dropped_at": dropped["dropped_at"],
    }
    if as_json:
        typer.echo(json.dumps(payload))
    else:
        typer.echo(
            f"dropped {payload['task_id']} [class={payload['class'] or 'unclassified'}]: "
            f"{payload['reason']}"
        )


@drafts_app.command("report", context_settings={"ignore_unknown_options": True})
def drafts_report(
    task: str = typer.Argument(..., help="Full ledger task id or a unique bare id"),
    reason: str = typer.Option(..., "--reason", help="Why the draft is being reported"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Keep a draft without counting it as pending."""
    from helmraiser.loop.preflight import interrupt_on_sigterm
    from helmraiser.loop.scout import report_draft

    base = data_dir.expanduser() if data_dir is not None else default_data_dir()
    with Ledger(base / "helmraiser.db") as ledger, interrupt_on_sigterm():
        try:
            reported = report_draft(ledger, task, reason)
        except ScoutError as exc:
            _fail(str(exc), as_json=as_json, code=EXIT_VALIDATION)
        write_status(ledger, base)
    payload = {
        "task_id": reported["task_id"],
        "status": "reported",
        "reason": reported["report_reason"],
        "reported_at": reported["reported_at"],
    }
    if as_json:
        typer.echo(json.dumps(payload))
    else:
        typer.echo(f"reported {payload['task_id']}: {payload['reason']}")


@drafts_app.command("promote", context_settings={"ignore_unknown_options": True})
def drafts_promote(
    task: str = typer.Argument(..., help="Full ledger task id or a unique bare id"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Return a reported task to the pending drafts."""
    from helmraiser.loop.preflight import interrupt_on_sigterm
    from helmraiser.loop.scout import promote_draft

    base = data_dir.expanduser() if data_dir is not None else default_data_dir()
    with Ledger(base / "helmraiser.db") as ledger, interrupt_on_sigterm():
        try:
            promoted = promote_draft(ledger, task)
        except ScoutError as exc:
            _fail(str(exc), as_json=as_json, code=EXIT_VALIDATION)
        write_status(ledger, base)
        stale_files = draft_staleness(ledger, promoted["task_id"])
    payload = {
        "task_id": promoted["task_id"],
        "status": "draft",
        "promoted_at": promoted["promoted_at"],
        "stale_files": stale_files,
    }
    if as_json:
        typer.echo(json.dumps(payload))
    else:
        typer.echo(f"promoted {payload['task_id']}")
        _show_changed_since_scout(stale_files)


@drafts_app.command("close-reported")
def drafts_close_reported(
    ctx: typer.Context,
    project: str | None = typer.Option(None, "--project", help="Restrict to one repository"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without changing drafts"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Close reported drafts that have not been promoted within the configured age."""
    if ctx.parent is not None:
        for name in ("project", "data_dir"):
            if ctx.parent.params.get(name) is not None:
                _fail(
                    f"put --{name.replace('_', '-')} after drafts close-reported",
                    as_json=as_json or bool(ctx.parent.params.get("as_json")),
                    code=EXIT_VALIDATION,
                )
    if project == "":
        _fail("--project must not be empty", as_json=as_json, code=EXIT_VALIDATION)

    from helmraiser.loop.preflight import interrupt_on_sigterm
    from helmraiser.loop.scout import close_stale_reported

    try:
        config = (
            config_module.DEFAULT_CONFIG
            if dry_run and not config_module.CONFIG_FILE.exists()
            else load_config()
        )
    except ValueError as exc:
        _fail(str(exc), as_json=as_json, code=EXIT_VALIDATION)
    except OSError as exc:
        _fail(str(exc), as_json=as_json)

    entries = []
    status_error = None
    try:
        base = data_dir.expanduser() if data_dir is not None else default_data_dir()
        db = base / "helmraiser.db"
        project_filter = Path(project).expanduser() if project is not None else None
        # Absolute project keys in the ledger can include symlinks.
        if project_filter is not None and not project_filter.is_absolute():
            project_filter = project_filter.resolve()
        if not dry_run or db.exists():
            with Ledger(db, read_only=dry_run) as ledger, interrupt_on_sigterm():
                entries = close_stale_reported(
                    ledger, config, project=project_filter, dry_run=dry_run
                )
                if any(entry["action"] == "closed" for entry in entries):
                    try:
                        write_status(ledger, base)
                    except (OSError, ValueError, sqlite3.Error) as exc:
                        status_error = str(exc)
    except (ScoutError, OSError, ValueError, sqlite3.Error) as exc:
        _fail(str(exc), as_json=as_json)

    if as_json:
        typer.echo(json.dumps(entries))
    else:
        for entry in entries:
            text = (
                f"{entry['action']} {entry['task_id']} {entry['title']} "
                f"(reported at {entry['reported_at']})"
            )
            if entry["action"] == "error":
                text += f": {entry['error']}"
            typer.echo(" ".join(text.splitlines()))
    if status_error is not None:
        typer.echo(f"Error writing status after closing reported drafts: {status_error}", err=True)
    if status_error is not None or any(entry["action"] == "error" for entry in entries):
        raise typer.Exit(code=EXIT_ERROR)


def _triage_skip_note(reason: str) -> None:
    typer.echo(f"triage skipped: {' '.join(reason.split())}", err=True)


@drafts_app.command("triage")
def drafts_triage(
    scout_id: str = typer.Argument(..., help="Exact scout id"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Judge a scout's pending drafts without acting on them."""
    from helmraiser.loop.preflight import interrupt_on_sigterm

    base = data_dir.expanduser() if data_dir is not None else default_data_dir()
    try:
        config = load_config()
    except ValueError as exc:
        _fail(str(exc), as_json=as_json, code=EXIT_VALIDATION)
    try:
        with Ledger(base / "helmraiser.db") as ledger, interrupt_on_sigterm():
            from helmraiser.loop.scout_triage import triage_scout

            result = triage_scout(ledger, config, base, scout_id)
    except ScoutError as exc:
        _fail(str(exc), as_json=as_json, code=EXIT_VALIDATION)
    except KeyboardInterrupt:
        _fail("triage interrupted", as_json=as_json)
    except Exception:
        _fail("could not start or settle triage", as_json=as_json)

    if result.skip_reason is not None:
        _triage_skip_note(result.skip_reason)
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "session_id": result.session_id,
                    "outcome": result.outcome,
                    "cost_usd": result.cost_usd,
                    "counts": result.counts,
                }
            )
        )
    else:
        counts = " ".join(f"{decision}={count}" for decision, count in result.counts.items())
        typer.echo(
            f"triage {result.session_id or '(no session)'}: {result.outcome}; cost=${result.cost_usd}; {counts}"
        )
    if result.outcome == "failed":
        raise typer.Exit(code=EXIT_ERROR)


def scout(
    repo: Path = typer.Argument(..., help="Repository to inspect for useful tasks"),
    lens: str | None = typer.Option(None, "--lens", help="Scout method (default: state)"),
    maximum: int | None = typer.Option(None, "--max", help="Maximum drafts to write"),
    force: bool = typer.Option(
        False,
        "--force",
        help="Bypass project and queue gates, including queue pause; still requires a usable model",
    ),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
    scout_id: str | None = typer.Option(None, "--scout-id", hidden=True),
    request_id: int | None = typer.Option(None, "--request-id", hidden=True),
    automatic: bool = typer.Option(False, "--automatic", hidden=True),
    idle: bool = typer.Option(False, "--idle", hidden=True),
) -> None:
    """Run one read-only scout session and write proposed tasks as drafts."""
    from helmraiser.loop.preflight import interrupt_on_sigterm
    from helmraiser.loop.scout import effective_scout_limit, execute_scout
    from helmraiser.loop.scout_lenses import lens_text

    try:
        lens_text("state" if lens is None else lens)
    except ValueError as exc:
        _fail(str(exc), as_json=as_json, code=EXIT_VALIDATION, lens=lens)
    try:
        root = _git_root(repo)
        config = load_config()
        require_models(config, ("routing.scout.model",), as_json=as_json)
        requested = effective_scout_limit(maximum, config)
        base = data_dir.expanduser() if data_dir is not None else default_data_dir()
        ledger = Ledger(base / "helmraiser.db")
        if request_id is not None:
            request = ledger.get_scout_request(request_id)
            if (
                request is None
                or request["started_at"] is not None
                or request["project"] != str(root)
            ):
                raise ScoutRequestUnavailable("scout request is no longer pending")
            if lens is not None and lens != request["lens"]:
                raise ScoutRequestUnavailable("scout request lens does not match")
            lens = request["lens"]
        lens = lens or "state"
        if not force:
            import time

            try:
                scout_gate(
                    root,
                    ledger,
                    config,
                    time.time(),
                    ignore_enabled_and_cooldown=request_id is not None,
                    lens=lens,
                    automatic=automatic,
                    idle=idle,
                    own_scout_id=scout_id,
                )
            except (ScoutError, ValueError) as exc:
                # Requests stay pending until execute_scout atomically creates
                # their scout record. A changed safety gate must leave them there.
                if request_id is not None:
                    if as_json:
                        typer.echo(
                            json.dumps(
                                {"error": str(exc), "scout_waiting": True, "lens": lens or "state"}
                            )
                        )
                    else:
                        typer.echo(f"Error: {exc}")
                    raise typer.Exit(code=EXIT_ERROR) from None
                raise
        adapter = get_scout_adapter(config, root)
        intake = _intake_callback(config, base)
        acceptance = _acceptance_callback(config, base)
        try:
            with interrupt_on_sigterm():
                outcome = execute_scout(
                    root,
                    ledger,
                    config,
                    base,
                    adapter,
                    intake,
                    acceptance,
                    requested=requested,
                    force=force,
                    gate_checked=True,
                    automatic=automatic,
                    scout_id=scout_id,
                    request_id=request_id,
                    lens=lens,
                )
        except ScoutError as exc:
            if request_id is not None and exc.wait_reason == "no headroom":
                raise ScoutRequestUnavailable(str(exc), wait_reason=exc.wait_reason) from exc
            raise
    except ScoutRequestUnavailable as exc:
        # A cancellation, competing child, or safety gate won the race; no model was called.
        if as_json:
            typer.echo(
                json.dumps({"error": str(exc), "scout_waiting": True, "lens": lens or "state"})
            )
        else:
            typer.echo(f"Error: {exc}")
        raise typer.Exit(code=EXIT_ERROR) from None
    except (ScoutError, ValueError) as exc:
        _fail(str(exc), as_json=as_json, lens=lens or "state")
    auto_results: list[AutoQueueResult] | None = None
    with suppress(OSError, RuntimeError):
        if scout_auto_queue_enabled(config, root):
            auto_results = []
    triage = None
    if outcome.outcome == "succeeded":
        try:
            write_status(ledger, base)
        except Exception:
            if auto_results is None:
                raise
        if (
            outcome.written_task_ids
            and config.get("routing", {}).get("scout", {}).get("triage") is True
        ):
            try:
                with interrupt_on_sigterm():
                    from helmraiser.loop.scout_triage import triage_scout

                    triage = triage_scout(ledger, config, base, outcome.scout_id)
            except ScoutError as exc:
                _triage_skip_note(str(exc))
            except KeyboardInterrupt:
                _triage_skip_note("interrupted")
            except Exception:
                _triage_skip_note("could not start or settle the session")
            else:
                if triage.skip_reason is not None:
                    _triage_skip_note(triage.skip_reason)
    if (
        auto_results is not None
        and triage is not None
        and triage.outcome == "succeeded"
        and triage.session_id is not None
    ):
        with suppress(Exception, KeyboardInterrupt), interrupt_on_sigterm():
            from helmraiser.loop.scout_auto import auto_queue_drafts

            auto_results = auto_queue_drafts(root, ledger, base, outcome, triage.session_id)
            if any(result["queued"] for result in auto_results):
                write_status(ledger, base)
    if as_json:
        payload = outcome.as_dict()
        if triage is not None and triage.session_id is not None:
            payload["triage"] = {"session_id": triage.session_id, "outcome": triage.outcome}
        if auto_results is not None:
            payload["auto_queue"] = auto_results
        typer.echo(json.dumps(payload))
    elif outcome.outcome == "succeeded":
        typer.echo(
            f"scout {outcome.scout_id} lens={outcome.lens}: {len(outcome.written_task_ids)} draft(s)"
        )
        for task_id in outcome.written_task_ids:
            typer.echo(f"  drafted {task_id}")
        for ruling in outcome.rulings:
            typer.echo(f"  owner ruling: {ruling['title']} — {ruling['question']}")
        for result in auto_results or ():
            typer.echo(f"  auto-queue {result['task_id']}: {result['reason']}")
        typer.echo(f"report: {outcome.report_path}")
    else:
        typer.echo(f"Error: scout {outcome.scout_id} lens={outcome.lens} failed: {outcome.error}")
        typer.echo(f"report: {outcome.report_path}")
    if outcome.outcome != "succeeded":
        raise typer.Exit(code=EXIT_ERROR)
