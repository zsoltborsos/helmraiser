"""Intake preparation, acceptance checking, and task queueing."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path, PurePosixPath
from stat import S_ISREG
from string import Formatter, Template
from time import time
from typing import Any, TypeGuard

import yaml

from helmraiser.code_snapshot import SNAPSHOT_ENV
from helmraiser.config import CONFIG_FILE
from helmraiser.hosts import hosts_for_project
from helmraiser.isolation import ProcessIsolation
from helmraiser.isolation.environment import command_environment
from helmraiser.ledger.db import TERMINAL_RUN_STATUSES, Ledger, TaskActive
from helmraiser.loop.preflight import (
    PreflightError,
    failed_scout_preflight,
    normalize_scout_preflight,
    run_preflight_steps,
)
from helmraiser.loop.redact import MIN_SECRET_LENGTH, redact_output, step_environment_values
from helmraiser.loop.services import HOST
from helmraiser.loop.shell import tail_lines
from helmraiser.loop.spend import caps_enforcement, never_startable, never_startable_text
from helmraiser.pi.adapter import PiJsonAdapter
from helmraiser.pi.protocol import PiAdapter, PiEvent, PiRequest
from helmraiser.pi.skills import stage_skill_args
from helmraiser.project_notes import project_notes_for_body, project_notes_section
from helmraiser.task.cochange import CoChangeMatch, match_co_change
from helmraiser.task.loader import (
    TaskLoadError,
    parse_task,
    profile_models,
    render_task,
    spec_to_frontmatter,
    write_task,
)
from helmraiser.task.model import ISOLATIONS, RISKS, ModelSpec, TaskSpec, VerifyStep, project_slug
from helmraiser.task.project import (
    ProjectDefaults,
    ServiceSpec,
    effective_env,
    effective_setup,
    effective_verify,
    expand_env,
    load_project_defaults,
    setup_write_paths,
    worktree_manager,
)
from helmraiser.task.schema import protected_path_errors, validate_task
from helmraiser.task.structural import (
    body_outside_paths_warnings,
    large_budget_warnings,
    outside_paths_warnings,
    related_tests_cut_note,
    related_tests_outside_scope,
    related_tests_warnings,
    split_ranked_related_tests,
    structural_reason,
    tracked_files,
)
from helmraiser.utils.markdown import serialize_frontmatter

PROPOSAL_KEYS: tuple[str, ...] = (
    "verify",
    "evidence",
    "policy",
    "plan",
    "isolation",
    "budget",
    "models",
    "risk",
    "risk_reason",
)
INTAKE_TOOLS: tuple[str, ...] = ("read", "grep", "find", "ls")

_FENCE = re.compile(
    r"^[ \t]*```(?:yaml|yml)[ \t]*\r?\n(.*?)^[ \t]*```[ \t]*\r?$",
    re.DOTALL | re.MULTILINE,
)
_ACCEPTANCE_CACHE_TTL = 24 * 60 * 60
_ACCEPTANCE_CACHE_FILE = re.compile(r"[0-9a-f]{64}\.json")


class IntakeSandboxError(ValueError):
    """The intake session cannot be sandboxed and the config does not allow otherwise."""


def intake_wrapper(config: dict[str, Any]) -> Callable[[list[str], Path, Path], list[str]]:
    """Wrap the intake pi session in process isolation (read rules as for runs, writes
    only to its session dir). Without srt it refuses, unless the config sets
    ``isolation.intake_unsandboxed: true``."""
    isolation = ProcessIsolation(config, readonly=True)
    unsandboxed = (config.get("isolation") or {}).get("intake_unsandboxed") is True

    def wrap(argv: list[str], cwd: Path, run_dir: Path) -> list[str]:
        reason = isolation.check_available()
        if reason is not None:
            if unsandboxed:
                return list(argv)
            raise IntakeSandboxError(
                f"intake runs pi in process isolation, which is unavailable: {reason}. "
                f"Install srt, or set isolation.intake_unsandboxed: true in {CONFIG_FILE}"
            )
        isolation.set_project_deny_read(load_project_defaults(cwd).deny_read, cwd)
        return isolation.wrap(argv, cwd, run_dir)

    return wrap


def get_intake_adapter(config: dict[str, Any]) -> PiAdapter | None:
    """The pi adapter used by ``intake`` (tests monkeypatch this)."""
    return PiJsonAdapter(
        pi_bin=str(config.get("pi_bin", "pi")),
        argv_wrapper=intake_wrapper(config),
    )


def build_intake_prompt(spec: TaskSpec, config: dict[str, Any], feedback: str | None = None) -> str:
    defaults = load_project_defaults(spec.project)
    setup = effective_setup(spec, defaults)
    env_names = sorted(effective_env(spec, defaults))
    services_prompt = (
        "Declared services:\n\n"
        + "\n".join(
            f"- `{service.name}`: " + ", ".join(f"`{name}`" for name in sorted(service.provides))
            for service in defaults.services
        )
        + "\n\nHelmraiser starts these services before verify and evidence and sets the listed "
        "variables for every step. Use those variables; never start containers or services "
        "from a step.\n\n"
        if defaults.services
        else ""
    )
    environment_prompt = (
        "## Project environment\n\n"
        + (
            f"Effective setup command:\n\n```sh\n{setup}\n```\n\n"
            if setup
            else "The project has no setup command.\n\n"
        )
        + (
            "Environment variables applied to every step: "
            + ", ".join(f"`{name}`" for name in env_names)
            + ".\n\n"
            if env_names
            else ""
        )
        + services_prompt
        + "Verify and evidence steps run from the repository root after setup, "
        "with no virtual environment activated. Call tools that setup installs by "
        "their path in the worktree (for example `.venv/bin/python` or "
        "`node_modules/.bin/vitest`) or through the project's own runner "
        "(for example `npm test`).\n\n"
    )
    profiles = profile_models(spec.project, config)
    profiles_prompt = "\n".join(
        f"- {role}: {profiles[role].render()}"
        for role in ("implement", "fallback", "review", "plan")
        if role in profiles
    )
    owner_tail = (
        "`origin`, and `policy` when the file sets it"
        if spec.policy is not None
        else "and `origin`"
    )
    current = {
        key: value
        for key, value in spec_to_frontmatter(spec).items()
        if key in PROPOSAL_KEYS
        and (value or key == "plan")
        and (key != "budget" or spec.budget_explicit)
    }
    current_yaml = yaml.safe_dump(current, sort_keys=False) if current else "(none)\n"
    notes = project_notes_for_body(spec.project, spec.body)
    notes_prompt = (
        "## Owner-maintained project notes\n\n"
        "These are the project's own rules for verify and evidence steps, budgets and "
        "timeouts. Where they differ from the general rules below, follow these:\n\n"
        f"{project_notes_section(notes)}\n\n"
        if notes is not None
        else ""
    )
    avoid_models = (config.get("intake") or {}).get("avoid_models", [])
    avoid_prompt = (
        f"Never propose these models: {', '.join(avoid_models)}.\n" if avoid_models else ""
    )
    size_prompt = f"Task size: {spec.extra['size']}\n\n" if "size" in spec.extra else ""
    return (
        f'You are preparing the acceptance block for Helmraiser task "{spec.title}" '
        f"(id {spec.id}) in the repository at {spec.project}.\n"
        "Read the repository as needed; never modify files.\n\n"
        + (
            "## Owner path constraints\n\n"
            + "\n".join(f"- `{pattern}`" for pattern in spec.paths)
            + "\n\nPreserve these declared patterns unchanged.\n\n"
            if spec.paths is not None
            else ""
        )
        + "## Task\n\n"
        f"{size_prompt}"
        f"{spec.body.strip()}\n\n"
        "## Current acceptance block\n\n"
        f"```yaml\n{current_yaml}```\n\n"
        + (
            "## Failed acceptance check\n\n"
            "Your previous proposal was run on the unchanged code. These steps failed for "
            "reasons unrelated to the task. Propose an acceptance block that avoids each failure: use "
            "only commands and tools the project environment provides, and do not lint or test files "
            "that already fail on the unchanged code unless the task fixes them.\n\n"
            f"{feedback}\n\n"
            if feedback is not None
            else ""
        )
        + f"{notes_prompt}"
        f"{environment_prompt}"
        "## Configured model profiles\n\n"
        f"{profiles_prompt}\n\n"
        "## Answer format\n\n"
        "Answer with a fenced ```yaml block as the LAST thing in your message with keys\n"
        "`verify`, `evidence`, `policy`, `plan`, `isolation`, `budget`, `models`, `risk`, `risk_reason`.\n"
        "- verify: list of {name, run, timeout, red_on_base (optional), red_output (optional)}; deterministic commands run from the repo\n"
        "  root that exit 0 only when the task is done.\n"
        "- evidence: list of {name, run, artifacts, criteria, red_on_base (optional), red_output (optional)}; commands write files into\n"
        "  $HELMRAISER_EVIDENCE_DIR and criteria say what a reviewer must see in them.\n"
        "Criteria may refer only to the evidence artifacts, the diff and verify output, "
        "which are all the reviewer reads; never to the pull-request body or anything else.\n"
        "Verify runs after every implementation attempt and must stay fast: the tests "
        "that cover the changed code, plus the project's lint or type checks when the "
        "task changes code. Unless the project notes say otherwise, put the project's "
        "full test suite (and its coverage gate) in evidence, which runs once after "
        "verify passes, and not in verify; run it once, not once on the base "
        "and again on the change. "
        "Do not repeat a check in both.\n"
        "Apart from the project's full suite, propose an evidence step only when it can show "
        "something verify cannot, such as rendered output after a markup or style change. "
        "If the change renders nothing, do not propose screenshots or visual review.\n"
        "- Refer to the base commit as `$HELMRAISER_BASE_SHA`, never as a literal commit id.\n"
        "- Give every step a timeout that fits it: the defaults are 300 seconds for verify and "
        "600 for evidence, and a full test suite usually needs more; follow the project notes "
        "when they state a duration.\n"
        "- Run the project's own configured lint and type commands; never add lint rules the "
        "project does not configure.\n"
        "- Together, the steps must check every part of the change the task describes.\n"
        "- Verify steps and evidence criteria must describe observable behaviour: outputs, exit "
        "codes, resulting files or state. Do not prescribe which functions, modes or callers "
        "implement it unless the task itself names them.\n"
        "- verify and evidence run the project's tests and commands and show behaviour.\n"
        "  They never read, grep, parse or assert on source files' text, and never\n"
        "  check that a file or an import exists; reading the code and its\n"
        "  documentation is the reviewer's job. Never judge how the work was\n"
        "  committed: no commit counts or order, no HEAD~N diffs.\n"
        "  Exception: when the task changes only documentation files (Markdown or plain "
        "text, not help strings or other text inside code), one step may check that the stale "
        "text the task removes no longer appears in that document, for example "
        "`! grep -n 'old wording' README.md`.\n"
        "Set `red_on_base: true` on a step that checks the task's change against a file "
        "that already exists, such as the stale-text check above or an assertion on "
        "current command output, so it must fail before the change. Leave it unset "
        "on every other step.\n"
        "Every red_on_base step must set `red_output`: short fixed text printed only by "
        "the intended failure, such as stale wording a grep finds, an assertion message, "
        "or a marker the step's own script prints. Never use generic words like `Error` "
        "or `FAILED`.\n"
        "- A check for skipped or todo tests must match only test lines: TAP's\n"
        "  summary always prints `# skipped 0` and `# todo 0`, so a bare\n"
        "  /#\\s*(SKIP|TODO)/i fails every run.\n"
        "- Never set `sandbox` on a verify or evidence step: they run inside the sandbox.\n"
        "- policy: review or approve-plan-first (never auto).\n"
        "- Use `risk: high` for authentication and permissions, payments, data migration or deletion, "
        "concurrency and locking, security, or secrets and sandboxing. Use `normal` otherwise; "
        "when unsure, use `high`. Owner-maintained project notes may name further high-risk areas; "
        "those count as `high` too. Give one short `risk_reason` sentence naming the category or "
        "saying why the task is ordinary. Name no project, host or person in the reason. "
        "Apply high-risk categories to what the change edits (for example, a lock, a permission "
        "check or a migration), not to words in the task description. A change whose failure "
        "mode is a refusal, an error message or a display string is `normal` unless it edits "
        "code in a high-risk category. "
        "Preserve an existing `risk` and `risk_reason`.\n"
        "- isolation: process (the default sandbox). Propose vm only when the task needs\n"
        "  it; never propose none. budget: {max_cost_usd, max_minutes, max_iterations}, "
        "sized to the task: for size S propose max_cost_usd 3, max_minutes 60 and "
        "max_iterations 3; for M propose 6, 120 and 4; for L or unknown size, "
        "size it to the work. Preserve an existing budget. "
        "`max_cost_usd` is an estimate of the whole run, including reviews and fixes. "
        "Going over it stops nothing. Project notes override this guidance.\n"
        "- models: implement, fallback, review, plan as provider/id[:thinking]; review must\n"
        "  differ from implement and never be weaker. Propose only deliberate\n"
        "  deviations from configured profiles; omit `models:` when no deviation is needed.\n"
        "  do not copy resolved defaults. Preserve existing explicit model choices.\n"
        "- Preserve an existing explicit plan boolean; suggest one only when unspecified.\n"
        "  Set `plan: true` when the task is loosely specified and a cheap implementer\n"
        "  is used; leave it out when the task already names files, steps and tests.\n"
        f"- `base`, `delivery`, `priority`, `depends_on`, `paths`, {owner_tail} are owner-controlled,\n"
        "  not proposal fields. Preserve the file's explicit policy and declared paths.\n"
        f"{avoid_prompt}"
    )


def parse_proposal(text: str) -> dict[str, Any]:
    """The last fenced YAML block of the model's answer, as a dict."""
    blocks = _FENCE.findall(text)
    if not blocks:
        raise ValueError("intake answer contains no fenced yaml block")
    try:
        data = yaml.safe_load(blocks[-1])
    except yaml.YAMLError as exc:
        raise ValueError(f"intake proposal is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("intake proposal must be a YAML mapping")
    return {k: v for k, v in data.items() if k in PROPOSAL_KEYS}


def _strip_step_sandbox(proposal: dict[str, Any]) -> list[str]:
    """Drop ``sandbox`` from every proposed step: only the owner opts a step out of srt."""
    notes: list[str] = []
    for kind in ("verify", "evidence"):
        steps = proposal.get(kind)
        for n, step in enumerate(steps if isinstance(steps, list) else [], start=1):
            if isinstance(step, dict) and "sandbox" in step:
                value = step.pop("sandbox")
                name = step.get("name") or f"{kind}-{n}"
                notes.append(
                    f"proposal asked for sandbox: {value} on {kind} step {name}; removed "
                    "(steps run in the sandbox)"
                )
    return notes


def _flag_structural_steps(proposal: dict[str, Any]) -> list[str]:
    """A note for every proposed step that inspects source text; the step is kept."""
    notes: list[str] = []
    for kind in ("verify", "evidence"):
        steps = proposal.get(kind)
        for n, step in enumerate(steps if isinstance(steps, list) else [], start=1):
            run = step.get("run") if isinstance(step, dict) else step
            reason = structural_reason(run) if isinstance(run, str) else None
            if reason:
                name = (step.get("name") if isinstance(step, dict) else None) or f"{kind}-{n}"
                notes.append(
                    f"{kind} step {name} looks like a structure check ({reason}): verify and "
                    "evidence should run the code, not inspect source files; review it "
                    "before queueing"
                )
    return notes


def _flag_shell_syntax_steps(proposal: dict[str, Any]) -> list[str]:
    """Check proposed scripts without executing them; keep steps and note diagnostics."""
    notes: list[str] = []
    for kind in ("verify", "evidence"):
        steps = proposal.get(kind)
        for n, step in enumerate(steps if isinstance(steps, list) else [], start=1):
            run = step.get("run") if isinstance(step, dict) else step
            if not isinstance(run, str):
                continue
            name = (step.get("name") if isinstance(step, dict) else None) or f"{kind}-{n}"
            try:
                result = subprocess.run(
                    ["bash", "-n"], input=run, capture_output=True, text=True, timeout=5
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                notes.append(f"{kind} step {name} shell syntax check failed: {exc}")
                continue
            # An unterminated heredoc emits a warning but bash -n exits zero.
            diagnostic = result.stderr.strip()
            if result.returncode or diagnostic:
                notes.append(
                    f"{kind} step {name} has a shell syntax issue: "
                    f"{diagnostic or f'bash -n exited {result.returncode}'}; review it before queueing"
                )
    return notes


@dataclass
class IntakeOutcome:
    spec: TaskSpec
    proposal: dict[str, Any] | None
    notes: list[str]
    errors: list[str]


async def _noop_event(_event: PiEvent) -> None:
    return None


def propose_acceptance(
    spec: TaskSpec,
    adapter: PiAdapter,
    model: ModelSpec,
    data_dir: Path,
    config: dict[str, Any],
    *,
    feedback: str | None = None,
) -> dict[str, Any]:
    """Run the intake model over the task and return its proposal.

    The session writes to a temporary dir (the sandbox's only write root); its
    session files are kept under ``<data-dir>/intake/<id>/sessions`` afterwards.
    """
    run_id = str(uuid.uuid4())
    with tempfile.TemporaryDirectory(prefix="helmraiser-intake-") as tmp:
        request = PiRequest(
            prompt=build_intake_prompt(spec, config, feedback),
            session_id=f"{run_id}-intake",
            model=model,
            cwd=spec.project,
            session_dir=Path(tmp) / "sessions",
            tools=INTAKE_TOOLS,
            context_files=True,
            stage="intake",
            extra_args=stage_skill_args("intake", spec.project),
        )
        result = asyncio.run(adapter.run(request, _noop_event, run_id))
        if request.session_dir.is_dir():
            shutil.copytree(
                request.session_dir, data_dir / "intake" / run_id / "sessions", dirs_exist_ok=True
            )
    if not result.ok:
        raise ValueError(
            f"intake session failed ({result.error_kind}): {result.error_message or ''}".strip()
        )
    return parse_proposal(result.final_text)


def _intake_model_overrides(
    original: dict[str, Any],
    candidate: dict[str, Any],
    config: dict[str, Any],
    project: Path,
) -> dict[str, str]:
    """Keep original roles and new deviations from the current configured profiles."""
    profiles = profile_models(project, config)
    retained: dict[str, str] = {}
    for role, value in {**original, **candidate}.items():
        if value:
            model = ModelSpec.parse(value)
            if role in original or model != profiles.get(role):
                retained[role] = model.render()
    return retained


def _preflight_candidate_files(spec: TaskSpec) -> tuple[str, ...]:
    """Literal task-mentioned files, never inferred from acceptance commands."""
    files: dict[str, None] = {}
    body_tokens = re.split(r"[\s`\"'\[\]()<> ,;|]+", spec.body)
    for token in [*(spec.paths or ()), *body_tokens]:
        if "://" in token or any(char in token for char in "*?${}[]="):
            continue
        token = token.rstrip(".,:;!?")
        token = token.split("#", 1)[0].split("::", 1)[0]
        token = re.sub(r":\d+(?:-\d+)?$", "", token).removeprefix("./")
        if (
            not token
            or token.startswith(("/", "-", "~", "$"))
            or token.endswith("/")
            or any(segment in ("", "..") for segment in token.split("/"))
            or ("/" not in token and not PurePosixPath(token).suffix)
        ):
            continue
        files[token] = None
    return tuple(files)


def _redact_remote_output(
    output: str, secrets: dict[str, str], services: tuple[ServiceSpec, ...]
) -> str:
    """Redact env and service values together: either can contain the other."""
    # The host doesn't return its ports. Keep every matching value per template.
    matches = {value: name for name, value in secrets.items() if len(value) >= MIN_SECRET_LENGTH}
    for service in services:
        for name, template in service.provides.items():
            parts = []
            has_port = False
            # host-exec accepts only literal text, {host}, and {port}.
            for literal, field, _, _ in Formatter().parse(template):
                parts.append(re.escape(literal))
                if field == "host":
                    parts.append(re.escape(HOST))
                elif field == "port":
                    parts.append(r"(?P=port)" if has_port else r"(?P<port>[1-9][0-9]{0,4})")
                    has_port = True
            pattern = "".join(parts)
            if pattern:
                for match in re.finditer(pattern, output):
                    if len(value := match[0]) >= MIN_SECRET_LENGTH:
                        matches[value] = name
    for value in sorted(matches, key=len, reverse=True):
        output = output.replace(value, f"<redacted:{matches[value]}>")
    return redact_output(output, {})  # Also mask passwords in URLs.


@dataclass(frozen=True)
class AcceptanceCheck:
    result: dict[str, Any]
    steps: tuple[VerifyStep, ...]
    spec: TaskSpec
    payload: dict[str, Any] | None

    @property
    def failed(self) -> list[str]:
        return [
            step["name"] for step in self.result["steps"] if step["class"] in {"fail", "sandbox"}
        ]

    def feedback(self) -> str:
        failed = [
            (index, step, check)
            for index, (step, check) in enumerate(
                zip(self.result["steps"], self.steps, strict=False)
            )
            if step["class"] in {"fail", "sandbox"}
        ]
        if not failed or self.payload is None:
            return ""
        defaults = load_project_defaults(self.spec.project)
        secrets = step_environment_values(
            effective_env(self.spec, defaults),
            defaults.services,
            self.payload.get("services") or [],
        )
        remote = bool((self.payload.get("host") or {}).get("name"))
        feedback = []
        for index, step, check in failed:
            if remote and defaults.services:
                command = self.payload["commands"][index]
                tail = command.get("tail") or ""
                # Redact before truncating a possibly multiline value, then restore
                # any diagnostic the classifier appended to the display tail.
                redacted = _redact_remote_output(
                    command.get("output") or tail, secrets, defaults.services
                )
                diagnostic = step["tail"].removeprefix(tail)
                output = tail_lines(redacted, len(tail.splitlines())) + diagnostic
            else:
                output = redact_output(step["tail"], secrets)
            feedback.append(
                f"Step: {step['name']}\nCommand: {check.run}\nOutput:\n{output[-2000:]}"
            )
        return "\n\n".join(feedback)


def _acceptance_steps(spec: TaskSpec, defaults: ProjectDefaults) -> list[VerifyStep]:
    return [
        *effective_verify(spec, defaults),
        *(
            VerifyStep(
                step.name, step.run, step.timeout, step.sandbox, step.red_on_base, step.red_output
            )
            for step in spec.evidence
        ),
    ]


def _acceptance_ref(spec: TaskSpec) -> str:
    return f"refs/heads/{spec.base}" if spec.base is not None else "HEAD"


def run_acceptance_check(
    spec: TaskSpec,
    *,
    config: dict[str, Any],
    data_dir: Path,
    wait: bool = True,
    on_wait: Callable[[dict[str, Any]], None] | None = None,
    on_admitted: Callable[[], None] | None = None,
    steps: list[VerifyStep] | None = None,
) -> AcceptanceCheck:
    """Preflight verify then evidence on the task's base branch (HEAD without one),
    as a run would start from it, without pi or ledger access."""
    if steps is None:
        steps = _acceptance_steps(spec, load_project_defaults(spec.project))
    try:
        payload = run_preflight_steps(
            spec.project,
            steps,
            config=config,
            data_dir=data_dir,
            ref=_acceptance_ref(spec),
            task=spec.id,
            wait=wait,
            on_wait=on_wait,
            on_admitted=on_admitted,
        )
    except PreflightError as exc:
        return AcceptanceCheck(failed_scout_preflight(str(exc)), tuple(steps), spec, None)
    result = normalize_scout_preflight(spec.project, payload, _preflight_candidate_files(spec))
    return AcceptanceCheck(result, tuple(steps), spec, payload)


def _check_passed(result: dict[str, Any]) -> bool:
    return not result.get("error") and all(
        step["class"] in ("green", "expected red") for step in result["steps"]
    )


def _acceptance_commit(project: Path, ref: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
        cwd=project,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout.strip()


def _acceptance_remote_ref_tips(project: Path, patterns: tuple[str, ...]) -> str:
    # A push refspec's '*' spans slashes, unlike a for-each-ref glob. The validated
    # patterns end in '/*', so use their directory prefixes to include nested refs.
    prefixes = [pattern.removesuffix("*") for pattern in patterns]
    refs = subprocess.run(
        ["git", "for-each-ref", "--sort=refname", "--format=%(refname) %(objectname)", *prefixes],
        cwd=project,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    if refs.stderr:  # Git can warn and skip a broken ref while exiting successfully.
        raise ValueError("could not reliably enumerate remote refs")
    return refs.stdout


def _acceptance_setup_write_roots(
    project: Path,
    data_dir: Path,
    defaults: ProjectDefaults,
    host_env: dict[str, str],
    run_env: dict[str, str],
) -> list[str]:
    setup = defaults.setup_config
    if not defaults.setup or setup.sandbox == "host" or not setup.write:
        return []
    project_env = expand_env(defaults.env, {**host_env, **run_env})
    env = command_environment({**run_env, **project_env}, base=host_env)
    # Match prepare_setup's environment defaults without creating its directories.
    cache = data_dir.expanduser().resolve() / "setup-cache" / project_slug(project)
    env.setdefault("npm_config_cache", str(cache / "npm"))
    env.setdefault("PIP_CACHE_DIR", str(cache / "pip"))
    for template in setup.write:
        expanded = Template(template).safe_substitute(env)
        if "\0" in expanded or (
            (expanded == "~" or expanded.startswith("~/")) and "\0" in env.get("HOME", "")
        ):
            raise ValueError("setup write root depends on a particular preflight run")
    return [str(root) for root in setup_write_paths(setup, project, env)]


def _acceptance_cache_key(
    spec: TaskSpec,
    steps: list[VerifyStep],
    data_dir: Path,
    *,
    config: dict[str, Any],
    candidates: tuple[str, ...],
) -> tuple[str, str] | None:
    from helmraiser.cli.supervisor import code_version
    from helmraiser.loop.runner import helmraiser_env

    try:
        snapshot = os.environ.get(SNAPSHOT_ENV)
        version = code_version(ref=snapshot) if snapshot is not None else code_version()
        if version is None:
            return None
        project = spec.project.resolve(strict=True)
        ref = _acceptance_ref(spec)
        commit = _acceptance_commit(project, ref)
        defaults = load_project_defaults(project)
        # Do not publish or reuse a cache entry for a stale list of steps.
        if _acceptance_steps(spec, defaults) != steps:
            return None
        host_env = dict(os.environ)
        # NUL marks per-run values that cannot be resolved to a stable path.
        run_env = helmraiser_env("\0", Path("\0"), Path("\0"), commit)
        template_env = {name: value for name, value in host_env.items() if name not in run_env}
        verify_hosts = hosts_for_project(config, project, "verify")
        inputs = {
            "project": str(project),
            "commit": commit,
            "steps": [asdict(step) for step in steps],
            "setup": defaults.setup,
            "setup_config": asdict(defaults.setup_config),
            "setup_write_roots": _acceptance_setup_write_roots(
                project, data_dir, defaults, host_env, run_env
            ),
            # Keep templates too: a runtime reference and its escaped literal can
            # expand to the same string here but have different values in preflight.
            "env": defaults.env,
            "expanded_env": expand_env(defaults.env, template_env),
            "services": [
                {**asdict(service), "expanded_env": expand_env(service.env, template_env)}
                for service in defaults.services
            ],
            "deny_read": defaults.deny_read,
            "worktree_dir": str(worktree_manager(project).worktree_dir),
            "code_tree": version.tree,
            "hosts": [host.name for host in verify_hosts],
            "host_endpoints": [
                (host.ssh, host.port, str(host.root), str(host.identity) if host.identity else None)
                for host in verify_hosts
            ],
        }
        if verify_hosts and defaults.remote_refs:
            inputs["remote_refs"] = defaults.remote_refs
            inputs["remote_ref_tips"] = _acceptance_remote_ref_tips(project, defaults.remote_refs)
        if candidates:
            # Implicit expected-red checks look for candidate files at checkout HEAD,
            # even when the acceptance commands run on a different branch.
            inputs["candidates"] = candidates
            inputs["candidate_head"] = (
                commit if ref == "HEAD" else _acceptance_commit(project, "HEAD")
            )
        encoded = json.dumps(inputs, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (OSError, subprocess.SubprocessError, TypeError, ValueError, RuntimeError):
        return None
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest(), commit


def _load_acceptance_entry(path: Path) -> tuple[dict[str, Any], int | float]:
    if not S_ISREG(path.stat().st_mode):
        raise ValueError("not a regular cache file")
    entry: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(entry, dict):
        raise ValueError("invalid cache entry")
    created_at: object = entry.get("created_at")
    if (
        not isinstance(created_at, (int, float))
        or isinstance(created_at, bool)
        or not isfinite(created_at)
    ):
        raise ValueError("invalid cache timestamp")
    return entry, created_at


def _valid_cached_result(
    result: object, steps: list[VerifyStep], *, has_candidates: bool
) -> TypeGuard[dict[str, Any]]:
    if (
        not isinstance(result, dict)
        or result.keys() != {"summary", "error", "steps"}
        or result["error"] is not None
        or not isinstance(result["steps"], list)
        or len(result["steps"]) != len(steps)
    ):
        return False
    for record, step in zip(result["steps"], steps, strict=True):
        if not (
            isinstance(record, dict)
            and record.keys() == {"name", "exit_code", "seconds", "class", "hint", "tail"}
            and record["name"] == step.name
            and (record["exit_code"] is None or type(record["exit_code"]) is int)
            and type(record["seconds"]) in (int, float)
            and 0 <= record["seconds"] < float("inf")
            and (record["hint"] is None or isinstance(record["hint"], str))
            and record["tail"] == ""
        ):
            return False
        exit_code = record["exit_code"]
        if exit_code != 0 and record["hint"] is not None:
            return False  # The live classifier calls this sandbox, not expected red.
        if step.red_on_base and exit_code in (None, 0):
            return False
        if record["class"] != ("green" if exit_code == 0 else "expected red"):
            return False
        if record["class"] == "expected red" and not (step.red_on_base or has_candidates):
            return False
    summary = (
        "expected red"
        if any(step["class"] == "expected red" for step in result["steps"])
        else "green"
    )
    return result["summary"] == summary and _check_passed(result)


def _read_acceptance_cache(
    path: Path, commit: str, steps: list[VerifyStep], *, has_candidates: bool
) -> dict[str, Any] | None:
    try:
        entry, created_at = _load_acceptance_entry(path)
        result: object = entry.get("result")
        if (
            entry.get("commit") == commit
            and 0 <= time() - created_at < _ACCEPTANCE_CACHE_TTL
            and _valid_cached_result(result, steps, has_candidates=has_candidates)
        ):
            return {
                **result,
                "reused": {
                    "created_at": datetime.fromtimestamp(created_at, UTC).isoformat(),
                    "commit": commit,
                },
            }
    except FileNotFoundError:
        return None
    except (OSError, ValueError, OverflowError, RecursionError):
        pass
    with suppress(OSError):
        path.unlink(missing_ok=True)
    return None


def _prune_acceptance_cache(directory: Path, now: float) -> None:
    with suppress(OSError):
        for path in directory.iterdir():
            if _ACCEPTANCE_CACHE_FILE.fullmatch(path.name):
                with suppress(OSError, ValueError, OverflowError, RecursionError):
                    _, created_at = _load_acceptance_entry(path)
                    if now - created_at >= _ACCEPTANCE_CACHE_TTL:
                        path.unlink()


def _write_acceptance_cache(path: Path, commit: str, result: dict[str, Any]) -> None:
    temp_path = None
    now = time()
    try:
        # Keep the live result intact, but never persist command output.
        cached_result = {**result, "steps": [{**step, "tail": ""} for step in result["steps"]]}
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as tmp:
            temp_path = Path(tmp.name)
            json.dump(
                {"created_at": now, "commit": commit, "result": cached_result}, tmp, allow_nan=False
            )
        temp_path.replace(path)
    except (OSError, TypeError, ValueError, RecursionError):
        if temp_path is not None:
            with suppress(OSError):
                temp_path.unlink(missing_ok=True)
        return
    _prune_acceptance_cache(path.parent, now)


def check_acceptance(
    spec: TaskSpec,
    *,
    config: dict[str, Any],
    data_dir: Path,
    recheck: bool = False,
    wait: bool = True,
    on_wait: Callable[[dict[str, Any]], None] | None = None,
    on_admitted: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Return the normalized acceptance check without preparing retry feedback."""
    steps = _acceptance_steps(spec, load_project_defaults(spec.project))
    candidates = (
        _preflight_candidate_files(spec) if any(not step.red_on_base for step in steps) else ()
    )
    identity = _acceptance_cache_key(spec, steps, data_dir, config=config, candidates=candidates)
    if identity is not None:
        key, commit = identity
        path = data_dir / "intake-checks" / f"{key}.json"
        if not recheck:
            cached = _read_acceptance_cache(path, commit, steps, has_candidates=bool(candidates))
            if cached is not None:
                return cached

    checked = run_acceptance_check(
        spec,
        config=config,
        data_dir=data_dir,
        wait=wait,
        on_wait=on_wait,
        on_admitted=on_admitted,
        steps=steps,
    )
    payload = checked.payload or {}
    host = payload.get("host")
    if identity is not None:
        fallback = host.get("fallback") if host is not None else None
        if not _check_passed(checked.result):
            if recheck:
                with suppress(OSError):
                    path.unlink(missing_ok=True)
        elif (
            (not fallback or fallback.startswith("ineligible:"))
            and payload.get("head") == commit
            and _acceptance_cache_key(spec, steps, data_dir, config=config, candidates=candidates)
            == identity
        ):
            _write_acceptance_cache(path, commit, checked.result)
    return {**checked.result, **{key: payload[key] for key in ("host", "wait") if key in payload}}


def _scope_warnings(spec: TaskSpec) -> list[str]:
    return (
        outside_paths_warnings(spec)
        + body_outside_paths_warnings(spec)
        + large_budget_warnings(spec)
    )


_SCOPE_ADDITION_KEYS = ("related_tests_added", "co_change_added")


def _scope_additions(spec: TaskSpec) -> dict[str, list[Any]]:
    """Keep the provenance of intake-added paths independently of approval."""
    stamp = spec.extra.get("intake")
    if not isinstance(stamp, dict):
        return {}
    return {
        key: recorded
        for key in _SCOPE_ADDITION_KEYS
        if isinstance(recorded := stamp.get(key), list)
    }


CO_CHANGE_ADVISORY_PREFIX = "co-change rule for "


def _select_co_change(
    matches: tuple[CoChangeMatch, ...], related_additions: list[str], *, eligible: bool
) -> tuple[list[str], list[str]]:
    additions: list[str] = []
    advisories: list[str] = []
    seen = set(related_additions)
    for match in matches:
        rule = match.rule
        if eligible and rule.mode == "add":
            for entry in match.uncovered:
                if entry not in seen:
                    additions.append(entry)
                    seen.add(entry)
        else:
            advisories.append(
                f"{CO_CHANGE_ADVISORY_PREFIX}{rule.when}: also changes {', '.join(rule.add)}"
                " — add them to paths if the change may need to update them"
            )
    return additions, advisories


@dataclass(frozen=True)
class RelatedTestsPreview:
    count: int
    would_add: list[str]
    co_change_would_add: list[str]
    notes: list[str]


@dataclass(frozen=True)
class Prepared:
    spec: TaskSpec
    proposal: dict[str, Any] | None
    notes: list[str]
    check: dict[str, Any] | None
    source_text: str
    was_queued: bool
    edited: bool = False
    scope_additions: dict[str, list[Any]] = dataclass_field(default_factory=dict)

    @property
    def spec_for_save(self) -> TaskSpec:
        """A saved draft needs its scope history, but not the old approval stamp."""
        if self.spec.status != "draft" or not self.scope_additions:
            return self.spec
        return replace(self.spec, extra={**self.spec.extra, "intake": self.scope_additions})

    def co_change_matches(self) -> tuple[CoChangeMatch, ...]:
        if not self.spec.paths:
            return ()
        rules = load_project_defaults(self.spec.project).co_change
        if not rules:
            return ()
        intake_added = {
            path
            for recorded in self.scope_additions.values()
            for path in recorded
            if isinstance(path, str)
        }
        return match_co_change(
            self.spec.paths, rules, tracked_files(self.spec.project), intake_added=intake_added
        )

    @property
    def passed(self) -> bool:
        return self.check is None or _check_passed(self.check)

    @property
    def scope_notes(self) -> list[str]:
        _, advisories = _select_co_change(self.co_change_matches(), [], eligible=False)
        return _scope_warnings(self.spec) + related_tests_warnings(self.spec) + advisories

    @property
    def preview(self) -> RelatedTestsPreview:
        candidates = related_tests_outside_scope(self.spec.paths, self.spec.project)
        notes = _scope_warnings(self.spec)
        eligible = bool(self.spec.paths) and not self.was_queued and not self.edited
        would_add: list[str] = []
        if candidates and eligible:
            would_add, omitted = split_ranked_related_tests(candidates)
            notes.append("Would add related tests to paths: " + ", ".join(would_add))
            if omitted:
                notes.append(related_tests_cut_note(len(would_add), omitted))
        else:
            notes += related_tests_warnings(self.spec, candidates)
        co_change, advisories = _select_co_change(
            self.co_change_matches(), would_add, eligible=eligible
        )
        if co_change:
            notes.append("Would add co-change paths to paths: " + ", ".join(co_change))
        if would_add or co_change:
            notes.append(
                "Preview only: additions require a task that is neither queued nor active "
                "in the ledger; check-only does not check queue eligibility."
            )
        return RelatedTestsPreview(len(candidates), would_add, co_change, notes + advisories)


@dataclass(frozen=True)
class Queued:
    task_id: str
    spec: TaskSpec
    notes: list[str]
    related_tests_count: int
    related_tests_added: list[str]
    co_change_added: list[str]


REPORTED_INTAKE_MESSAGE = "task is reported; run helmraiser drafts promote before intake"


@dataclass(frozen=True)
class Refused:
    message: str
    errors: list[str] | None = None
    check: dict[str, Any] | None = None
    notes: list[str] = dataclass_field(default_factory=list)


def prepare(
    spec: TaskSpec,
    *,
    adapter: PiAdapter | None,
    model: ModelSpec | None,
    config: dict[str, Any],
    data_dir: Path,
    approve: bool,
    allow_auto: bool = False,
    check: bool = False,
    recheck: bool = False,
    on_proposal: Callable[[TaskSpec], None] | None = None,
    wait: bool = True,
    on_wait: Callable[[dict[str, Any]], None] | None = None,
) -> Prepared | Refused:
    """Prepare without saving; for a fresh no-wait check, notify the caller on admission."""
    if spec.status == "reported":
        return Refused(REPORTED_INTAKE_MESSAGE)
    source_text = spec.source_path.read_bytes().decode("utf-8")
    was_queued = spec.status == "queued"
    requires_approval = load_project_defaults(spec.project).require_approval
    outcome = run_intake(
        spec,
        config=config,
        adapter=adapter,
        model=model,
        data_dir=data_dir,
        allow_auto=allow_auto and not requires_approval,
        approve=approve,
        collect_scope_warnings=False,
    )
    if requires_approval and allow_auto:
        outcome.notes.append("project requires approval; --allow-auto ignored")
    if outcome.errors:
        return Refused("acceptance block is not valid for queueing", outcome.errors)
    prepared = Prepared(
        outcome.spec,
        outcome.proposal,
        outcome.notes,
        None,
        source_text,
        was_queued,
        scope_additions=_scope_additions(spec),
    )
    notify = on_proposal if outcome.proposal is not None else None

    def save_proposal_if_current() -> None:
        nonlocal notify
        save = notify
        notify = None
        # The draft may have been reported or otherwise changed since intake started.
        if save is not None and _task_file_matches(spec.source_path, source_text.encode("utf-8")):
            save(prepared.spec_for_save)

    if not check or wait:
        save_proposal_if_current()
    if check:
        checked = check_acceptance(
            outcome.spec,
            config=config,
            data_dir=data_dir,
            recheck=recheck,
            wait=wait,
            on_wait=on_wait,
            on_admitted=save_proposal_if_current if notify is not None else None,
        )
        # Cache hits and start errors do not reach admission. Busy checks raise instead.
        save_proposal_if_current()
        return replace(prepared, check=checked)
    return prepared


def _never_startable_warning(never: dict[str, Any]) -> str:
    return (
        f"{never['reason']} (caps are not enforced, so it may run now): "
        f"{never_startable_text(never)}"
    )


def _with_scope_additions(spec: TaskSpec, key: str, additions: list[str]) -> TaskSpec:
    stamp = dict(spec.extra["intake"])
    recorded = stamp.get(key)
    previous = [p for p in recorded if isinstance(p, str)] if isinstance(recorded, list) else []
    stamp[key] = list(dict.fromkeys([*previous, *additions]))
    return replace(
        spec,
        paths=(*(spec.paths or ()), *additions),
        extra={**spec.extra, "intake": stamp},
    )


def _task_file_matches(path: Path, expected: bytes) -> bool:
    try:
        return path.read_bytes() == expected
    except FileNotFoundError:
        return False


def _save_task_document(spec: TaskSpec, ledger: Ledger, document: str, original: bytes) -> str:
    path = spec.source_path
    written = document.encode("utf-8")
    try:
        path.write_bytes(written)
        return ledger.upsert_task(spec, document)
    except BaseException:
        # An interruption may leave an uncommitted transaction on this connection.
        # Reopen before checking whether the ledger actually saved the new document.
        with suppress(Exception):
            ledger.close()
            row = ledger.get_task(spec.task_id)
            if (row is None or row["snapshot"] != document) and _task_file_matches(path, written):
                path.write_bytes(original)
        raise


def queue(
    prepared: Prepared,
    ledger: Ledger,
    *,
    config: dict[str, Any],
    auto_queue_guard: Callable[[TaskSpec], str | None] | None = None,
) -> Queued | Refused:
    """Save the prepared draft or queued task to its file and the ledger."""
    spec = prepared.spec_for_save
    source_bytes = prepared.source_text.encode("utf-8")
    notes: list[str] = []
    never = never_startable(config, spec)
    if never is not None:
        if caps_enforcement(ledger, config)[0]:
            if spec.status != "draft":
                return Refused(
                    f"refusing to queue {spec.id}: {never['reason']}: {never_startable_text(never)}",
                    check=prepared.check,
                )
            notes.append(
                f"{never['reason']}: {never_startable_text(never)}; intake --yes will refuse it"
            )
        else:
            notes.append(_never_startable_warning(never))

    def stale_task_file(
        matches: tuple[CoChangeMatch, ...], warnings: list[str] | None = None
    ) -> Refused:
        _, advisories = _select_co_change(matches, [], eligible=False)
        return Refused(
            f"task file for {spec.id} changed or disappeared during intake; rerun intake",
            check=prepared.check,
            notes=notes + (warnings or []) + advisories,
        )

    if spec.status == "draft":
        matches = prepared.co_change_matches()
        _, advisories = _select_co_change(matches, [], eligible=False)
        spec = replace(
            spec, extra={key: value for key, value in spec.extra.items() if key != "queued_by"}
        )
        if not _task_file_matches(spec.source_path, source_bytes):
            return stale_task_file(matches)
        write_task(spec, spec.source_path)
        try:
            key = ledger.upsert_task(spec, spec.source_path.read_text(encoding="utf-8"))
        except TaskActive as exc:
            return Refused(str(exc), notes=advisories)
        return Queued(key, spec, notes + advisories, 0, [], [])

    scope = queued_scope(prepared, ledger)
    if isinstance(scope, Refused):
        return scope
    spec = scope.spec
    extra = dict(spec.extra)
    if auto_queue_guard is None:
        extra.pop("queued_by", None)
    else:
        if reason := auto_queue_guard(spec):
            return Refused(reason, check=prepared.check)
        extra["queued_by"] = "helmraiser"
        # Weekly limits fall back to this stamp if queued_at is cleared. Don't
        # count the time spent checking acceptance against the seven days.
        extra["intake"] = {
            **extra["intake"],
            "approved_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        }
    spec = replace(spec, extra=extra)
    document = render_task(spec)
    if not _task_file_matches(spec.source_path, source_bytes):
        return stale_task_file(scope.matches, scope.warnings)
    try:
        key = _save_task_document(spec, ledger, document, source_bytes)
    except TaskActive as exc:
        _, advisories = _select_co_change(scope.matches, [], eligible=False)
        return Refused(str(exc), check=prepared.check, notes=advisories)
    return Queued(
        key,
        spec,
        notes + scope.warnings + scope.notes,
        scope.count,
        scope.related_tests_added,
        scope.co_change_added,
    )


@dataclass(frozen=True)
class QueuedScope:
    spec: TaskSpec
    warnings: list[str]
    notes: list[str]
    count: int
    related_tests_added: list[str]
    co_change_added: list[str]
    matches: tuple[CoChangeMatch, ...]


def queued_scope(prepared: Prepared, ledger: Ledger) -> QueuedScope | Refused:
    """Calculate the scope of an approved task without writing it."""
    spec = prepared.spec_for_save
    matches = prepared.co_change_matches()
    warnings: list[str] = []
    eligible = False
    additions: list[str] = []
    omitted: list[str] = []
    count = 0
    if not prepared.edited:
        existing = ledger.get_task(spec.task_id)
        active = any(
            run["status"] not in TERMINAL_RUN_STATUSES
            for run in ledger.list_runs(task_id=spec.task_id)
        )
        eligible = (
            bool(spec.paths)
            and not prepared.was_queued
            and (existing is None or existing["status"] != "queued")
            and not active
        )
        candidates = related_tests_outside_scope(spec.paths, spec.project)
        count = len(candidates)
        if eligible and candidates:
            additions, omitted = split_ranked_related_tests(candidates)
            spec = _with_scope_additions(spec, "related_tests_added", additions)
        else:
            warnings += related_tests_warnings(spec, candidates)
    co_change_added, advisories = _select_co_change(matches, additions, eligible=eligible)
    if co_change_added:
        spec = _with_scope_additions(spec, "co_change_added", co_change_added)
    if additions or co_change_added:
        errors = validate_task(spec)
        if errors:
            return Refused("augmented task is not valid", errors)
    if not prepared.edited:
        warnings += _scope_warnings(spec)
    notes = advisories
    if additions:
        notes.append("Added related tests to paths: " + ", ".join(additions))
        if omitted:
            notes.append(related_tests_cut_note(len(additions), omitted))
    if co_change_added:
        notes.append("Added co-change paths to paths: " + ", ".join(co_change_added))
    return QueuedScope(spec, warnings, notes, count, additions, co_change_added, matches)


def run_intake(
    spec: TaskSpec,
    *,
    config: dict[str, Any],
    adapter: PiAdapter | None,
    model: ModelSpec | None,
    data_dir: Path,
    allow_auto: bool,
    approve: bool = True,
    collect_scope_warnings: bool = True,
    feedback: str | None = None,
) -> IntakeOutcome:
    """Merge the model's proposal (if any) into ``spec`` and validate it as queued.

    With ``approve=False`` the result is a proposed draft (``status: draft``,
    no ``intake`` stamp) but validation still checks it as queued.
    """
    notes: list[str] = []
    proposal: dict[str, Any] | None = None

    def finish(final_spec: TaskSpec, errors: list[str]) -> IntakeOutcome:
        if final_spec.risk in RISKS:
            reason = f" ({final_spec.risk_reason})" if final_spec.risk_reason else ""
            notes.append(f"risk: {final_spec.risk}{reason}")
        else:
            notes.append("risk: not assessed")
        return IntakeOutcome(final_spec, proposal, notes, errors)

    if refused := protected_path_errors(spec):  # no acceptance block makes it startable
        return finish(spec, refused)
    frontmatter = spec_to_frontmatter(spec)
    original_models = frontmatter.get("models", {})

    if adapter is not None and not validate_task(replace(spec, status="queued")):
        notes.append("task already carries a valid acceptance block; intake model not asked")
    elif adapter is not None:
        if model is None:
            raise ValueError("intake model not configured")
        proposal = propose_acceptance(spec, adapter, model, data_dir, config, feedback=feedback)
        if spec.policy is not None and "policy" in proposal:
            proposal["policy"] = spec.policy
            notes.append(f"intake kept the file's policy: {spec.policy}")
        elif proposal.get("policy") == "auto" and not allow_auto:
            proposal["policy"] = "review"
            notes.append("proposal asked for policy auto; set to review (pass --allow-auto)")
        if spec.risk is not None:
            proposal.pop("risk", None)
            proposal.pop("risk_reason", None)
        elif "risk" in proposal or "risk_reason" in proposal:
            proposed_risk = proposal.get("risk")
            proposed_reason = proposal.get("risk_reason")
            if not isinstance(proposed_risk, str) or proposed_risk not in RISKS:
                proposal.pop("risk", None)
                proposal.pop("risk_reason", None)
                notes.append("proposal's risk was invalid; task stays not assessed")
            elif "risk_reason" in proposal and (
                not isinstance(proposed_reason, str) or not proposed_reason.strip()
            ):
                proposal.pop("risk_reason")
                notes.append("proposal's risk_reason was invalid; omitted")
        proposed_isolation = proposal.get("isolation")
        if (
            isinstance(proposed_isolation, str)
            and proposed_isolation in ISOLATIONS
            and ISOLATIONS.index(proposed_isolation) < ISOLATIONS.index(spec.isolation)
        ):
            proposal["isolation"] = spec.isolation
            notes.append(
                f"proposal asked for isolation {proposed_isolation}; kept {spec.isolation}"
            )
        notes += _strip_step_sandbox(proposal)
        notes += _flag_structural_steps(proposal)
        notes += _flag_shell_syntax_steps(proposal)
        if spec.plan_explicit and "plan" in proposal:
            proposal["plan"] = spec.plan
        had_models = "models" in proposal
        proposed_models = proposal.pop("models", None)
        candidates = proposed_models if isinstance(proposed_models, dict) else {}
        models = _intake_model_overrides(
            original_models, {**candidates, **original_models}, config, spec.project
        )
        if models:
            frontmatter["models"] = models
            if had_models:
                proposal["models"] = models
        else:
            frontmatter.pop("models", None)
        frontmatter.update(proposal)
    else:
        notes.append("no intake adapter available; validating the file's own acceptance block")

    if approve:
        frontmatter["status"] = "queued"
        frontmatter["intake"] = {
            **_scope_additions(spec),
            **({"model": model.render()} if model is not None else {}),
            "approved_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    else:
        frontmatter["status"] = "draft"
        frontmatter.pop("intake", None)
    try:
        merged = parse_task(serialize_frontmatter(frontmatter, spec.body), spec.source_path, config)
    except TaskLoadError as exc:
        return finish(spec, [str(exc)])
    if collect_scope_warnings:
        notes += _scope_warnings(merged)
        notes += related_tests_warnings(merged)
    return finish(merged, validate_task(replace(merged, status="queued")))
