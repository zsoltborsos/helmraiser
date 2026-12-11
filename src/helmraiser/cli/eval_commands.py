"""``eval review`` and ``eval report``: replay past review stages under reviewer variants;
``eval implement``: queue a past experiment's tasks again for a replay experiment."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, NoReturn

import typer

from helmraiser.cli.model_setup import require_models
from helmraiser.config import load_config
from helmraiser.ledger.db import Ledger, default_data_dir
from helmraiser.loop.eval_implement import (
    ReplayPrepError,
    check_name,
    experiment_tasks,
    pin_branch,
    queue_replay,
)
from helmraiser.pi.adapter import PiJsonAdapter
from helmraiser.pi.protocol import PiAdapter
from helmraiser.task.loader import profile_models
from helmraiser.task.model import ModelSpec
from helmraiser.task.project import load_project_defaults

EXIT_ERROR = 1
EXIT_VALIDATION = 2

eval_app = typer.Typer(
    help="Replay past review stages, or queue a past experiment's tasks for a replay experiment"
)


def _fail(message: str, *, as_json: bool, code: int = EXIT_ERROR) -> NoReturn:
    typer.echo(json.dumps({"error": message}) if as_json else f"Error: {message}")
    raise typer.Exit(code=code)


def get_review_adapter(
    config: dict[str, Any], project: Path, extra_read: tuple[Path, ...], data_dir: Path
) -> PiJsonAdapter:
    """A reviewer adapter under the scout's read-only sandbox, plus skill read carve-outs."""
    from helmraiser.loop.eval_review import EvalError, ReplayIsolation

    isolation = ReplayIsolation(config, extra_read, data_dir=data_dir)
    isolation.set_project_deny_read(load_project_defaults(project).deny_read, project)
    reason = isolation.check_available()
    if reason is not None:
        raise EvalError(f"process isolation is unavailable: {reason}")
    return PiJsonAdapter(pi_bin=str(config.get("pi_bin") or "pi"), argv_wrapper=isolation.wrap)


def get_judge_adapter(config: dict[str, Any]) -> PiAdapter:
    return PiJsonAdapter(pi_bin=str(config.get("pi_bin") or "pi"))


def _summary_line(row: dict[str, Any]) -> str:
    head = f"{row['case']} {row['variant']}" + (f" rep {row['rep']}" if row["rep"] > 1 else "")
    if row.get("status") == "error":
        return f"{head}: error: {row['error']}"
    if "verdict" not in row:  # dry run
        sessions = ", ".join(f"{s['axis']} {s['prompt_bytes']}B" for s in row["sessions"])
        return f"{head}: commit {row['reviewed_commit'][:12]} diff {row['diff_check']}: {sessions}"
    judge = row.get("judge")
    if row["bucket"] == "clean":
        score = f"{row['clean']['findings']} finding(s), {row['clean']['severe']} severe"
    elif judge is None:
        score = f"unjudged ({row.get('judge_error')})"
    else:
        score = "found" if judge["found"] else "not found"
    cost = row.get("cost_usd", 0) + row.get("judge_cost_usd", 0)
    return f"{head}: {row['verdict']}, {score}, ${cost:.4f}, {row['seconds']:.0f}s"


@eval_app.command("review")
def eval_review(
    cases_file: Path = typer.Argument(..., help="Case file (JSON)"),
    variant: list[str] = typer.Option(..., "--variant", help="Variant name; repeatable"),
    case: list[str] = typer.Option([], "--case", help="Only this case id; repeatable"),
    out: Path | None = typer.Option(None, "--out", help="Results dir (default: <cases dir>/out)"),
    max_cost: float | None = typer.Option(
        None, "--max-cost", help="Stop before a pair would take this run's spend past USD"
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Build everything, call no model"),
    repeat: int = typer.Option(1, "--repeat", help="Run each (case, variant) N times"),
    review_model: str | None = typer.Option(
        None, "--review-model", help="provider/id[:thinking] for every reviewer session"
    ),
    skill: list[Path] = typer.Option(
        [],
        "--skill",
        help="Skill directory (holds SKILL.md) for the skill variants; repeatable",
    ),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="Override HELMRAISER_DATA_DIR"),
) -> None:
    """Replay the review of each case under each variant; append to <out>/results.jsonl."""
    from helmraiser.loop.eval_review import (
        EvalContext,
        EvalError,
        check_skills,
        load_cases,
        run_eval,
        select,
    )

    cases_file = cases_file.expanduser()
    out_dir = (out.expanduser() if out is not None else cases_file.parent / "out").resolve()
    base = data_dir.expanduser() if data_dir is not None else default_data_dir()
    try:
        _name, cases = load_cases(cases_file)
        chosen, variants = select(cases, case, variant)
        skills = tuple(path.expanduser().resolve() for path in skill)
        check_skills(variants, skills)
        if max_cost is not None and max_cost < 0:
            raise EvalError("--max-cost must not be negative")
        if repeat < 1:
            raise EvalError("--repeat must be at least 1")
        override = ModelSpec.parse(review_model) if review_model is not None else None
        if override is not None and "/" not in override.model.strip("/"):
            raise EvalError("--review-model must be provider/id[:thinking]")
        if not (base / "helmraiser.db").is_file():
            raise EvalError(f"no ledger in {base}")
    except EvalError as exc:
        _fail(str(exc), as_json=as_json, code=EXIT_VALIDATION)
    config = load_config()
    with Ledger(base / "helmraiser.db", read_only=True) as ledger:
        projects: dict[str, Path] = {}
        for item in chosen:
            run = ledger.get_run(item.run_id)
            if run is None:
                _fail(f"case {item.id}: unknown run {item.run_id}", as_json=as_json, code=2)
            projects[item.run_id] = Path(run["project"])
        models: dict[Path, dict[str, ModelSpec]] = {}
        for project in dict.fromkeys(projects.values()):
            try:
                models[project] = profile_models(project, config)
            except ValueError as exc:
                _fail(str(exc), as_json=as_json, code=EXIT_VALIDATION)
            profiles = {role: spec.render() for role, spec in models[project].items()}
            roles = ("judge",) if override is not None else ("review", "judge")
            require_models({"profiles": profiles}, roles, as_json=as_json)
        ctx = EvalContext(
            out=out_dir,
            ledger=ledger,
            runs_dir=base / "runs",
            models=models.__getitem__,
            review_adapter=lambda project, extra: get_review_adapter(config, project, extra, base),
            judge_adapter=get_judge_adapter(config),
            timeout_s=max(1800, int(config.get("review_min_minutes", 10)) * 60),
            review_model=override,
            skills=skills,
        )
        progress = (lambda _row: None) if as_json else (lambda row: typer.echo(_summary_line(row)))
        try:
            result = run_eval(
                ctx,
                chosen,
                variants,
                dry_run=dry_run,
                max_cost=max_cost,
                repeat=repeat,
                progress=progress,
            )
        except EvalError as exc:
            _fail(str(exc), as_json=as_json)
    errors = sum(1 for row in result["pairs"] if row.get("status") == "error")
    if as_json:
        typer.echo(json.dumps(result))
    else:
        for item in result["skipped_done"]:
            typer.echo(f"{item['case']} {item['variant']} rep {item['rep']}: already done")
        if result["stopped"]:
            typer.echo(f"stopped: {result['stopped']} (spent ${result['spent_usd']:.4f})")
        if not dry_run:
            typer.echo(f"results: {result['results']}")
    if errors:
        raise typer.Exit(code=EXIT_ERROR)


@eval_app.command("report")
def eval_report(
    out: Path = typer.Argument(..., help="Results dir of `eval review`"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Score <out>/results.jsonl per variant and write <out>/report.md."""
    from helmraiser.loop.eval_review import build_report, read_results, render_report

    out = out.expanduser()
    try:
        rows = read_results(out / "results.jsonl")
    except ValueError as exc:
        _fail(f"results.jsonl is not valid JSON lines: {exc}", as_json=as_json, code=2)
    if not rows:
        _fail(f"no results in {out}", as_json=as_json, code=EXIT_VALIDATION)
    report = build_report(rows)
    path = out / "report.md"
    path.write_text(render_report(report), encoding="utf-8")
    report["report"] = str(path)
    typer.echo(json.dumps(report) if as_json else path.read_text(encoding="utf-8"))


@eval_app.command("implement")
def eval_implement(
    experiment: str = typer.Argument(..., help="Past experiment whose tasks to queue again"),
    out: Path = typer.Option(
        ..., "--out", help="Eval data dir: its own ledger and runs; pass it as --data-dir later"
    ),
    name: str = typer.Option(..., "--name", help="Replay name, used in the base branch names"),
    task: list[str] = typer.Option([], "--task", help="Only this task id; repeatable"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
    data_dir: Path | None = typer.Option(
        None, "--data-dir", help="Source data dir (default: HELMRAISER_DATA_DIR)"
    ),
) -> None:
    """Queue a past experiment's tasks in the eval data dir <out>, each pinned to the
    base commit its pair started from (branch helmraiser-replay/<name>/<id>).

    Then start an experiment with --data-dir <out>, run the worker there, and pick
    each pair blind with pick --no-deliver."""
    source_dir = data_dir.expanduser() if data_dir is not None else default_data_dir()
    target_dir = out.expanduser().resolve()
    if target_dir == source_dir.resolve():
        _fail("--out must not be the source data dir", as_json=as_json, code=EXIT_VALIDATION)
    try:
        check_name(name)
    except ReplayPrepError as exc:
        _fail(str(exc), as_json=as_json, code=EXIT_VALIDATION)
    config = load_config()
    try:
        with Ledger(source_dir / "helmraiser.db", read_only=True) as source:
            tasks = experiment_tasks(source, source_dir, experiment, name)
    except ReplayPrepError as exc:
        _fail(str(exc), as_json=as_json, code=EXIT_VALIDATION)
    if task:
        unknown = set(task) - {t.task_id for t in tasks}
        if unknown:
            _fail(
                f"not tasks of {experiment}: {', '.join(sorted(unknown))}",
                as_json=as_json,
                code=EXIT_VALIDATION,
            )
        tasks = [t for t in tasks if t.task_id in task]
    queued: list[dict[str, Any]] = []
    with Ledger(target_dir / "helmraiser.db") as target:
        for item in tasks:
            try:
                branch = pin_branch(item)
                key = queue_replay(item, target, target_dir / "tasks", config)
            except (ReplayPrepError, ValueError) as exc:
                _fail(f"task {item.task_id}: {exc}", as_json=as_json)
            queued.append(
                {
                    "task_id": key,
                    "base_commit": item.base_commit,
                    "branch": item.branch,
                    "branch_status": branch,
                }
            )
            if not as_json:
                typer.echo(f"queued {key} from {item.branch} ({item.base_commit[:12]}, {branch})")
    if as_json:
        typer.echo(json.dumps({"data_dir": str(target_dir), "queued": queued}))
    else:
        typer.echo(f"{len(queued)} task(s) queued in {target_dir}")
