"""Host-side protocol tests; Git is local and srt and Docker are fakes."""

from __future__ import annotations

import json
from dataclasses import asdict
from uuid import UUID

import pytest

from helmraiser.loop import host_exec
from helmraiser.task.model import EvidenceStep, VerifyStep
from helmraiser.task.project import ServiceSpec

RUN_ID = "9a672ccf-6fe4-4a3c-8d5c-61a779d5290a"
PROJECT = "example"


def request_for(head: str = "a" * 40, **fields) -> dict:
    return {
        "protocol": 1,
        "run_id": RUN_ID,
        "project": PROJECT,
        "head": head,
        "base": head,
        "kind": "verify",
        "log_prefix": "verify-3",
        "steps": [],
        "env": {},
        "setup": None,
        "services": [],
        "allowed_domains": [],
        "deny_read": [],
        "tail_lines": 120,
        "excerpt_lines": 300,
        "excerpt_chars": 30000,
        **fields,
    }


def verify_step(**fields) -> dict:
    return {"name": "check", "run": "true", "timeout": 10, **fields}


def evidence_step(**fields) -> dict:
    return {**verify_step(), "criteria": "a report exists", "artifacts": ["report.txt"], **fields}


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"protocol": -7, "project": ".."}, "protocol: host speaks 1, request -7"),
        ({"protocol": True}, "protocol"),
        ({"protocol": "1"}, "protocol"),
        ({"unknown": 1}, "unknown fields"),
        ({"run_id": "../run"}, "UUID"),
        ({"project": "../repo"}, "project"),
        ({"log_prefix": "../run"}, "log_prefix"),
        ({"head": "main"}, "head"),
        ({"base": "a" * 40 + "^"}, "base"),
        ({"kind": []}, "kind"),
        ({"tail_lines": -1}, "tail_lines"),
        ({"excerpt_chars": False}, "excerpt_chars"),
        ({"steps": {}}, "steps"),
        ({"steps": [None]}, "step"),
        ({"steps": [{"name": "missing run and timeout"}]}, "missing"),
        ({"steps": [verify_step(run="echo a\0b")]}, "step.run"),
        ({"steps": [verify_step(timeout=True)]}, "step.timeout"),
        ({"steps": [verify_step(timeout=0)]}, "step.timeout"),
        ({"steps": [verify_step(red_on_base=1)]}, "step.red_on_base"),
        ({"steps": [verify_step(sandbox="host")]}, "step.sandbox"),
        ({"kind": "evidence", "steps": [evidence_step(sandbox="host")]}, "step.sandbox"),
        ({"kind": "evidence", "steps": [evidence_step(artifacts=["a/../b"])]}, "relative globs"),
        ({"kind": "evidence", "steps": [evidence_step(artifacts=["/b"])]}, "relative globs"),
        ({"env": {"BAD\n": "value"}}, "environment variable"),
        ({"env": {"HELMRAISER_WORKTREE": "elsewhere"}}, "reserved"),
        ({"env": {"NAME": 3}}, "env.NAME"),
        ({"allowed_domains": [True]}, "allowed_domains"),
        ({"deny_read": "secret"}, "deny_read"),
        ({"setup": {"command": "true"}}, "setup missing"),
        ({"services": [{"name": "db", "image": " --flag", "port": 123}]}, "service.image"),
        ({"services": [{"name": "db", "image": "db:1", "port": True}]}, "services.db.port"),
        (
            {
                "services": [
                    {"name": "db", "image": "db:1", "port": 123, "provides": {"DB": "{port:03}"}}
                ]
            },
            "service.provides.DB",
        ),
        (
            {
                "services": [
                    {
                        "name": "db",
                        "image": "db:1",
                        "port": 123,
                        "provides": {"HELMRAISER_RUN_ID": "other"},
                    }
                ]
            },
            "reserved",
        ),
    ],
)
def test_request_validation(fields, message):
    with pytest.raises(ValueError, match=message):
        host_exec._parse_request(request_for(**fields))


def test_missing_or_nonobject_request():
    for request in ([], None):
        with pytest.raises(ValueError, match="request must be an object"):
            host_exec._parse_request(request)
    request = request_for()
    del request["protocol"]
    with pytest.raises(ValueError, match="protocol must be an integer"):
        host_exec._parse_request(request)


@pytest.mark.parametrize(
    ("kind", "step"),
    [
        ("verify", VerifyStep("test", "exit 0")),
        ("evidence", EvidenceStep("collect", "exit 0", ("nested/**/*.txt",), "Criterion")),
    ],
)
def test_serialized_step_and_service_fields(kind, step):
    service = ServiceSpec("db", "db:1", 123, provides={"DB": "{{db}} {host}:{port}"})
    setup = {"command": "true", "key": "key", "allowed_domains": [], "write": [], "sandbox": None}
    raw = request_for(
        head="A" * 64,
        run_id=UUID(RUN_ID).hex.upper(),
        kind=kind,
        steps=[asdict(step)],
        services=[asdict(service)],
        setup=setup,
    )
    parsed = host_exec._parse_request(json.loads(json.dumps(raw)))
    assert parsed.run_id == RUN_ID
    assert parsed.head == "a" * 64
    assert parsed.services == (service,)
    assert getattr(parsed, f"{kind}_steps") == (step,)
    assert parsed.setup is not None and parsed.setup.config.allowed_domains == ()
