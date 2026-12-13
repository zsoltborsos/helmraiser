"""Local client for running a governed run's step batch on a remote host."""

from __future__ import annotations

import fcntl
import hashlib
import re
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from string import Template
from typing import Any, BinaryIO, Literal, TypedDict

from helmraiser import hosts
from helmraiser.loop import host_exec
from helmraiser.task.model import EvidenceStep, VerifyStep
from helmraiser.task.project import ServiceSpec


class StepSetup(TypedDict):
    command: str
    key: str
    sandbox: str | None
    write: tuple[str, ...]
    allowed_domains: tuple[str, ...]


@dataclass(frozen=True)
class StepBatch:
    run_id: str
    project: Path
    head: str
    base: str
    kind: Literal["verify", "evidence"]
    log_prefix: str
    steps: tuple[VerifyStep | EvidenceStep, ...]
    env: dict[str, str]
    setup: StepSetup | None
    services: tuple[ServiceSpec, ...]
    allowed_domains: tuple[str, ...]
    deny_read: tuple[str, ...]
    tail_lines: int
    excerpt_lines: int
    excerpt_chars: int
    isolation_level: str
    evidence_dir: Path
    logs_dir: Path

    def request(self) -> dict[str, Any]:
        steps = []
        for step in self.steps:
            raw = asdict(step)
            if isinstance(step, EvidenceStep):
                raw["artifacts"] = list(step.artifacts)
            steps.append(raw)
        setup = self.setup
        return {
            "protocol": host_exec.PROTOCOL,
            "run_id": self.run_id,
            "project": project_key(self.project),
            "head": self.head,
            "base": self.base,
            "kind": self.kind,
            "log_prefix": self.log_prefix,
            "steps": steps,
            "env": dict(self.env),
            "setup": (
                {
                    **setup,
                    "write": list(setup["write"]),
                    "allowed_domains": list(setup["allowed_domains"]),
                }
                if setup is not None
                else None
            ),
            "services": [
                {**asdict(service), "command": list(service.command), "ready": list(service.ready)}
                for service in self.services
            ],
            "allowed_domains": list(self.allowed_domains),
            "deny_read": list(self.deny_read),
            "tail_lines": self.tail_lines,
            "excerpt_lines": self.excerpt_lines,
            "excerpt_chars": self.excerpt_chars,
        }


def project_key(project: Path) -> str:
    """Name a primary checkout on the host, even if its basename is shared."""
    resolved = project.resolve()
    name = re.sub(r"[^A-Za-z0-9._-]", "-", resolved.name) or "project"
    if not name[0].isalnum():
        name = f"project-{name}"
    return f"{name}-{hashlib.sha1(str(resolved).encode()).hexdigest()[:10]}"


def ineligible_reason(batch: StepBatch) -> str | None:
    """Say why this batch needs the local environment, without expanding templates."""
    if batch.isolation_level != "process":
        return "requires process isolation"
    if any(step.sandbox == "host" for step in batch.steps):
        return "step uses sandbox: host"

    templates = list(batch.env.values())
    for service in batch.services:
        templates.extend(service.env.values())
    if (setup := batch.setup) is not None:
        templates.extend(
            (setup["command"], setup["key"], *setup["write"], *setup["allowed_domains"])
        )
    for template in templates:
        for match in Template.pattern.finditer(template):
            name = match["named"] or match["braced"]
            if name and not name.startswith("HELMRAISER_"):
                return f"references local variable {name}"

    probe = subprocess.run(
        ["git", "--no-replace-objects", "cat-file", "-e", f"{batch.head}:.gitmodules"],
        cwd=batch.project,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=5,
        check=False,
    )
    return ".gitmodules in head commit" if probe.returncode == 0 else None


def acquire_slot(host: hosts.Host, data_dir: Path) -> BinaryIO | None:
    """Lock the first free host slot; closing the returned file releases it."""
    directory = data_dir / "hosts" / host.name
    directory.mkdir(parents=True, exist_ok=True)
    for index in range(host.slots):
        slot = (directory / f"slot-{index}.lock").open("ab")
        try:
            fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            slot.close()
        except BaseException:
            slot.close()
            raise
        else:
            return slot
    return None
