"""Host-side protocol for one governed run's verify or evidence batch."""

from __future__ import annotations

import re
from collections.abc import Set
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from helmraiser.task.model import EvidenceStep, VerifyStep
from helmraiser.task.project import ENV_NAME, SERVICE_NAME, ServiceSpec, SetupConfig, _services

PROTOCOL = 1

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SHA = re.compile(r"[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?")
_HOST_ENV = {
    "HELMRAISER_RUN_ID",
    "HELMRAISER_WORKTREE",
    "HELMRAISER_EVIDENCE_DIR",
    "HELMRAISER_BASE_SHA",
}
_REQUEST_FIELDS = {
    "protocol",
    "run_id",
    "project",
    "head",
    "base",
    "kind",
    "log_prefix",
    "steps",
    "env",
    "setup",
    "services",
    "allowed_domains",
    "deny_read",
    "tail_lines",
    "excerpt_lines",
    "excerpt_chars",
}


class _ProtocolMismatch(ValueError):
    pass


@dataclass(frozen=True)
class _Setup:
    command: str
    key: str
    config: SetupConfig


@dataclass(frozen=True)
class _BatchRequest:
    run_id: str
    project: str
    head: str
    base: str
    kind: Literal["verify", "evidence"]
    log_prefix: str
    verify_steps: tuple[VerifyStep, ...]
    evidence_steps: tuple[EvidenceStep, ...]
    env: dict[str, str]
    setup: _Setup | None
    services: tuple[ServiceSpec, ...]
    allowed_domains: tuple[str, ...]
    deny_read: tuple[str, ...]
    tail_lines: int
    excerpt_lines: int
    excerpt_chars: int


def _object(value: object, field: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"{field} must be an object with string keys")
    return value


def _fields(
    value: dict[str, Any], field: str, required: Set[str], optional: Set[str] = frozenset()
) -> None:
    missing = required - value.keys()
    unknown = value.keys() - required - optional
    if missing:
        raise ValueError(f"{field} missing: {', '.join(sorted(missing))}")
    if unknown:
        raise ValueError(f"{field} has unknown fields: {', '.join(sorted(unknown))}")


def _text(value: object, field: str, *, nonempty: bool = False) -> str:
    if not isinstance(value, str) or "\0" in value or re.search(r"[\ud800-\udfff]", value):
        raise ValueError(f"{field} must be a string without NULs or invalid Unicode")
    if nonempty and not value.strip():
        raise ValueError(f"{field} must not be empty")
    return value


def _array(value: object, field: str) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be an array")
    return value


def _strings(value: object, field: str, *, nonempty: bool = False) -> tuple[str, ...]:
    return tuple(_text(item, field, nonempty=nonempty) for item in _array(value, field))


def _integer(value: object, field: str, minimum: int | None = None) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{field} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{field} must be >= {minimum}")
    return value


def _safe_name(value: object, field: str) -> str:
    name = _text(value, field)
    if not _NAME.fullmatch(name):
        raise ValueError(f"invalid {field}")
    return name


def _project_name(value: object) -> str:
    return _safe_name(value, "project")


def _run_id(value: object) -> str:
    try:
        return str(UUID(_text(value, "run_id")))
    except ValueError:
        raise ValueError("run_id must be a UUID") from None


def _root_path(root: Path) -> Path:
    if not root.is_absolute():
        raise ValueError("root must be absolute")
    return root.resolve()


def _sha(value: object, field: str) -> str:
    sha = _text(value, field)
    if not _SHA.fullmatch(sha):
        raise ValueError(f"{field} must be a full hexadecimal commit SHA")
    return sha.lower()


def _env(value: object, field: str, *, reserved: bool = True) -> dict[str, str]:
    result = {}
    for name, item in _object(value, field).items():
        if not ENV_NAME.fullmatch(name):
            raise ValueError(f"{field}: invalid environment variable name {name!r}")
        if reserved and name in _HOST_ENV:
            raise ValueError(f"{field}: {name} is reserved")
        result[name] = _text(item, f"{field}.{name}")
    return result


def _parse_step(value: object, kind: Literal["verify", "evidence"]) -> VerifyStep | EvidenceStep:
    step = _object(value, "step")
    required = {"name", "run", "timeout"}
    if kind == "evidence":
        required |= {"artifacts", "criteria"}
    _fields(step, "step", required, {"sandbox", "red_on_base", "red_output"})
    if step.get("sandbox") is not None:
        raise ValueError("step.sandbox must be null (remote steps cannot run on the host)")
    name = _text(step["name"], "step.name", nonempty=True)
    run = _text(step["run"], "step.run", nonempty=True)
    timeout = _integer(step["timeout"], "step.timeout", 1)
    red_on_base = step.get("red_on_base", False)
    if not isinstance(red_on_base, bool):
        raise ValueError("step.red_on_base must be a boolean")
    red_output = step.get("red_output")
    if red_output is not None:
        red_output = _text(red_output, "step.red_output")
    if kind == "verify":
        return VerifyStep(name, run, timeout, red_on_base=red_on_base, red_output=red_output)
    artifacts = _strings(step["artifacts"], "step.artifacts", nonempty=True)
    if any(Path(pattern).is_absolute() or ".." in Path(pattern).parts for pattern in artifacts):
        raise ValueError("step.artifacts must be relative globs without '..'")
    criteria = _text(step["criteria"], "step.criteria")
    return EvidenceStep(
        name, run, artifacts, criteria, timeout, red_on_base=red_on_base, red_output=red_output
    )


def _parse_setup(value: object) -> _Setup | None:
    if value is None:
        return None
    setup = _object(value, "setup")
    _fields(setup, "setup", {"command", "key", "allowed_domains", "write", "sandbox"})
    sandbox = setup["sandbox"]
    if sandbox is not None and sandbox != "host":
        raise ValueError('setup.sandbox must be null or "host"')
    return _Setup(
        _text(setup["command"], "setup.command", nonempty=True),
        _text(setup["key"], "setup.key", nonempty=True),
        SetupConfig(
            write=_strings(setup["write"], "setup.write", nonempty=True),
            allowed_domains=_strings(
                setup["allowed_domains"], "setup.allowed_domains", nonempty=True
            ),
            sandbox=sandbox,
        ),
    )


def _parse_services(value: object) -> tuple[ServiceSpec, ...]:
    services = []
    for raw in _array(value, "services"):
        service = _object(raw, "service").copy()
        if not SERVICE_NAME.fullmatch(_text(service.get("name"), "service.name")):
            raise ValueError("invalid service.name")
        if _text(service.get("image"), "service.image").strip().startswith("-"):
            raise ValueError("service.image must not start with '-'")
        _env(service.get("env", {}), "service.env", reserved=False)
        for name, template in _env(service.get("provides", {}), "service.provides").items():
            if re.search(r"[{}]", re.sub(r"\{\{|\}\}|\{host\}|\{port\}", "", template)):
                raise ValueError(f"service.provides.{name} must use only {{host}} or {{port}}")
        _strings(service.get("command", []), "service.command")
        if "ready" in service:
            if not _strings(service["ready"], "service.ready"):
                del service["ready"]  # dataclass JSON uses [] for the omitted readiness argv
        services.append(service)
    return _services(services, Path("request"))


def _parse_request(value: object) -> _BatchRequest:
    raw = _object(value, "request")
    protocol = _integer(raw.get("protocol"), "protocol")
    if protocol != PROTOCOL:
        raise _ProtocolMismatch(f"protocol: host speaks {PROTOCOL}, request {protocol}")
    _fields(raw, "request", _REQUEST_FIELDS)
    kind = raw["kind"]
    if kind not in ("verify", "evidence"):
        raise ValueError('kind must be "verify" or "evidence"')
    steps = [_parse_step(step, kind) for step in _array(raw["steps"], "steps")]
    return _BatchRequest(
        run_id=_run_id(raw["run_id"]),
        project=_project_name(raw["project"]),
        head=_sha(raw["head"], "head"),
        base=_sha(raw["base"], "base"),
        kind=kind,
        log_prefix=_safe_name(raw["log_prefix"], "log_prefix"),
        verify_steps=tuple(step for step in steps if isinstance(step, VerifyStep)),
        evidence_steps=tuple(step for step in steps if isinstance(step, EvidenceStep)),
        env=_env(raw["env"], "env"),
        setup=_parse_setup(raw["setup"]),
        services=_parse_services(raw["services"]),
        allowed_domains=_strings(raw["allowed_domains"], "allowed_domains", nonempty=True),
        deny_read=_strings(raw["deny_read"], "deny_read", nonempty=True),
        tail_lines=_integer(raw["tail_lines"], "tail_lines", 0),
        excerpt_lines=_integer(raw["excerpt_lines"], "excerpt_lines", 0),
        excerpt_chars=_integer(raw["excerpt_chars"], "excerpt_chars", 0),
    )
