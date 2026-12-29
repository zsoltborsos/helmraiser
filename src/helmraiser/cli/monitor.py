"""Ledger-first monitoring commands (spec §5): ``status``, ``wait``, ``report``, ``log``,
``show``, ``attach``. Registered on the root app by ``commands.register_commands``."""

from __future__ import annotations

import json
import math
import os
import shlex
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

import typer
from rich.markup import escape
from rich.table import Table

from helmraiser import leeboard
from helmraiser.cli.commands import (
    EXIT_ERROR,
    EXIT_VALIDATION,
    _data_dir,
    _fail,
    _find_run,
    console,
)
from helmraiser.cli.commands import _ledger as open_ledger
from helmraiser.cli.worker_commands import exit_text
from helmraiser.config import DEFAULT_RUN_COST_CEILING_USD, load_config, missing_models
from helmraiser.isolation import for_level
from helmraiser.isolation.environment import stripped_names, stripped_path_entries
from helmraiser.isolation.exposure import ExposureReport, run_exposure
from helmraiser.isolation.process import (
    ProcessIsolation,
    SrtNotFoundError,
    tracked_denial_warnings,
    tracked_denials,
)
from helmraiser.ledger.db import (
    BATCH_TERMINAL,
    PARKED_RUN_STATUSES,
    RESUMING_RUN_STATUS,
    TERMINAL_RUN_STATUSES,
    Ledger,
    default_db_path,
)
from helmraiser.ledger.rundir import RunDir
from helmraiser.loop import blinding, pairs
from helmraiser.loop.batch import JOB_ID_PATTERN, batch_payload
from helmraiser.loop.blinding import Blind
from helmraiser.loop.budget import (
    completed_active_minutes,
    effective_run_cost_limit,
    iteration_limit,
    recorded_run_estimate,
)
from helmraiser.loop.discarded_fixes import (
    FIX_EVENTS,
    INSPECT_FIX_HINT,
    discarded_fixes,
    render_discarded_fixes,
)
from helmraiser.loop.model_report import REPORT_GROUPINGS, build_model_report, render_models_section
from helmraiser.loop.packet import DiffUnavailable, run_diff
from helmraiser.loop.reconcile import find_phantom_runs, orphaned_services
from helmraiser.loop.report import build_report, parse_since, pending_scope_request, render_report
from helmraiser.loop.reworks import REWORK_TRIPWIRE, coordinator_reworks, rethink_hint
from helmraiser.loop.routing import format_dispatch_decision
from helmraiser.loop.services import docker_ready, labelled_containers
from helmraiser.loop.severe import approvals_over_severe
from helmraiser.loop.spend import subscription_warnings, usage_summary
from helmraiser.loop.status import (
    build_status,
    ended_since,
    held_task_text,
    pair_field,
    parked_review,
    run_origin,
    status_path,
    write_status_atomic,
)
from helmraiser.loop.verify import reported_verify_results
from helmraiser.pi.adapter import PiVersionError, check_auth, pi_version, session_id_for
from helmraiser.project_notes import read_project_notes
from helmraiser.task.loader import parse_task
from helmraiser.task.model import Budget, ModelSpec
from helmraiser.task.project import load_project_defaults, pnpm_store_check, worktree_manager

ATTACH_STAGES: tuple[str, ...] = ("implement", "review", "plan")
SUMMARY_WIDTH = 100
_BATCH_AUTO_RESUME_KINDS = frozenset({"quota", "usage"})


# ── doctor / status ───────────────────────────────────────────────────


def _repository(path: Path | None = None) -> Path | None:
    target = path.expanduser().resolve() if path is not None else None
    if target is not None and not target.is_dir():
        return None
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=target,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    return Path(result.stdout.strip()).resolve()


def doctor(
    repo: Path | None = typer.Argument(None, help="Repository to inspect or probe"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
    exposure: bool = typer.Option(False, "--exposure", help="Probe run isolation from the host"),
) -> None:
    """Check readiness, or prove run-component isolation with ``--exposure``."""
    config = load_config()
    selected_repo = _repository(repo)
    if repo is not None and selected_repo is None:
        _fail(f"not a git repository: {repo}", as_json=as_json, code=EXIT_VALIDATION)
    if exposure:
        target = selected_repo
        if target is None:
            _fail("not a git repository", as_json=as_json, code=EXIT_VALIDATION)
        try:
            report: ExposureReport = run_exposure(target, config, data_dir=_data_dir(data_dir))
        except ValueError as exc:
            _fail(str(exc), as_json=as_json, code=EXIT_VALIDATION)
        if as_json:
            typer.echo(json.dumps(report.as_dict()))
        else:
            for exposure_result in report.results:
                typer.echo(
                    f"{exposure_result.component} {exposure_result.probe} "
                    f"{exposure_result.status} [control {exposure_result.control}]: "
                    f"{exposure_result.reason}"
                )
        if not report.safe:
            raise typer.Exit(code=EXIT_ERROR)
        if not report.complete:
            raise typer.Exit(code=EXIT_VALIDATION)
        return
    pi_bin = str(config.get("pi_bin", "pi"))
    try:
        installed_version: str | None = pi_version(pi_bin)
    except PiVersionError:
        installed_version = None

    auth: dict[str, str | None] = {}
    missing = missing_models(config, config.get("profiles", {}))
    for name, profile in config.get("profiles", {}).items():
        auth[str(name)] = (
            "not_configured" if name in missing else check_auth(ModelSpec.parse(profile), pi_bin)
        )

    isolation: dict[str, dict[str, Any]] = {}
    for level in ("none", "process", "vm"):
        reason = for_level(level, config).check_available()
        isolation[level] = {"available": reason is None, "reason": reason}

    srt: dict[str, str | None]
    try:
        srt = {"path": ProcessIsolation(config).srt_path(), "error": None}
    except SrtNotFoundError as exc:
        srt = {"path": None, "error": str(exc)}

    base = _data_dir(data_dir)
    db_path = base / "helmraiser.db"
    ledger_exists = db_path.is_file()
    ledger_opens = False
    ledger: Ledger | None = None
    paused: dict[str, Any] | None = None
    phantom_runs: list[dict[str, Any]] = []
    if ledger_exists:
        try:
            ledger = Ledger(db_path, upgrade=False)
            paused = ledger.is_paused()
            phantom_runs = [phantom.as_dict() for phantom in find_phantom_runs(ledger)]
            ledger_opens = True
        except (OSError, sqlite3.Error):
            pass

    repo = selected_repo
    project_notes = read_project_notes(repo) if repo is not None else None
    project_defaults = load_project_defaults(repo) if repo is not None else None
    orphaned = worktree_manager(repo).orphaned_metadata() if repo is not None else []
    tracked: dict[str, list[str]] = {}
    pnpm_store: dict[str, Any] | None = None
    git_maintenance: dict[str, Any] | None = None
    if repo is not None:
        auto = None
        try:
            result = subprocess.run(
                ["git", "config", "--local", "--get", "maintenance.auto"],
                cwd=repo,
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
            if result.returncode == 0:
                auto = result.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        git_maintenance = {"auto": auto, "managed": auto == "false"}
    if repo is not None and project_defaults is not None:
        pnpm_store = pnpm_store_check(
            repo, project_defaults, worktree_manager(repo).worktree_dir, os.environ
        )
        process_isolation = ProcessIsolation(config, deny_read=project_defaults.deny_read)
        tracked = tracked_denials(repo, process_isolation.configured_deny_read())
    gh_check: dict[str, Any] | None = None
    if project_defaults is not None and project_defaults.delivery == "pr":
        gh_path = shutil.which("gh")
        detail: str | None = None
        gh_ready = False
        if gh_path is not None:
            result = subprocess.run(
                [gh_path, "auth", "status"], capture_output=True, text=True, check=False
            )
            output = result.stdout.strip() or result.stderr.strip()
            detail = output.splitlines()[0] if output else None
            gh_ready = result.returncode == 0
        gh_check = {"ready": gh_ready, "detail": detail or "gh not found on PATH"}
    services_check: dict[str, Any] | None = None
    if project_defaults is not None and project_defaults.services:
        docker_reason = (
            docker_ready() if shutil.which("docker") is not None else "docker not found on PATH"
        )
        containers = labelled_containers() if docker_reason is None else None
        services_check = {
            "declared": [service.name for service in project_defaults.services],
            "docker": {"ready": docker_reason is None, "detail": docker_reason},
            # helmraiser.run-labelled containers of runs that are over or unknown here;
            # the next `helmraiser work` removes them.
            "orphaned": orphaned_services(ledger if ledger_opens else None, containers or []),
        }

    stripped = stripped_names()
    stripped_paths = stripped_path_entries()
    lb = leeboard.find_lb()
    leeboard_home = leeboard.leeboard_home()
    leeboard_exists = leeboard_home.exists()
    payload = {
        "leeboard": {"lb": lb, "home": str(leeboard_home), "exists": leeboard_exists},
        "pi": {
            "version": installed_version,
            "auth": auth,
        },
        "isolation": isolation,
        "srt": srt,
        "data_dir": str(base),
        "ledger": {
            "exists": ledger_exists,
            "opens": ledger_opens,
            "paused": paused,
        },
        "phantom_runs": phantom_runs,
        "worktrees": {
            "repo": str(repo) if repo is not None else None,
            "orphaned": orphaned,
        },
        "git_maintenance": git_maintenance,
        "pnpm_store": pnpm_store,
        "project_notes": {
            "repo": str(repo) if repo is not None else None,
            "exists": project_notes is not None,
            "size_bytes": project_notes.size_bytes if project_notes is not None else None,
        },
        # Variable values stay private; only removed PATH entries are reported.
        "environment": {
            "stripped_from_runs": stripped,
            "stripped_path_entries": stripped_paths,
        },
        # Relative deny_read entries that hide tracked files of the current repository.
        "sandbox": {"tracked_deny_read": {entry: files[:20] for entry, files in tracked.items()}},
    }
    if gh_check is not None:
        payload["gh"] = gh_check
    if services_check is not None:
        payload["services"] = services_check
    ready = (
        installed_version is not None
        and all(reason is None for reason in auth.values())
        # vm is reserved and always unavailable; only the levels a task can use gate readiness.
        and all(isolation[level]["available"] for level in ("none", "process"))
        and (not ledger_exists or ledger_opens)
        and paused is None
        and (gh_check is None or bool(gh_check["ready"]))
        and (services_check is None or bool(services_check["docker"]["ready"]))
    )

    if as_json:
        typer.echo(json.dumps(payload))
    else:
        table = Table(title="Helmraiser doctor")
        table.add_column("Check")
        table.add_column("Status")
        table.add_column("Detail")

        def add_row(name: str, ok: bool, detail: str | None = None) -> None:
            table.add_row(
                name,
                "[green]ready[/green]" if ok else "[red]not ready[/red]",
                detail or "-",
            )

        table.add_row(
            "leeboard",
            "[cyan]info[/cyan]",
            escape(
                f"{lb or 'not installed (optional)'}; store {leeboard_home} "
                f"({'exists' if leeboard_exists else 'missing'})"
            ),
        )
        add_row("pi version", installed_version is not None, installed_version)
        for name, reason in auth.items():
            add_row(
                f"pi auth: {name}",
                reason is None,
                "not configured" if reason == "not_configured" else reason,
            )
        for level, check in isolation.items():
            if level == "vm":
                table.add_row("isolation: vm", "[cyan]info[/cyan]", "reserved; not implemented")
            else:
                add_row(f"isolation: {level}", bool(check["available"]), check["reason"])
        table.add_row("srt path", "[cyan]info[/cyan]", escape(srt["path"] or srt["error"] or "-"))
        add_row("data dir", base.is_dir(), str(base))
        if ledger_exists:
            add_row("ledger exists", ledger_exists, str(db_path))
            add_row("ledger opens", ledger_opens)
        else:
            table.add_row(
                "ledger exists",
                "[cyan]info[/cyan]",
                escape(f"{db_path}; not created yet; created on first use"),
            )
        add_row("queue paused", paused is None, paused["reason"] if paused else None)
        if phantom_runs:
            detail = ", ".join(f"{item['run_id'][:8]} ({item['task_id']})" for item in phantom_runs)
            detail += "; run `helmraiser work` to reconcile"
            table.add_row("phantom runs", "[cyan]info[/cyan]", detail)
        if repo is not None:
            table.add_row(
                "project notes",
                "[cyan]info[/cyan]",
                f"{project_notes.size_bytes} bytes" if project_notes is not None else "not found",
            )
        if pnpm_store is not None:
            warnings = pnpm_store["warnings"]
            table.add_row(
                "pnpm store",
                "[yellow]warn[/yellow]" if warnings else "[green]ready[/green]",
                escape("; ".join(warnings) if warnings else pnpm_store["store"]),
            )
        if project_defaults is not None and project_defaults.deny_read:
            table.add_row(
                "sandbox deny_read",
                "[cyan]info[/cyan]",
                ", ".join(project_defaults.deny_read),
            )
        for warning in tracked_denial_warnings(tracked):
            table.add_row("sandbox tracked files", "[yellow]warn[/yellow]", warning)
        if stripped or stripped_paths:
            details = []
            if stripped:
                details.append("stripped from runs: " + ", ".join(stripped))
            if stripped_paths:
                details.append("stripped from PATH: " + ", ".join(stripped_paths))
            table.add_row("environment", "[cyan]info[/cyan]", "; ".join(details))
        if gh_check is not None:
            add_row("gh", bool(gh_check["ready"]), str(gh_check["detail"]))
        if services_check is not None:
            add_row(
                "docker (services)",
                bool(services_check["docker"]["ready"]),
                services_check["docker"]["detail"] or ", ".join(services_check["declared"]),
            )
            for orphan in services_check["orphaned"]:
                table.add_row(
                    "orphaned service",
                    "[yellow]warn[/yellow]",
                    f"{orphan['name']} (run {orphan['run_id'][:8]}, {orphan['run_status']});"
                    " `helmraiser work` removes it",
                )
        if orphaned:
            summary = ", ".join(f"{item['run_id'][:8]} ({item['topic_id']})" for item in orphaned)
            cleanup = "; ".join(
                f"git branch -D {item['branch_name']} and delete " f"{item['metadata_path']}"
                for item in orphaned
            )
            detail = f"{len(orphaned)}: {summary}. To clear: {cleanup}"
        else:
            detail = "none"
        table.add_row("orphaned run state", "[cyan]info[/cyan]", detail)
        console.print(table)
        if git_maintenance is not None and not git_maintenance["managed"]:
            console.print(
                "Automatic git maintenance can delete live sessions' ref directories; "
                "the next run or `git config maintenance.auto false` fixes it."
            )

    if not ready:
        raise typer.Exit(code=EXIT_ERROR)


REVEAL_HELP = "Show the setup of a run of an unpicked pair; this marks the pair unblinded"


def _blind(ledger: Ledger, run: dict[str, Any], *, reveal: bool = False) -> Blind | None:
    """How to hide ``run``'s setup; None when it is shown. ``reveal`` shows the setup of
    a blinded run: the pair is marked unblinded, with a warning on stderr."""
    pair = blinding.blinding_pair(ledger, str(run["run_id"]))
    if pair is None:
        return None
    if not reveal:
        return Blind(ledger, pair, run)
    _unblind(ledger, pair)
    return None


def _unblind(ledger: Ledger, pair: dict[str, Any]) -> None:
    ledger.set_pair_unblinded(int(pair["id"]))
    typer.echo(f"warning: the pair of task {pair['task_id']} is now unblinded", err=True)


def _pending_kind(ledger: Ledger, run_id: str) -> str:
    pending = ledger.pending_approval(run_id)
    return str(pending["kind"]) if pending else "merge"


def _wait_run_row(
    ledger: Ledger,
    run: dict[str, Any] | None,
    task_id: str,
    task_status: str,
    *,
    timed_out: bool,
) -> dict[str, Any]:
    """Serialize only ledger data, without consulting or writing run-directory files."""
    fields = ("run_id", "verdict", "failure_reason", "branch_name", "pr_url", "stage", "project")
    row = {field: run[field] if run else None for field in fields}
    if run:
        row["failure_reason"] = blinding.failure_reason(ledger, run)
    row.update(
        task_id=run["task_id"] if run else task_id,
        status=run["status"] if run else task_status,
        cost_usd=round(float(run["cost_usd"] or 0.0), 4) if run else None,
        discarded_fixes=(
            discarded_fixes(ledger, str(run["run_id"]))
            if run and not blinding.blinded(ledger, str(run["run_id"]))
            else []
        ),
        pending=None,
        timed_out=timed_out,
    )
    for field in ("started_at", "ended_at"):
        ts = run[field] if run else None
        row[field] = datetime.fromtimestamp(ts, tz=UTC).isoformat() if ts is not None else None
    if run and run["status"] == "awaiting_approval":
        run_id = str(run["run_id"])
        row["pending"] = _pending_kind(ledger, run_id)
        if row["pending"] == "merge":
            count = coordinator_reworks(ledger.reworks(run_id))
            row.update(coordinator_reworks=count, rethink_task=count >= REWORK_TRIPWIRE)
        elif row["pending"] == "scope":
            scope = pending_scope_request(ledger, run_id)
            if scope:
                row["scope_request"] = scope
    if run and run["status"] == RESUMING_RUN_STATUS and run["stage"] == "review":
        holds = ledger.provider_holds(time.time(), prune_expired=False)
        parked = parked_review(ledger, run, holds)
        if parked is not None:
            row["parked"] = parked
    return row


def _wait_pair(
    ledger: Ledger, pair: dict[str, Any], states: dict[str, pairs.Arm]
) -> dict[str, Any]:
    """A pair in the ``wait`` output: its state and each label's run, never an arm."""
    labels = {}
    for label, arm in states.items():
        row = _wait_run_row(ledger, arm.run, str(pair["task_id"]), "", timed_out=False)
        labels[label.lower()] = {
            key: value
            for key, value in row.items()
            if key not in ("task_id", "project", "timed_out")
        }
    return {
        "state": pairs.pair_state(pair, states),
        "picked": pair["pick"] is not None,
        "pick": pair["pick"],
        "decided_by": pair["decided_by"],
        **labels,
    }


class _WaitRefError(Exception):
    pass


def _lookup_wait_ref(ledger: Ledger, ref: str) -> tuple[str, str]:
    guidance = "expected run id, task id (short id or <project-key>:<id>), or unique run prefix"
    if ledger.get_run(ref):
        return "run", ref
    tasks = [
        task
        for task in ledger.list_tasks()
        if (task["task_id"] == ref if ":" in ref else task["id"] == ref)
    ]
    if len(tasks) > 1:
        matches = ", ".join(sorted(str(task["task_id"]) for task in tasks))
        raise _WaitRefError(f"ambiguous task id: {ref}; matches: {matches}; {guidance}")
    if tasks:
        return "task", str(tasks[0]["task_id"])
    runs = sorted(
        str(run["run_id"]) for run in ledger.list_runs() if str(run["run_id"]).startswith(ref)
    )
    if len(runs) > 1:
        raise _WaitRefError(f"ambiguous run prefix: {ref}; matches: {', '.join(runs)}; {guidance}")
    if runs:
        return "run", runs[0]
    raise _WaitRefError(f"unknown ref: {ref}; {guidance}")


def _resolve_wait_ref(
    ledger: Ledger, ref: str, *, as_json: bool, error_code: int = EXIT_VALIDATION
) -> tuple[str, str]:
    try:
        return _lookup_wait_ref(ledger, ref)
    except _WaitRefError as exc:
        _fail(str(exc), as_json=as_json, code=error_code)


@contextmanager
def _wait_ledger_read(ref: str, *, as_json: bool) -> Iterator[None]:
    try:
        yield
    except (OSError, sqlite3.Error, ValueError) as exc:
        _fail(f"{ref}: cannot read ledger: {exc}", as_json=as_json, code=EXIT_VALIDATION)
    except _WaitRefError as exc:
        _fail(str(exc), as_json=as_json, code=EXIT_VALIDATION)


def _awaiting_rows(ledger: Ledger, data_dir: Path) -> list[dict[str, Any]]:
    rows = []
    for run in ledger.list_runs(status="awaiting_approval"):
        pending = _pending_kind(ledger, str(run["run_id"]))
        task = ledger.get_task(run["task_id"])
        reworks = ledger.reworks(str(run["run_id"]))
        history = {}
        if reworks:
            count = coordinator_reworks(reworks)
            history = {
                "rework_rounds": len(reworks),
                "reworks": reworks,
                "coordinator_reworks": count,
                "rethink_task": count >= REWORK_TRIPWIRE,
            }
        scope = pending_scope_request(ledger, str(run["run_id"]))
        rows.append(
            {
                "run_id": run["run_id"],
                "task": run["task_id"],
                "project": run["project"],
                "id": task["id"] if task else None,
                "title": task["title"] if task else None,
                "pending": pending,
                **({"scope_request": scope} if scope else {}),
                **history,
                "verdict": run["verdict"],
                "cost_usd": round(float(run["cost_usd"] or 0.0), 4),
                "worktree": run["worktree_path"],
                "branch": run["branch_name"],
                "base_commit": run["base_commit"],
                "origin": run_origin(str(run["run_id"]), data_dir),
                **pair_field(ledger, str(run["run_id"])),
            }
        )
    return rows


def _origin_suffix(origin: Any) -> str:
    if not isinstance(origin, dict):
        return ""
    return f" (origin: {origin['kind']}:{origin['session'][:8]})"


def _verify_hints(ledger: Ledger, run_id: str) -> list[str]:
    """The environment hints from the run's reported verify results, once each."""
    results = reported_verify_results(ledger, run_id)
    return list(dict.fromkeys(hint for result in results for hint in result.get("hints", [])))


def _quota_wait_text(parked: dict[str, Any]) -> str:
    local = datetime.fromtimestamp(float(parked["until"])).strftime("%Y-%m-%d %H:%M")
    return f"waiting for {parked['provider']} quota until {local}"


def status(
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Queue depth, running runs, approvals, failures and provider spend."""
    base = _data_dir(data_dir)
    ledger = Ledger(default_db_path(base), upgrade=False)
    now = time.time()
    payload = build_status(ledger, now, load_config(), base)
    path = write_status_atomic(payload, status_path(base))
    queue: dict[str, int] = {}
    for task in ledger.list_tasks():
        task_status = str(task["status"])
        if task_status in ("draft", "reported", "dropped"):
            continue
        queue[task_status] = queue.get(task_status, 0) + 1
    ended: dict[str, list[dict[str, Any]]] = {"failed": [], "landed": []}
    for lane, rows in ended.items():
        for r in ended_since(ledger, lane, now - 24 * 3600):
            task_row = ledger.get_task(r["task_id"])
            rows.append(
                {
                    "run_id": r["run_id"],
                    "task": r["task_id"],
                    "project": r["project"],
                    "id": task_row["id"] if task_row else None,
                    "title": task_row["title"] if task_row else None,
                    "origin": run_origin(str(r["run_id"]), base),
                    **(
                        {
                            "reason": blinding.failure_reason(ledger, r),
                            "hints": _verify_hints(ledger, str(r["run_id"])),
                        }
                        if lane == "failed"
                        else {}
                    ),
                    "ended_at": _iso(r["ended_at"]),
                    **pair_field(ledger, str(r["run_id"])),
                }
            )
    full = {
        **payload,
        "queue": queue,
        "awaiting": _awaiting_rows(ledger, base),
        "failed": ended["failed"],
        "landed": ended["landed"],
        "status_path": str(path),
    }
    if as_json:
        typer.echo(json.dumps(full))
        return

    paused = payload["paused"]
    pause_text = f"[yellow]paused ({paused['reason']})[/yellow]" if paused else "not paused"
    depth = ", ".join(f"{k} {v}" for k, v in sorted(queue.items())) or "empty"
    spend = (
        ", ".join(f"{name} ${windows['5h']:.4f}/5h" for name, windows in payload["spend"].items())
        or "$0/5h"
    )
    usage_line = usage_summary(payload["usage"], payload["routing"]["headroom"])
    console.print(
        f"[bold]Queue:[/bold] {depth} — {pause_text} — spend {spend} — "
        f"failed (24h) {payload['failed_24h_count']}",
        soft_wrap=True,
    )
    if payload["drafts"]:
        drafts = ", ".join(f"{project} {count}" for project, count in payload["drafts"].items())
        console.print(f"[bold]Drafts:[/bold] {drafts}", soft_wrap=True)
    if usage_line:
        console.print(f"[bold]Usage:[/bold] {usage_line}", soft_wrap=True)
    for item in payload["never_startable"]:
        console.print(
            f"[bold red]Never starts:[/bold red] {item['task_id']}: {item['text']}", soft_wrap=True
        )
    for name, hold in payload["held_providers"].items():
        local = datetime.fromtimestamp(float(hold["until"])).strftime("%Y-%m-%d %H:%M")
        manual = hold.get("manual") is True
        suffix = ""
        if manual:
            detail = hold["detail"]
            suffix = f" (manual: {escape(detail)})" if detail else " (manual)"
        console.print(
            f"[yellow]Provider held:[/yellow] {name} until {local}{suffix}",
            soft_wrap=True,
            emoji=not manual,
        )
    for line in subscription_warnings(load_config(), payload["usage"]):
        console.print(f"[yellow]{line}[/yellow]", soft_wrap=True)
    worker = payload["worker"]
    if worker["state"] != "none":
        console.print(f"[bold]Worker:[/bold] {escape(_worker_text(worker))}", soft_wrap=True)
        for error in worker.get("errors") or []:
            text = f"{error['project']} ({error['stage']}): {error['error']}"
            console.print(f"[red]Project error:[/red] {escape(text)}", soft_wrap=True)
    for scout_row in payload["scouts"]["pending"]:
        reason = scout_row["wait_reason"] or "ready"
        console.print(
            f"Scout pending: {scout_row['project']} lens={scout_row['lens']} ({reason})",
            markup=False,
            soft_wrap=True,
        )
    for scout_row in payload["scouts"]["running"]:
        console.print(
            f"Scout running: {scout_row['project']} {str(scout_row['scout_id'])[:8]} lens={scout_row['lens']}",
            markup=False,
            soft_wrap=True,
        )
    idle_scouts = payload["scouts"]["idle"]
    if idle_scouts["enabled"]:
        for row in idle_scouts["projects"]:
            reason = row["wait_reason"]
            state = (
                f"ready (next lens {row['next_lens']})" if reason is None else f"waiting ({reason})"
            )
            console.print(f"Idle scout: {row['project']} {state}", markup=False, soft_wrap=True)
    for job in payload["batches"]["active"]:
        job_id = job["job_id"]
        if job["status"] == "running":
            line = (
                f"Batch running: {job_id} {job['items_done']}/{job['items_total']} items "
                f"${job['cost_usd']:.4f} {job['model']}"
            )
        elif job["status"] == "queued":
            line = f"Batch queued: {job_id} {job['items_total']} items ({job['wait_reason'] or 'ready'})"
        else:
            next_step = (
                "resumes by itself"
                if job["pause_kind"] in _BATCH_AUTO_RESUME_KINDS
                else f"helmraiser batch resume {job_id}"
            )
            line = f"Batch paused: {job_id} ({job['pause_reason'] or '-'}); {next_step}"
        console.print(line, markup=False, soft_wrap=True)
    if payload["running"]:
        table = Table(title="Running")
        for column in ("run_id", "task", "stage", "iter", "cost", "min"):
            table.add_column(column)
        for run in payload["running"]:
            table.add_row(
                str(run["run_id"])[:8],
                str(run["task"]),
                str(run["stage"] or "-"),
                str(run["iteration"]),
                f"{run['cost_usd']:.4f}",
                str(run["minutes"]),
            )
        console.print(table)
    else:
        console.print("[bold]Running:[/bold] none")
    for run in payload["resuming"]:
        suffix = ""
        if run.get("parked") is not None:
            suffix += ", " + escape(_quota_wait_text(run["parked"]))
        if run["held_by"] is not None:
            suffix += ", waiting: " + escape(held_task_text(run["task"], run["held_by"]))
        console.print(
            f"[bold]Resuming:[/bold] {str(run['run_id'])[:8]} {run['task']} at {run['stage']}{suffix}",
            soft_wrap=True,
        )
    for item in payload["held"]:
        console.print(
            f"[yellow]Held:[/yellow] {escape(held_task_text(item['task_id'], item))}",
            soft_wrap=True,
        )
    for item in worker.get("skips") or []:
        text = f"{item['task_id']}: {item['reason']}"
        console.print(f"Skipped: {escape(text)}", soft_wrap=True, emoji=False)
    if full["awaiting"]:
        table = Table(title="Awaiting your approval")
        for column in ("run_id", "task", "pending", "verdict", "cost"):
            table.add_column(column)
        for row in full["awaiting"]:
            table.add_row(
                str(row["run_id"]),
                str(row["task"]) + _origin_suffix(row["origin"]),
                str(row["pending"]) + (f" (pair {row['pair']['label']})" if "pair" in row else ""),
                str(row["verdict"] or "-"),
                f"{row['cost_usd']:.4f}",
            )
        console.print(table)
        for row in full["awaiting"]:
            if "scope_request" in row:
                request = row["scope_request"]
                console.print(
                    f"  scope request {str(row['run_id'])[:8]}: {', '.join(request['paths'])} — "
                    f"{request['reason'] or '(no reason given)'}",
                    markup=False,
                    soft_wrap=True,
                )
        console.print("  next: helmraiser approve <run> (or reject)", markup=False)
        for task_id in dict.fromkeys(
            row["pair"]["task_id"]
            for row in full["awaiting"]
            if "pair" in row and row["pair"]["awaiting_pick"]
        ):
            console.print(
                f'  pair awaiting pick: helmraiser pick {task_id} X|Y|tie --reason "<why>" '
                '--judge "<who>"',
                markup=False,
                soft_wrap=True,
            )
        # Not for an arm of an unpicked pair: its rework waits for the pick.
        offer_rework = False
        for row in full["awaiting"]:
            if row["pending"] != "merge" or ("pair" in row and not row["pair"]["picked"]):
                continue
            hint = rethink_hint(str(row["run_id"]), row.get("coordinator_reworks", 0))
            if hint is None:
                offer_rework = True
            else:
                console.print(f"  rethink {row['run_id']}: {hint}", markup=False, soft_wrap=True)
        if offer_rework:
            console.print(
                '  merge rework: helmraiser rework <run> --note "<feedback>"', markup=False
            )
    for item in payload["reworks"]:
        label = "Reworked (24h)" if item["status"] in TERMINAL_RUN_STATUSES else "Rework"
        console.print(
            f"{label}: {item['run_id']} {item['task']} ({item['status']}) — "
            f"{item['rework_rounds']} round(s)",
            markup=False,
            soft_wrap=True,
        )
        for request in item["reworks"]:
            console.print(
                f"  round {request['round']} note:\n{request['note']}", markup=False, soft_wrap=True
            )
    for row in ended["failed"]:
        console.print(
            f"[red]failed[/red] {str(row['run_id'])[:8]} {row['task']}: {row['reason']}",
            soft_wrap=True,
        )
    console.print(f"[dim]status.json: {path}[/dim]", soft_wrap=True)


def _worker_text(worker: dict[str, Any]) -> str:
    """``running (pid 12, 1 of 2 runs, code 30f784a)``, ``exited (error: …)``."""
    if worker["state"] == "running":
        runs = (
            f", {len(worker.get('children') or [])} of {worker['max_parallel_runs']} runs"
            if "max_parallel_runs" in worker
            else ""
        )
        code = worker.get("code")
        if isinstance(code, dict) and code.get("commit"):
            runs += f", code {str(code['commit'])[:7]}"
        return f"running (pid {worker['pid']}{runs})"
    ended = worker.get("exit")
    return f"exited ({exit_text(ended)})" if isinstance(ended, dict) else "exited"


# ── report ────────────────────────────────────────────────────────────


def stats(
    since: str = typer.Option("7d", "--since", help="Window: 24h, 7d, 30d, 90d or all"),
    project: Path | None = typer.Option(None, "--project"),
    as_json: bool = typer.Option(False, "--json"),
    data_dir: Path | None = typer.Option(None, "--data-dir"),
) -> None:
    """Read-only run, review, cost, latency, scout-funnel and idle maintenance stats."""
    from helmraiser.loop.stats import WINDOWS, build_stats, render_stats

    if since not in WINDOWS:
        _fail(
            "--since must be one of: " + ", ".join(WINDOWS), as_json=as_json, code=EXIT_VALIDATION
        )
    try:
        with open_ledger(data_dir, read_only=True) as ledger:
            data = build_stats(
                ledger, since, str(project.expanduser().resolve()) if project else None
            )
    except (OSError, sqlite3.Error, ValueError) as exc:
        _fail(f"cannot read ledger: {exc}", as_json=as_json, code=EXIT_ERROR)
    if as_json:
        typer.echo(json.dumps(data))
    else:
        typer.echo(render_stats(data))


def report(
    since: str = typer.Option("24h", "--since", help="Window: 24h, 7d or 30d"),
    models: bool = typer.Option(False, "--models", help="Add the model efficiency table"),
    by: str = typer.Option(
        "model",
        "--by",
        help=(
            "With --models, group by implement model (model), whole model setup "
            "(setup: plan, implement, fallback and review), or implement model, task size, "
            "risk and pool control (pool)"
        ),
    ),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Morning report: Landed, Awaiting your approval, Failed, Cost (markdown)."""
    try:
        seconds = parse_since(since)
    except ValueError as exc:
        _fail(str(exc), as_json=as_json, code=EXIT_VALIDATION)
    if by not in REPORT_GROUPINGS:
        _fail(
            f"--by must be one of {', '.join(REPORT_GROUPINGS)}",
            as_json=as_json,
            code=EXIT_VALIDATION,
        )
    if by != "model" and not models:
        _fail("--by needs --models", as_json=as_json, code=EXIT_VALIDATION)
    config = load_config()
    ledger = open_ledger(data_dir)
    data = build_report(ledger, _data_dir(data_dir), seconds, config=config)
    if models:
        data["models"] = build_model_report(
            ledger, _data_dir(data_dir), seconds, config=config, by=by
        )
    if as_json:
        typer.echo(json.dumps({"since": since, **data}))
    else:
        text = render_report(data, since)
        if models:
            text += render_models_section(data["models"], by=by)
        typer.echo(text)


# ── wait ──────────────────────────────────────────────────────────────


def _print_wait_result(row: dict[str, Any]) -> None:
    if "pair" in row and not row["pair"]["picked"]:
        console.print(f"{row['status']} {row['task_id']} pair X, Y", markup=False, soft_wrap=True)
    else:
        console.print(
            f"{row['status']} {row['task_id']} run {row['run_id'] or '-'} — "
            f"${row['cost_usd'] or 0.0:.4f}",
            markup=False,
        )
    for key, label in (
        ("failure_reason", "reason"),
        ("pending", "pending"),
        ("branch_name", "branch"),
        ("pr_url", "pr"),
        ("verdict", "review"),
    ):
        if row[key]:
            console.print(f"  {label}: {row[key]}", markup=False)
    if "parked" in row:
        console.print(f"  {_quota_wait_text(row['parked'])}", markup=False, soft_wrap=True)
    if "scope_request" in row:
        request = row["scope_request"]
        console.print(
            f"  scope request {str(row['run_id'])[:8]}: {', '.join(request['paths'])} — "
            f"{request['reason'] or '(no reason given)'}",
            markup=False,
        )
    pair = row.get("pair")
    if pair is not None:
        picked = f" {pair['pick']} ({pair['decided_by']})" if pair["picked"] else ""
        console.print(f"  pair: {pair['state'].replace('_', ' ')}{picked}", markup=False)
        for label in pairs.LABELS:
            arm = pair[label.lower()]
            outcome = f"awaiting {arm['pending']} approval" if arm["pending"] else arm["status"]
            if arm["failure_reason"]:
                outcome += f" ({arm['failure_reason']})"
            console.print(
                f"  {label}: {outcome} — review {arm['verdict'] or '-'} — "
                f"${arm['cost_usd']:.4f} — run {arm['run_id']}",
                markup=False,
                soft_wrap=True,
            )
            if "parked" in arm and not pair["picked"]:
                console.print(
                    f"    {_quota_wait_text(arm['parked'])}", markup=False, soft_wrap=True
                )
            if "scope_request" in arm:
                request = arm["scope_request"]
                console.print(
                    f"    scope request: {', '.join(request['paths'])} — "
                    f"{request['reason'] or '(no reason given)'}",
                    markup=False,
                    soft_wrap=True,
                )
    if pair is not None and not pair["picked"]:
        # An unpicked pair has no run of its own to approve: the next step is the pair's.
        steps = {
            "awaiting_pick": _pick_steps(row["task_id"]),
            "needs_approval": "helmraiser approve <run> (or reject) for the arm that awaits it",
            "failed": f"helmraiser retry {row['task_id']}",
        }
        if pair["state"] in steps:
            console.print(f"  next: {steps[pair['state']]}", markup=False, soft_wrap=True)
    elif row["status"] == "awaiting_approval":
        console.print(f"  next: helmraiser approve {row['run_id']} (or reject)", markup=False)
        if row["pending"] == "merge":
            hint = rethink_hint(row["run_id"], row["coordinator_reworks"])
            if hint is not None:
                console.print(f"  next: {hint}", markup=False, soft_wrap=True)
    if row["timed_out"]:
        typer.echo("Timed out waiting for the requested condition.", err=True)


def _print_batch_wait_result(row: dict[str, Any]) -> None:
    console.print(
        f"{row['status']} {row['job_id']} — {row['items_done']}/{row['items_total']} items, "
        f"${row['cost_usd']:.4f}",
        markup=False,
        soft_wrap=True,
    )
    reason = row["pause_reason"] or row["error"]
    if reason:
        console.print(f"  reason: {reason}", markup=False, soft_wrap=True)
    if row["status"] == "paused" and row["pause_kind"] not in _BATCH_AUTO_RESUME_KINDS:
        console.print(
            f"  next: helmraiser batch resume {row['job_id']}", markup=False, soft_wrap=True
        )


def _wait_batch_job(
    ledger: Ledger,
    job_id: str,
    *,
    until: str,
    deadline: float | None,
    interval: float,
    as_json: bool,
) -> NoReturn:
    while True:
        with ledger.read_snapshot():
            job = ledger.get_batch_job(job_id)
            if job is None:
                _fail(f"{job_id}: batch job no longer exists", as_json=as_json, code=2)
            status = job["status"]
            met = status in BATCH_TERMINAL or (
                until == "attention"
                and status == "paused"
                and job["pause_kind"] not in _BATCH_AUTO_RESUME_KINDS
            )
            remaining = deadline - time.monotonic() if deadline is not None else None
            timed_out = not met and remaining is not None and remaining <= 0
            row = None
            if met or timed_out:
                row = batch_payload(ledger, ledger.db_path.parent, job_id)
                row["timed_out"] = timed_out
        if row is not None:
            if as_json:
                typer.echo(json.dumps(row))
            else:
                _print_batch_wait_result(row)
            raise typer.Exit(124 if timed_out else (1 if status in ("failed", "cancelled") else 0))
        time.sleep(min(interval, remaining) if remaining is not None else interval)


def wait(
    ref: str = typer.Argument(..., help="Batch job id, run id, task id, or unique run prefix"),
    until: str = typer.Option("attention", "--until", help="Wait for attention or end"),
    timeout: str | None = typer.Option(None, "--timeout", help="Maximum seconds to wait"),
    interval: str = typer.Option("10", "--interval", help="Poll interval in seconds (at least 1)"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Wait silently until a run or batch job needs its owner or has ended (ledger reads only).
    A task with an unpicked pair is waited for as one: until both of its runs can be
    picked or have failed, or one awaits a plan or scope approval."""
    try:
        if until not in ("attention", "end"):
            _fail(f"{ref}: --until must be attention or end", as_json=as_json, code=2)
        durations: dict[str, float] = {}
        for option, value, minimum in (("timeout", timeout, 0), ("interval", interval, 1)):
            if value is None:
                continue
            try:
                seconds = float(value)
            except ValueError:
                seconds = float("nan")
            if not math.isfinite(seconds) or seconds < minimum:
                _fail(
                    f"{ref}: --{option} must be finite and at least {minimum} seconds",
                    as_json=as_json,
                    code=2,
                )
            durations[option] = seconds
        deadline = time.monotonic() + durations["timeout"] if timeout is not None else None
        with _wait_ledger_read(ref, as_json=as_json):
            ledger = open_ledger(data_dir, read_only=True)
        with ledger:
            if JOB_ID_PATTERN.fullmatch(ref):
                if not ledger.batches_available:
                    _fail(
                        f"{ref}: upgrade_pending: {ledger.upgrade_pending}", as_json=as_json, code=2
                    )
                try:
                    if ledger.get_batch_job(ref) is not None:
                        _wait_batch_job(
                            ledger,
                            ref,
                            until=until,
                            deadline=deadline,
                            interval=durations["interval"],
                            as_json=as_json,
                        )
                except (OSError, sqlite3.Error, ValueError) as exc:
                    _fail(f"{ref}: cannot read ledger: {exc}", as_json=as_json, code=2)
            with _wait_ledger_read(ref, as_json=as_json):
                kind, canonical_id = _lookup_wait_ref(ledger, ref)
            history: set[str] = set()
            if kind == "task":
                # A worker may claim the task between these reads. Its new run
                # must not be excluded as history after observing queued.
                with _wait_ledger_read(ref, as_json=as_json), ledger.read_snapshot():
                    task = ledger.get_task(canonical_id)
                    assert task is not None
                    if task["status"] == "queued":
                        history = {
                            str(run["run_id"]) for run in ledger.list_runs(task_id=canonical_id)
                        }
            stop_statuses = TERMINAL_RUN_STATUSES
            if until == "attention":
                stop_statuses = stop_statuses | PARKED_RUN_STATUSES
            while True:
                # One snapshot per poll: a pick must not land between the reads of a
                # pair and of its runs.
                with _wait_ledger_read(ref, as_json=as_json), ledger.read_snapshot():
                    task_id, task_status = canonical_id, "queued"
                    pair: dict[str, Any] | None = None
                    states: dict[str, pairs.Arm] | None = None
                    if kind == "run":
                        run = ledger.get_run(canonical_id)
                        if run is None:
                            raise _WaitRefError(f"{ref}: run no longer exists")
                    else:
                        task = ledger.get_task(canonical_id)
                        if task is None:
                            raise _WaitRefError(f"{ref}: task no longer exists")
                        task_status = str(task["status"])
                        runs = [
                            r
                            for r in ledger.list_runs(task_id=canonical_id)
                            if r["run_id"] not in history
                        ]
                        run = max(runs, key=lambda r: (r["started_at"], r["run_id"]), default=None)
                        if run is None and task_status != "queued":
                            raise _WaitRefError(f"{ref}: task in status {task_status} has no run")
                        # The task is the unit of a pair: an unpicked pair is waited
                        # for as one, a picked pair as the run its pick chose.
                        pair = ledger.pair_for_run(str(run["run_id"])) if run else None
                        states = pairs.arms(ledger, pair) if pair is not None else None
                    if pair is not None and states is not None and pair["pick"] is None:
                        run = None
                        met = (
                            all(a.run["status"] in TERMINAL_RUN_STATUSES for a in states.values())
                            if until == "end"
                            else pairs.pair_state(pair, states) != "under_way"
                        )
                    else:
                        if pair is not None and states is not None:
                            chosen = pairs.picked_arm(pair, states)
                            run = chosen.run if chosen is not None else run
                        met = run is not None and run["status"] in stop_statuses
                    remaining = deadline - time.monotonic() if deadline is not None else None
                    timed_out = not met and remaining is not None and remaining <= 0
                    row = None
                    if met or timed_out:
                        row = _wait_run_row(ledger, run, task_id, task_status, timed_out=timed_out)
                        if pair is not None and states is not None:
                            row["pair"] = _wait_pair(ledger, pair, states)
                if row is not None:
                    if as_json:
                        typer.echo(json.dumps(row))
                    else:
                        _print_wait_result(row)
                    # An unpicked pair has failed when both of its runs have, whatever
                    # its task's status says.
                    failed = (
                        row["status"] in ("failed", "aborted")
                        or row.get("pair", {}).get("state") == "failed"
                    )
                    raise typer.Exit(124 if timed_out else (1 if failed else 0))
                delay = durations["interval"]
                time.sleep(min(delay, remaining) if remaining is not None else delay)
    except KeyboardInterrupt:
        raise typer.Exit(130) from None


# ── log ───────────────────────────────────────────────────────────────


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat() if ts else None


def summarize_payload(event_type: str, payload: dict[str, Any]) -> str:
    """One line per event for the human timeline."""
    text: str
    if event_type == "message_end" and isinstance(payload.get("message"), dict):
        message = payload["message"]
        role = message.get("role", "?")
        content = message.get("content")
        if (
            role == "toolResult"
            and isinstance(content, dict)
            and content.get("omitted") is True
            and "text_chars" in content
            and "images" in content
        ):
            text = f"toolResult: ({content['text_chars']} chars, {content['images']} images)"
        else:
            parts = [
                c.get("text", "")
                for c in content or []
                if isinstance(c, dict) and c.get("type") == "text"
            ]
            text = f"{role}: " + " ".join(parts).strip()
    elif event_type == "tool_execution_start":
        args = payload.get("args")
        text = f"{payload.get('toolName', '?')} {json.dumps(args, default=str) if args else ''}"
    elif event_type == "tool_execution_end":
        text = f"{payload.get('toolName', '?')} {'error' if payload.get('isError') else 'ok'}"
    elif (
        event_type == "routing"
        and payload.get("lever") in ("plan", "implement")
        and "from" in payload
        and "to" in payload
    ):
        text = format_dispatch_decision(payload)
    elif (
        event_type == "handed_back"
        and isinstance(payload.get("scope"), dict)
        and "declined" in payload["scope"]
    ):
        scope = payload["scope"]
        text = f"scope request declined ({', '.join(scope['declined'])}): {scope['note']}"
    elif event_type == "scope_line_ignored":
        text = str(payload.get("line", ""))
    elif event_type == "landed_outside":
        reason = f" ({payload['failure_reason']})" if payload.get("failure_reason") else ""
        text = (
            f"{str(payload.get('commit'))[:12]} was {payload.get('previous_status')}{reason}: "
            f"{payload.get('note')}"
        )
    elif event_type == "run_parked":
        text = f"{payload['stage']}: {_quota_wait_text(payload)} ({payload['reason']})"
    elif event_type == "iteration_start":
        text = f"n={payload.get('n')} attempt={payload.get('attempt')} model={payload.get('model')}"
    elif event_type == "verify_result":
        results = payload.get("results") or []
        marks = ", ".join(
            f"{r.get('name')}={'pass' if r.get('passed') else 'FAIL'}" for r in results
        )
        text = f"passed={payload.get('passed')} {marks}"
    elif event_type == "budget_exceeded" and "limit_source" in payload:
        text = (
            f"{payload.get('kind')}: {payload['iterations']} used, limit {payload['limit']} "
            f"({payload['limit_source']}), cost_usd={round(payload['cost_usd'], 4)}, "
            f"minutes={round(payload['minutes'], 2)}"
        )
    else:
        text = ", ".join(
            f"{k}={json.dumps(v, default=str)}" for k, v in payload.items() if k != "type"
        )
    text = " ".join(text.split())
    return text if len(text) <= SUMMARY_WIDTH else text[: SUMMARY_WIDTH - 1] + "…"


def format_event(event: dict[str, Any]) -> str:
    stamp = datetime.fromtimestamp(float(event["ts"]), tz=UTC).strftime("%H:%M:%S")
    return (
        f"{stamp} {event['id']:>6} {event['source']:<8} {(event['stage'] or '-'):<9} "
        f"{event['type']:<22} {summarize_payload(str(event['type']), event['payload'])}"
    )


def log(
    run: str = typer.Argument(..., help="Run id (or unique prefix)"),
    follow: bool = typer.Option(
        False, "--follow", "-f", help="Poll until the run is terminal or awaiting approval"
    ),
    since_id: int = typer.Option(0, "--since-id", help="Only events with id > N"),
    event_types: list[str] = typer.Option(
        [], "--type", help="Only this exact event type; repeatable"
    ),
    no_session: bool = typer.Option(
        False, "--no-session", help="Exclude pi session events (source: pi)"
    ),
    interval: float = typer.Option(2.0, "--interval", help="Poll interval for --follow (s)"),
    as_json: bool = typer.Option(False, "--json", help="JSONL, one event per line"),
    reveal: bool = typer.Option(False, "--reveal", help=REVEAL_HELP),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Print a run's ledger events as a timeline (or JSONL with --json).

    Repeat --type to match any of the exact types listed. --no-session excludes
    pi session events by source.

    Until its pair is picked, a paired run's events show ``hidden`` for its arm,
    models and provider, and for everything a pi session recorded but the event's type.
    Discarded-fix events hide their details apart from round numbers and nulls.
    """
    ledger = open_ledger(data_dir)
    row = _find_run(ledger, run, as_json=as_json)
    run_id = str(row["run_id"])
    blind = _blind(ledger, row, reveal=reveal)
    types = tuple(event_types)
    exclude_sources = ("pi",) if no_session else ()
    last = since_id
    while True:
        for event in ledger.events(
            run_id, since_id=last, types=types, exclude_sources=exclude_sources
        ):
            last = int(event["id"])
            if blind is not None:
                if event["type"] in FIX_EVENTS:
                    event = {
                        **event,
                        "payload": {
                            key: (
                                value
                                if value is None or (key == "round" and type(value) is int)
                                else blinding.HIDDEN
                            )
                            for key, value in event["payload"].items()
                        },
                    }
                else:
                    event = blind.event(event)
            typer.echo(json.dumps(event, default=str) if as_json else format_event(event))
        if not follow:
            return
        current = ledger.get_run(run_id) or row
        if current["status"] in TERMINAL_RUN_STATUSES or current["status"] == "awaiting_approval":
            return
        time.sleep(interval)


# ── show ──────────────────────────────────────────────────────────────


def _snapshot_budget(
    ledger: Ledger, row: dict[str, Any], data_dir: Path, config: dict[str, Any]
) -> tuple[Budget | None, str | None]:
    """The budget of the run's own task snapshot: its run directory's ``task.md``, else the
    ledger's copy. Never the source file, which may have changed since."""
    task_row = ledger.get_task(str(row["task_id"]))
    source = Path(str(task_row["source_path"])) if task_row else Path(str(row["task_id"]))
    try:
        text = RunDir(str(row["run_id"]), data_dir).task_md.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        if task_row is None:
            return None, "task snapshot unreadable: the run's task is not in the ledger"
        text = str(task_row["snapshot"])
    try:
        return parse_task(text, source, config).budget, None
    except (ValueError, OSError) as exc:
        return None, f"task snapshot unreadable: {exc}"


def _format_host_event(kind: str, payload: dict[str, Any]) -> str:
    if kind == "host_fallback":
        return f"{payload.get('kind')} ran locally: {payload.get('reason')}"
    if kind == "host_setup_failed":
        return f"setup failed on {payload.get('host')}, ran locally"
    label = payload.get("log_prefix") or payload.get("kind")
    line = f"{label} on {payload.get('host')}"
    seconds = payload.get("seconds")
    if isinstance(seconds, (int, float)):
        line += f" {seconds:.1f}s"
    timings = payload.get("timings")
    if isinstance(timings, dict):
        phases = [
            f"{phase} {duration:.1f}s"
            for phase in ("sync", "setup", "services", "steps")
            if isinstance(duration := timings.get(phase), (int, float))
        ]
        if phases:
            line += f" ({', '.join(phases)})"
    return line


def _show_hosts(
    ledger: Ledger, run_id: str, blind: Blind | None, *, host_text: bool
) -> list[dict[str, Any] | str]:
    result: list[dict[str, Any] | str] = []
    for event in ledger.events(run_id, types=("host_batch", "host_fallback", "host_setup_failed")):
        if blind is not None:
            event = blind.event(event)
        kind, payload = event["type"], event["payload"]
        result.append(
            _format_host_event(kind, payload)
            if host_text
            else {
                "type": kind,
                **{
                    key: payload.get(key)
                    for key in ("host", "kind", "log_prefix", "seconds", "timings", "reason")
                },
            }
        )
    return result


def build_show(
    ledger: Ledger,
    row: dict[str, Any],
    data_dir: Path,
    now: float,
    blind: Blind | None = None,
    *,
    host_text: bool = False,
) -> dict[str, Any]:
    """One run's state, setup and limits, read only. The cost estimate comes from the
    first start, or the snapshot for older runs. The time and iteration budgets come
    from the snapshot; the cost threshold is global, shifted by the most recent retry
    or rework. ``blind`` hides the setup of an unpicked arm."""
    run_id = str(row["run_id"])
    setup = blinding.hidden_setup() if blind is not None else blinding.recorded_setup(ledger, row)
    paired = ledger.pair_for_run(run_id)
    pair = (
        {"pair": {**(pairs.run_pair(ledger, run_id) or {}), "unblinded": paired["unblinded"]}}
        if paired is not None
        else {}
    )
    reworks = ledger.reworks(run_id)
    count = coordinator_reworks(reworks)
    budget = None
    cost_limit = None
    warning: str | None
    try:
        config = load_config()
    except (ValueError, OSError) as exc:
        warning = f"global config unreadable: {exc}"
    else:
        budget, warning = _snapshot_budget(ledger, row, data_dir, config)
        ceiling = float(config.get("run_cost_ceiling_usd", DEFAULT_RUN_COST_CEILING_USD))
        cost_limit = round(effective_run_cost_limit(ledger, run_id, ceiling), 4)

    iterations_used = len(ledger.iterations(run_id))
    limit: int | None = None
    limit_source: str | None = None
    if budget is not None:
        # A reviewer park pauses the current segment; it does not reset its ceiling.
        resume_events = [
            event
            for event in ledger.events(run_id, types=("run_resume", "handed_back"))
            if not (event["type"] == "run_resume" and event["payload"].get("from") == "park")
        ]
        limit, limit_source = iteration_limit(budget.max_iterations, reworks, resume_events)

    segments = ledger.events(run_id, types=("run_start", "run_resume", "run_end"))
    recorded = recorded_run_estimate(segments)
    cost_estimate = budget.max_cost_usd if budget is not None else None
    if recorded is not None:
        cost_estimate = recorded.cost_usd
    latest_start = next(
        (event for event in reversed(segments) if event["type"] == "run_start"), None
    )
    minutes_used = completed_active_minutes(
        segments, started_at=float(row["started_at"]), ended_at=row["ended_at"]
    )
    if row["status"] == "running" and segments and segments[-1]["type"] != "run_end":
        minutes_used += max(0.0, now - float(segments[-1]["ts"])) / 60

    pending = ledger.pending_approval(run_id)
    outside = ledger.events(run_id, types=("landed_outside",))
    # A rework replaces the PR head, so a land attempt before it no longer applies.
    lands = ledger.events(run_id, types=("land", "rework_requested"))
    lands = lands if not lands or lands[-1]["type"] == "land" else []
    reviews = ledger.events(run_id, types=("review_verdict",))
    severe_approvals = approvals_over_severe(ledger.approvals(run_id), reviews)
    latest_override = severe_approvals[-1] if severe_approvals else None
    worktree = row["worktree_path"]
    return {
        "run_id": run_id,
        "task_id": row["task_id"],
        "project": row["project"],
        "status": row["status"],
        "stage": row["stage"],
        "failure_reason": (
            blind.text(row["failure_reason"]) if blind is not None else row["failure_reason"]
        ),
        "verdict": row["verdict"],
        **pair,
        "models": setup["models"],
        "arm": setup["arm"],
        "policy": row["policy"],
        "delivery": row["delivery"],
        "base_branch": row["base_branch"],
        "base_commit": row["base_commit"],
        "head_commit": row["head_commit"],
        "branch_name": row["branch_name"],
        "pr_url": row["pr_url"],
        "worktree_path": worktree,
        "worktree_exists": bool(worktree) and Path(str(worktree)).is_dir(),
        "hosts": _show_hosts(ledger, run_id, blind, host_text=host_text),
        "discarded_fixes": discarded_fixes(ledger, run_id) if blind is None else [],
        "verify_steps": latest_start["payload"].get("verify_steps") if latest_start else None,
        "started_at": _iso(row["started_at"]),
        "ended_at": _iso(row["ended_at"]),
        "pending_approval": pending["kind"] if pending else None,
        "approved_over_severe": (
            {
                "severe": latest_override["severe"],
                "note": latest_override["note"],
                "at": datetime.fromtimestamp(latest_override["decided_at"], tz=UTC).isoformat(),
            }
            if latest_override is not None
            else None
        ),
        "rework_rounds": len(reworks),
        "reworks": reworks,
        "coordinator_reworks": count,
        "rethink_task": count >= REWORK_TRIPWIRE,
        "landed_outside": (
            {"commit": outside[-1]["payload"]["commit"], "note": outside[-1]["payload"]["note"]}
            if outside
            else None
        ),
        "last_land": ({**lands[-1]["payload"], "at": _iso(lands[-1]["ts"])} if lands else None),
        "review": (
            {
                "verdict": reviews[-1]["payload"].get("verdict"),
                "findings": reviews[-1]["payload"].get("findings") or [],
            }
            if reviews
            else None
        ),
        "warnings": [warning] if warning else [],
        "limits": {
            "iterations": {"used": iterations_used, "limit": limit, "limit_source": limit_source},
            "cost_usd": {
                "used": round(float(row["cost_usd"] or 0.0), 4),
                "estimate": cost_estimate,
                "limit": cost_limit,
            },
            "minutes": {
                "used": round(minutes_used, 2),
                "limit": (
                    round(budget.max_minutes + sum(r["extra_minutes"] for r in reworks), 2)
                    if budget
                    else None
                ),
            },
        },
    }


SHOW_FIELDS: tuple[str, ...] = (
    "run_id",
    "task_id",
    "project",
    "status",
    "stage",
    "failure_reason",
    "verdict",
    "policy",
    "delivery",
    "base_branch",
    "base_commit",
    "head_commit",
    "branch_name",
    "started_at",
    "ended_at",
    "pending_approval",
)


def _print_show(data: dict[str, Any]) -> None:
    """Plain ``typer.echo`` lines, so a pipe never wraps them."""
    if data["pr_url"]:
        typer.echo(f"pr: {data['pr_url']}")
    for key in SHOW_FIELDS:
        if data[key] is not None:
            typer.echo(f"{key}: {data[key]}")
    if data["verify_steps"] is not None:
        names = [
            " ".join(step["name"].splitlines())
            + (" (project)" if step["source"] == "project" else "")
            for step in data["verify_steps"]
        ]
        typer.echo("verify_steps: " + ", ".join(names))
    if approval := data["approved_over_severe"]:
        note = approval["note"]
        reason = "no note" if note is None else f"note: {' '.join(note.split())}"
        typer.echo(f"approved_over_severe: {approval['severe']} severe finding(s), {reason}")
    if "pair" in data:
        pair = data["pair"]
        state = "picked" if pair["picked"] else "unpicked"
        typer.echo(
            f"pair: {pair['label']} of {pair['task_id']} ({state}"
            + (", unblinded)" if pair["unblinded"] else ")")
        )
    typer.echo(
        "models: " + " ".join(f"{stage}={model or '-'}" for stage, model in data["models"].items())
    )
    if data["arm"] is not None:
        typer.echo(f"arm: {_arm_text(data['arm']['name'], data['arm']['overrides'])}")
    if data["worktree_path"]:
        state = "exists" if data["worktree_exists"] else "missing"
        typer.echo(f"worktree_path: {data['worktree_path']} ({state})")
    for line in data["hosts"]:
        typer.echo(f"hosts: {line}")
    if data["rework_rounds"]:
        typer.echo(f"rework_rounds: {data['rework_rounds']}")
        typer.echo(f"coordinator_reworks: {data['coordinator_reworks']}")
        for request in data["reworks"]:
            typer.echo(f"  round {request['round']} note:\n{request['note']}")
    fixes = data["discarded_fixes"]
    for line in render_discarded_fixes(fixes):
        typer.echo(line)
    if any(fix["ref"] for fix in fixes):
        typer.echo(INSPECT_FIX_HINT)
    if data["pending_approval"] == "merge":
        hint = rethink_hint(data["run_id"], data["coordinator_reworks"])
        if hint is not None:
            typer.echo(f"next: {hint}")
    if data["landed_outside"]:
        landed = data["landed_outside"]
        typer.echo(f"landed_outside: {landed['commit']} {' '.join(str(landed['note']).split())}")
    if data["last_land"]:
        land = data["last_land"]
        text = (
            "merged"
            if land["result"] == "merged"
            else f"{land['result']} at {land['step']}: {' '.join(str(land['error']).split())}"
        )
        typer.echo(f"last_land: {text} ({land['at']})")
    limits = data["limits"]
    iterations = limits["iterations"]
    source = f" ({iterations['limit_source']})" if iterations["limit_source"] else ""
    typer.echo(
        f"iterations: {iterations['used']} of {_limit_text(iterations['limit'], 'd')}{source}"
    )
    cost = limits["cost_usd"]
    typer.echo(
        f"cost_usd: {cost['used']:.4f} (estimate {_limit_text(cost['estimate'], '.4f')}, "
        f"stops at {_limit_text(cost['limit'], '.4f')})"
    )
    minutes = limits["minutes"]
    typer.echo(f"minutes: {minutes['used']:.1f} of {_limit_text(minutes['limit'], '.1f')}")
    for warning in data["warnings"]:
        typer.echo(f"warning: {warning}")


def _limit_text(limit: float | None, spec: str) -> str:
    return "unknown" if limit is None else format(limit, spec)


def _arm_text(name: str, overrides: Any) -> str:
    """``B {"skills": "none"}``: an arm and its overrides, or ``hidden``."""
    if name == blinding.HIDDEN:
        return blinding.HIDDEN
    return f"{name} {json.dumps(overrides, sort_keys=True)}"


def _passed(results: list[bool]) -> str | None:
    """``pass`` or ``fail`` for a run's steps; None when it has run none."""
    if not results:
        return None
    return "pass" if all(results) else "fail"


def _pick_steps(task_id: str) -> str:
    """The steps for a pair awaiting its pick. ``pick`` delivers the chosen arm, so the
    queueing session reviews it (blind, from ``diff``) before picking."""
    return (
        f"helmraiser pick-packet {task_id}, a blind judge picks, review the chosen arm "
        f"(helmraiser diff {task_id} X|Y), then helmraiser pick {task_id} X|Y|tie "
        '--reason "<why>" --judge "<who>" (delivers it: merges, or opens its PR)'
    )


# What ``show <task>`` puts side by side for a pair: the row's name, then its key.
PAIR_ROWS: tuple[tuple[str, str], ...] = (
    ("run", "run_id"),
    ("status", "status"),
    ("stage", "stage"),
    ("pending", "pending_approval"),
    ("failure", "failure_reason"),
    ("verdict", "verdict"),
    ("findings", "findings"),
    ("verify", "verify"),
    ("evidence", "evidence"),
    ("cost_usd", "cost_usd"),
    ("minutes", "minutes"),
    ("iterations", "iterations"),
    ("branch", "branch_name"),
    ("pr", "pr_url"),
)


def build_pair_show(
    ledger: Ledger, pair: dict[str, Any], data_dir: Path, now: float, *, reveal: bool = False
) -> dict[str, Any] | None:
    """A pair's two runs side by side, by label: outcome, cost and the results of
    verify, evidence and the review. Which arm each label was (``reveal``) is ``hidden``
    until the pair has its pick, unless ``reveal`` asks for it. None for a pair that
    lacks a run."""
    states = pairs.arms(ledger, pair)
    if states is None:
        return None
    picked = pair["pick"] is not None
    if reveal and not picked:
        _unblind(ledger, pair)
        pair = {**pair, "unblinded": True}
    labels: dict[str, dict[str, Any]] = {}
    for label, arm in states.items():
        blind = None if reveal else _blind(ledger, arm.run)
        data = build_show(ledger, arm.run, data_dir, now, blind)
        review = data["review"]
        limits = data["limits"]
        labels[label.lower()] = {
            **{key: data[key] for _name, key in PAIR_ROWS if key in data},
            "findings": len(review["findings"]) if review else None,
            "review": review,
            "discarded_fixes": data["discarded_fixes"],
            "verify": _passed(
                [result["passed"] for result in reported_verify_results(ledger, arm.run_id)]
            ),
            "evidence": _passed([bool(row["ok"]) for row in ledger.evidence(arm.run_id)]),
            "cost_usd": limits["cost_usd"]["used"],
            "minutes": limits["minutes"]["used"],
            "iterations": limits["iterations"]["used"],
        }
    setups: dict[str, Any] = pairs.reveal(ledger, pair)
    if not picked and not reveal:
        setups = {label: dict.fromkeys(setup, blinding.HIDDEN) for label, setup in setups.items()}
    task = ledger.get_task(str(pair["task_id"]))
    state = pairs.pair_state(pair, states)
    return {
        "task_id": pair["task_id"],
        "title": task["title"] if task else None,
        "project": task["project"] if task else None,
        "pair": {
            "state": state,
            "picked": picked,
            "awaiting_pick": state == "awaiting_pick",
            "unblinded": pair["unblinded"],
            "pick": pair["pick"],
            "decided_by": pair["decided_by"],
            "reason": pair["reason"],
            "judge": pair["judge"],
            "picked_at": _iso(pair["picked_at"]),
            "reveal": setups,
            **labels,
        },
    }


def _print_pair_show(data: dict[str, Any]) -> None:
    pair = data["pair"]
    typer.echo(f"task: {data['task_id']}")
    if pair["picked"]:
        typer.echo(f"pair: picked {pair['pick']} ({pair['decided_by']}), judged by {pair['judge']}")
        typer.echo(f"reason: {' '.join(str(pair['reason']).split())}")
    else:
        typer.echo(f"pair: unpicked, {pair['state'].replace('_', ' ')}")
    if pair["unblinded"]:
        typer.echo("unblinded: the setups were shown before the pick")
    cells = {
        name: [str("-" if pair[label][key] is None else pair[label][key]) for label in ("x", "y")]
        for name, key in PAIR_ROWS
    }
    width = max(len(row[0]) for row in cells.values())
    typer.echo(f"{'':<12}{'X':<{width}}  Y")
    for name, (x, y) in cells.items():
        typer.echo(f"{name:<12}{x:<{width}}  {y}")
    has_ref = False
    for label, setup in pair["reveal"].items():
        typer.echo(f"{label}: arm {_arm_text(setup['arm'], setup['overrides'])}")
        fixes = pair[label.lower()]["discarded_fixes"]
        for line in render_discarded_fixes(fixes):
            typer.echo(f"{label}: {line}")
        has_ref = has_ref or any(fix["ref"] for fix in fixes)
    if has_ref:
        typer.echo(INSPECT_FIX_HINT)
    if pair["awaiting_pick"]:
        typer.echo(f"next: {_pick_steps(data['task_id'])}")


def show(
    run: str = typer.Argument(
        ..., help="Run id, task id (short id or <project-key>:<id>), or unique run prefix"
    ),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    reveal: bool = typer.Option(False, "--reveal", help=REVEAL_HELP),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """One run's state, setup and limits: status, branch, worktree, models, and time
    and iterations used against their limits. Shows lifetime cost, the task's cost
    estimate, and the threshold set by a global safety allowance that starts fresh at
    each retry or rework. A task reference selects its most recent run; when that run is
    one of a pair, it shows the pair's runs X and Y side by side. Until the pair is picked,
    the arm and the models read ``hidden``. Reads the ledger, run snapshot and global
    config; ``--reveal`` writes one mark."""
    try:
        ledger = open_ledger(data_dir, read_only=not reveal)
    except (OSError, sqlite3.Error, ValueError) as exc:
        _fail(f"cannot read ledger: {exc}", as_json=as_json, code=EXIT_ERROR)
    with ledger:
        kind, canonical_id = _resolve_wait_ref(ledger, run, as_json=as_json, error_code=EXIT_ERROR)
        if kind == "task":
            row = max(
                ledger.list_runs(task_id=canonical_id),
                key=lambda row: (row["started_at"], row["run_id"]),
                default=None,
            )
        else:
            row = ledger.get_run(canonical_id)
        if row is None:
            message = f"task {run} has no runs" if kind == "task" else f"unknown run: {run}"
            _fail(message, as_json=as_json, code=EXIT_ERROR)
        base, now = _data_dir(data_dir), time.time()
        pair = ledger.pair_for_run(str(row["run_id"])) if kind == "task" else None
        side_by_side = (
            build_pair_show(ledger, pair, base, now, reveal=reveal) if pair is not None else None
        )
        if side_by_side is None:
            data = build_show(
                ledger, row, base, now, _blind(ledger, row, reveal=reveal), host_text=not as_json
            )
    if as_json:
        typer.echo(json.dumps(side_by_side if side_by_side is not None else data))
    elif side_by_side is not None:
        _print_pair_show(side_by_side)
    else:
        _print_show(data)


# ── diff ──────────────────────────────────────────────────────────────


def diff(
    ref: str = typer.Argument(
        ..., help="Run id, task id (short id or <project-key>:<id>), or unique run prefix"
    ),
    label: str | None = typer.Argument(
        None, metavar="[X|Y]", help="Which run of the task's pair; not for a run"
    ),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Print a run's diff against its base commit: the ``diff.patch`` of its run
    directory, or ``git diff base_commit..head_commit`` when that file is absent. A task
    reference selects its most recent run, or run X or Y when that run is one of a pair."""
    try:
        ledger = open_ledger(data_dir, read_only=True)
    except (OSError, sqlite3.Error, ValueError) as exc:
        _fail(f"cannot read ledger: {exc}", as_json=as_json, code=EXIT_ERROR)
    with ledger:
        kind, canonical_id = _resolve_wait_ref(ledger, ref, as_json=as_json, error_code=EXIT_ERROR)
        if kind == "task":
            row = max(
                ledger.list_runs(task_id=canonical_id),
                key=lambda row: (row["started_at"], row["run_id"]),
                default=None,
            )
            if row is None:
                _fail(f"task {ref} has no runs", as_json=as_json, code=EXIT_ERROR)
        else:
            row = ledger.get_run(canonical_id)
            assert row is not None
        pair = ledger.pair_for_run(str(row["run_id"])) if kind == "task" else None
        chosen = (label or "").upper()
        if pair is None and chosen:
            what = "a run" if kind == "run" else "a task without a pair"
            _fail(
                f"X|Y selects a run of a task's pair; {ref} is {what}",
                as_json=as_json,
                code=EXIT_VALIDATION,
            )
        if pair is not None:
            if chosen not in pairs.LABELS:
                _fail(
                    f"task {canonical_id} has a pair: helmraiser diff {canonical_id} X|Y",
                    as_json=as_json,
                    code=EXIT_VALIDATION,
                )
            row = ledger.get_run(str(pair[f"run_{chosen.lower()}"])) or row
    try:
        text, source = run_diff(row, _data_dir(data_dir))
    except DiffUnavailable as exc:
        _fail(str(exc), as_json=as_json, code=EXIT_ERROR)
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "run_id": row["run_id"],
                    "task_id": row["task_id"],
                    "label": chosen or None,
                    "base_commit": row["base_commit"],
                    "source": source,
                    "diff": text,
                }
            )
        )
    else:
        typer.echo(text, nl=False)


# ── attach ────────────────────────────────────────────────────────────


def attach_plan(ledger: Ledger, row: dict[str, Any], stage: str, data_dir: Path) -> dict[str, Any]:
    run_id = str(row["run_id"])
    rundir = RunDir(run_id, data_dir)
    if stage == "implement":
        iterations = ledger.iterations(run_id)
        session_id = (
            str(iterations[-1]["session_id"]) if iterations else session_id_for(run_id, "implement")
        )
    else:
        session_id = session_id_for(run_id, stage)
    session_file = next(iter(sorted(rundir.sessions.glob(f"*_{session_id}.jsonl"))), None)
    worktree = Path(str(row["worktree_path"])) if row["worktree_path"] else None
    worktree_exists = worktree is not None and worktree.is_dir()
    pi_bin = str(load_config().get("pi_bin", "pi"))
    return {
        "run_id": run_id,
        "stage": stage,
        "session_id": session_id,
        "session_file": str(session_file) if session_file else None,
        "argv": [pi_bin, "--session-dir", str(rundir.sessions), "--session", session_id],
        "cwd": str(worktree if worktree_exists else rundir.path),
        "worktree": str(worktree) if worktree else None,
        "worktree_exists": worktree_exists,
    }


def attach(
    run: str = typer.Argument(..., help="Run id (or unique prefix)"),
    stage: str = typer.Option("implement", "--stage", help="implement, review or plan"),
    exec_: bool = typer.Option(False, "--exec", help="Replace this process with pi"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    reveal: bool = typer.Option(False, "--reveal", help=REVEAL_HELP),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Print (or with --exec run) the pi command that opens a run's session."""
    if stage not in ATTACH_STAGES:
        _fail(
            f"--stage must be one of {', '.join(ATTACH_STAGES)}",
            as_json=as_json,
            code=EXIT_VALIDATION,
        )
    base = _data_dir(data_dir)
    ledger = open_ledger(data_dir)
    row = _find_run(ledger, run, as_json=as_json)
    if _blind(ledger, row, reveal=reveal) is not None:
        _fail(
            f"run {row['run_id']} is one arm of an unpicked pair, and its pi session shows "
            "its model: pick first, or pass --reveal",
            as_json=as_json,
            code=EXIT_VALIDATION,
        )
    plan = attach_plan(ledger, row, stage, base)
    if plan["session_file"] is None:
        _fail(
            f"run {plan['run_id']} has no {stage} session under {RunDir(plan['run_id'], base).sessions}",
            as_json=as_json,
            code=EXIT_ERROR,
        )
    if as_json:
        typer.echo(json.dumps(plan))
    else:
        if plan["worktree"] and not plan["worktree_exists"]:
            console.print(
                f"[yellow]worktree {plan['worktree']} is gone;[/yellow] cwd is the run dir"
            )
        typer.echo(f"cd {shlex.quote(plan['cwd'])} && {shlex.join(plan['argv'])}")
    if exec_:
        os.chdir(plan["cwd"])
        os.execvp(plan["argv"][0], plan["argv"])


def register_monitor_commands(app: typer.Typer) -> None:
    app.command("status")(status)
    app.command("wait", context_settings={"ignore_unknown_options": True})(wait)
    app.command("report")(report)
    app.command("stats")(stats)
    app.command("log")(log)
    app.command("show", context_settings={"ignore_unknown_options": True})(show)
    app.command("diff", context_settings={"ignore_unknown_options": True})(diff)
    app.command("attach")(attach)
