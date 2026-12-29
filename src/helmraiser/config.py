"""Helmraiser configuration management.

Stores model profiles, budgets and pi settings in ~/.helmraiser/config.json.
"""

import copy
import json
import math
import os
import stat
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from helmraiser.task.model import TaskSpec

CONFIG_DIR = Path(os.environ.get("HELMRAISER_CONFIG_DIR", str(Path.home() / ".helmraiser")))
CONFIG_FILE = CONFIG_DIR / "config.json"

DEFAULT_PROFILES: dict[str, dict[str, str]] = {
    "intake": {"thinking": "high"},
    "plan": {"thinking": "high"},
    "implement": {"thinking": "high"},
    "fallback": {"thinking": "xhigh"},
    "review": {"thinking": "high"},
    "scout": {"thinking": "high"},
    "judge": {"thinking": "high"},
}

DEFAULT_BUDGET: dict[str, Any] = {
    "max_cost_usd": 5.0,
    "max_minutes": 90,
    "max_iterations": 4,
}

DEFAULT_RUN_COST_CEILING_USD = 50.0

# OpenCode Go monthly dollar limits per model id (without provider or ``:thinking``).
# ``deepseek-v4.1-flash`` was $60 during its promotion until 2026-09-27; the table
# uses the lasting $15.
OPENCODE_MONTHLY_LIMITS: dict[str, float] = {
    "glm-5.3-flash": 60,
    "glm-5.3": 15,
    "glm-5.2": 60,
    "glm-5.1": 60,
    "kimi-k3": 15,
    "kimi-k2.7-code": 60,
    "kimi-k2.6": 60,
    "longcat-2.0": 60,
    "mimo-v2.6-flash": 60,
    "mimo-v2.6-pro": 15,
    "mimo-v2.5": 60,
    "mimo-v2.5-pro": 15,
    "minimax-m3": 60,
    "minimax-m2.7": 60,
    "minimax-m2.5": 60,
    "muse-spark-1.3-contributor": 60,
    "muse-spark-1.2-contributor": 60,
    "qwen3.8-max": 15,
    "qwen3.8-flash": 30,
    "qwen3.7-max": 30,
    "qwen3.7-plus": 60,
    "qwen3.6-plus": 60,
    "deepseek-v4.1-flash": 15,
    "deepseek-v4-pro": 15,
    "deepseek-v4-flash": 30,
    "deepseek-v4-flash-vision-exp": 15,
    "hy4-preview": 30,
    "hy3": 60,
    "grok-4.7": 15,
    "grok-4.6": 15,
    "gpt-6-luna": 15,
    "gpt-5.6-luna": 15,
}

SUBSCRIPTION_TEMPLATES: dict[str, dict[str, Any]] = {
    "opencode-go": {
        "monthly_limit_usd": dict(OPENCODE_MONTHLY_LIMITS),
        "default_monthly_limit_usd": 15,
        "window_share": {"5h": 0.2, "week": 0.5, "month": 1.0},
        # Assumed Go spend of one run when deciding whether it may start (max_cost_usd
        # estimates the whole run, including review and fallback).
        "projection_usd": 1.0,
        "week_reset": {"weekday": 0, "hour_utc": 0},
        "month_reset": {"day": 17, "hour_utc": 17},
        "warn_at": 0.8,
        "stop_at": None,
        "live": "opencode-go-api",
    },
    # Live-only: no limits table, so Codex usage comes from the Omarchy
    # collector when available and there is no dollar estimate.
    "openai-codex": {
        "live": "omarchy-codex",
        "warn_at": 0.8,
        "stop_at": None,
    },
}

DEFAULT_REPORTED_CLOSE_DAYS = 30

DEFAULT_ROUTING: dict[str, Any] = {
    "target": 0.95,
    "margin": 0.02,
    "ramp_hours": 24,
    "scout": {
        "enabled": True,
        "focus_projects": [],
        "paused_projects": [],
        "max_pending_drafts": 3,
        "max_pending_per_lens": 2,
        "max_drafts_per_run": 3,
        "cooldown_hours": 24,
        "min_gap_hours": 1,
        "model": None,
        "triage": False,
        "auto_queue": {
            "projects": [],
            "kinds": ["tests"],
            "max_per_week": 5,
            "max_cost_usd_per_week": 15,
            "max_bad_runs_per_week": 2,
        },
        "reported_close_days": DEFAULT_REPORTED_CLOSE_DAYS,
        "idle": {
            "enabled": False,
            "idle_hours": 6,
            "max_per_day": 6,
            "lenses": ["docs", "tests", "cleanup", "housekeeping"],
            "projects": {},
        },
    },
    "plan": {"enabled": False},
    "implement": {"enabled": False, "codex_headroom": 0.15},
}

DEFAULT_CONFIG: dict[str, Any] = {
    # Spec §0: model profiles, per-run budgets, pi invocation.
    "profiles": {name: dict(spec) for name, spec in DEFAULT_PROFILES.items()},
    "budget": dict(DEFAULT_BUDGET),
    "run_cost_ceiling_usd": DEFAULT_RUN_COST_CEILING_USD,
    "subscriptions": {},
    "routing": copy.deepcopy(DEFAULT_ROUTING),
    "intake": {"avoid_models": []},
    "cleanup": {"failed_after_days": 7},
    "verify_tail_lines": 120,
    "verify_excerpt_lines": 300,
    "verify_excerpt_chars": 30000,
    "review_feedback_rounds": 1,
    "first_model_time_share": 0.6,
    "plan_time_share": 0.25,
    "review_min_minutes": 10,
    "notify": True,
    # The long-running worker (``work --watch``, ``worker start``): how many run
    # children it runs at once, how often it re-checks the queue when idle, and the projects
    # that ``work`` without ``--project`` leaves alone; and whether it restarts itself
    # once a commit changes Helmraiser's own code.
    "max_parallel_runs": 2,
    "max_runs_per_project": 1,
    "max_preflight_checks": 2,
    "worker_poll_seconds": 30,
    # Dependency-held PR base attempts have a cooldown independent of polling.
    "base_sync_interval_seconds": 300,
    "worker_exclude_projects": [],
    "worker_restart_on_code_change": True,
    # Named remote hosts and the primary checkouts that opt in to using them.
    "hosts": {},
    "remote_projects": {},
    "batch_max_concurrency": 4,
    "pi_bin": "pi",
    "pi_rpc_implement": False,
    # Computed at runtime from default_data_dir() when unset.
    "worktree_root": None,
}


WORK_MODEL_ROLES = ("plan", "implement", "fallback", "review")


def missing_models(
    config: dict[str, Any], roles: Iterable[str], task: "TaskSpec | None" = None
) -> list[str]:
    """Return requested roles without an explicit model, in request order."""
    from helmraiser.task.loader import resolve_models

    models = resolve_models(None, config)
    if task is not None:
        models.update(task.models)
    scout = config.get("routing", {}).get("scout", {}).get("model")
    return [
        role
        for role in roles
        if (
            not isinstance(scout, str) or not scout.strip()
            if role == "routing.scout.model"
            else role not in models or not models[role].model.strip()
        )
    ]


def models_not_configured_message(missing: Iterable[str]) -> str:
    return (
        f"models not configured: {', '.join(missing)}. Set them in ~/.helmraiser/config.json "
        "(see examples/config.json for a tried-and-working setup, or run the /helmraiser-setup skill)."
    )


def _fill_missing(defaults: dict[str, Any], values: dict[str, Any]) -> None:
    """Recursively copy missing dictionary defaults into ``values``."""
    for key, default in defaults.items():
        if key not in values:
            values[key] = copy.deepcopy(default)
        elif isinstance(default, dict) and isinstance(values[key], dict):
            _fill_missing(default, values[key])


def validate_run_limit(value: object, *, key: str = "max_runs_per_project") -> int:
    """Validate a concurrency limit."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{key} must be a positive integer")
    return value


def _validate_scout_auto_queue(value: object) -> None:
    key = "routing.scout.auto_queue"
    if not isinstance(value, dict):
        raise ValueError(f"{key} must be an object")
    projects = value["projects"]
    if not isinstance(projects, list) or not all(
        isinstance(path, str) and "\x00" not in path and Path(path).is_absolute()
        for path in projects
    ):
        raise ValueError(f"{key}.projects must be a list of absolute paths")
    kinds = value["kinds"]
    if not isinstance(kinds, list) or not all(kind in ("tests", "docs") for kind in kinds):
        raise ValueError(f"{key}.kinds must be a list containing only tests or docs")
    for limit in ("max_per_week", "max_bad_runs_per_week"):
        validate_run_limit(value[limit], key=f"{key}.{limit}")
    cost = value["max_cost_usd_per_week"]
    if (
        isinstance(cost, bool)
        or not isinstance(cost, (int, float))
        or cost <= 0
        or (isinstance(cost, float) and not math.isfinite(cost))
    ):
        raise ValueError(f"{key}.max_cost_usd_per_week must be a finite positive number")


def scout_auto_queue_enabled(config: dict[str, Any], project: Path) -> bool:
    """Whether the canonical project is explicitly opted in (independent of triage)."""
    scout = config.get("routing", {}).get("scout", {})
    projects = scout.get("auto_queue", {}).get("projects", [])
    return any(Path(path).resolve() == project for path in projects)


class ConfigError(ValueError):
    """The config file cannot be parsed as a JSON object."""


def load_config() -> dict[str, Any]:
    """Load ~/.helmraiser/config.json, creating defaults only if it is missing."""
    if not CONFIG_FILE.exists() and _write_config(DEFAULT_CONFIG, replace=False):
        return copy.deepcopy(DEFAULT_CONFIG)

    try:
        with open(CONFIG_FILE) as f:
            data: object = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object at the top level")
    except ValueError as exc:
        raise ConfigError(f"cannot parse {CONFIG_FILE}: {exc}; fix or remove the file") from exc

    # Fill in default values for missing keys
    for key, value in DEFAULT_CONFIG.items():
        if key not in data:
            data[key] = copy.deepcopy(value)
        elif key in ("profiles", "budget") and isinstance(data[key], dict):
            for sub_key, sub_val in value.items():
                data[key].setdefault(sub_key, sub_val)
        elif key == "subscriptions" and isinstance(data[key], dict):
            for sub_name, existing in data[key].items():
                template = SUBSCRIPTION_TEMPLATES.get(sub_name)
                if isinstance(existing, dict) and template is not None:
                    for sub_key, sub_val in template.items():
                        if sub_key not in existing:
                            existing[sub_key] = copy.deepcopy(sub_val)
        elif key in ("routing", "intake", "cleanup") and isinstance(data[key], dict):
            _fill_missing(value, data[key])

    intake = data["intake"]
    avoid_models = intake.get("avoid_models") if isinstance(intake, dict) else None
    if not isinstance(avoid_models, list) or not all(
        isinstance(model, str) for model in avoid_models
    ):
        raise ValueError("intake.avoid_models must be a list of strings")

    cleanup = data["cleanup"]
    days = cleanup.get("failed_after_days") if isinstance(cleanup, dict) else None
    if not isinstance(cleanup, dict) or (
        days is not None and (isinstance(days, bool) or not isinstance(days, int) or days <= 0)
    ):
        raise ValueError("cleanup.failed_after_days must be a positive integer or null")

    routing = data["routing"]
    scout = routing.get("scout") if isinstance(routing, dict) else None
    if isinstance(scout, dict):
        if not isinstance(scout["triage"], bool):
            raise ValueError("routing.scout.triage must be a boolean")
        validate_run_limit(scout["reported_close_days"], key="routing.scout.reported_close_days")
        _validate_scout_auto_queue(scout["auto_queue"])

    validate_run_limit(data["max_runs_per_project"])
    validate_run_limit(data["max_preflight_checks"], key="max_preflight_checks")
    ceiling = data["run_cost_ceiling_usd"]
    if (
        isinstance(ceiling, bool)
        or not isinstance(ceiling, (int, float))
        or not 0 < ceiling <= sys.float_info.max
    ):
        raise ValueError("run_cost_ceiling_usd must be a finite positive number")
    return data


def save_config(config: dict[str, Any]) -> None:
    """Save configuration to ~/.helmraiser/config.json atomically."""
    _write_config(config, replace=True)


def _write_config(config: dict[str, Any], *, replace: bool) -> bool:
    """Publish a complete config, returning False if another file won first creation."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    existing_mode = None
    if replace:
        try:
            existing_mode = stat.S_IMODE(CONFIG_FILE.stat().st_mode)
        except FileNotFoundError:
            pass

    tmp = CONFIG_DIR / f".config.json.{uuid4().hex}.tmp"
    # Let the umask set the default mode for a new config; otherwise start private.
    create_mode = 0o666 if existing_mode is None else 0o600
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, create_mode)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(config, f, indent=2, default=str)
            f.flush()
            if existing_mode is not None:
                os.chmod(tmp, existing_mode)
            os.fsync(f.fileno())
        if replace:
            os.replace(tmp, CONFIG_FILE)
        else:
            # Linking publishes the complete file only if the destination is still absent.
            try:
                os.link(tmp, CONFIG_FILE)
            except FileExistsError:
                return False
        return True
    finally:
        tmp.unlink(missing_ok=True)
