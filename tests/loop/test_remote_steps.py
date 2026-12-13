"""Local remote-step client tests, without live SSH or services."""

import hashlib
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from helmraiser import hosts
from helmraiser.loop import host_exec, remote_steps
from helmraiser.task.model import EvidenceStep, VerifyStep
from helmraiser.task.project import ServiceSpec, SetupConfig

RUN_ID = "155ed06e-b2ee-437f-8aec-77b4367bea19"


def _git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def batch(tmp_project, tmp_path):
    commit = _git(tmp_project, "rev-parse", "HEAD")
    return remote_steps.StepBatch(
        run_id=RUN_ID,
        project=tmp_project,
        head=commit,
        base=commit,
        kind="verify",
        log_prefix="verify",
        steps=(VerifyStep("verify", 'printf "%s\\n" "$HELMRAISER_WORKTREE"'),),
        env={},
        setup=None,
        services=(),
        allowed_domains=("registry.example",),
        deny_read=("private",),
        tail_lines=42,
        excerpt_lines=18,
        excerpt_chars=512,
        isolation_level="process",
        evidence_dir=tmp_path / "local/evidence",
        logs_dir=tmp_path / "local/logs",
    )


@pytest.mark.parametrize(
    ("kind", "step"),
    [
        ("verify", VerifyStep("check", "true", 19, red_on_base=True, red_output="error")),
        (
            "evidence",
            EvidenceStep("collect", "true", ("nested/*.txt",), "report", 23, red_on_base=True),
        ),
    ],
)
def test_request_matches_host_protocol(batch, kind, step):
    setup = {
        "command": "true",
        "key": "setup-key",
        "sandbox": "host",
        "write": ("${HELMRAISER_WORKTREE}/cache",),
        "allowed_domains": ("setup.example",),
    }
    service = ServiceSpec(
        "cache", "cache:1", 6379, env={"DIR": "$HELMRAISER_WORKTREE"}, command=("start",)
    )
    batch = replace(
        batch,
        kind=kind,
        steps=(step,),
        env={"DIR": "${HELMRAISER_WORKTREE}/tmp"},
        setup=setup,
        services=(service,),
    )
    request = batch.request()
    assert request["protocol"] == host_exec.PROTOCOL
    assert {"isolation_level", "evidence_dir", "logs_dir"}.isdisjoint(request)
    parsed = host_exec._parse_request(request)
    assert (parsed.kind, parsed.run_id, parsed.project) == (
        kind,
        batch.run_id,
        remote_steps.project_key(batch.project),
    )
    assert (parsed.head, parsed.base) == (batch.head, batch.base)
    assert parsed.steps == batch.steps
    assert parsed.env == batch.env
    assert parsed.services == batch.services
    assert parsed.setup == (
        setup["command"],
        setup["key"],
        SetupConfig(setup["write"], setup["allowed_domains"], setup["sandbox"]),
    )
    assert (parsed.allowed_domains, parsed.deny_read) == (batch.allowed_domains, batch.deny_read)
    assert (parsed.tail_lines, parsed.failure.log_prefix) == (batch.tail_lines, batch.log_prefix)
    assert (parsed.failure.max_lines, parsed.failure.max_chars) == (
        batch.excerpt_lines,
        batch.excerpt_chars,
    )


def test_project_key(tmp_project, tmp_path):
    def digest(path):
        return hashlib.sha1(str(path.resolve()).encode()).hexdigest()[:10]

    alias = tmp_path / "alias"
    alias.symlink_to(tmp_project, target_is_directory=True)
    assert remote_steps.project_key(tmp_project) == f"project-{digest(tmp_project)}"
    assert remote_steps.project_key(alias) == remote_steps.project_key(tmp_project)
    unusual = tmp_path / ".odd prój!"
    assert remote_steps.project_key(unusual) == f"project-.odd-pr-j--{digest(unusual)}"
    assert remote_steps.project_key(Path("/")) == f"project-{digest(Path('/'))}"


@pytest.mark.parametrize(
    ("where", "reference"),
    [
        ("env", "$GH_TOKEN"),
        ("service", "${GH_TOKEN}"),
        ("command", "${GH_TOKEN}"),
        ("key", "$GH_TOKEN"),
        ("write", "${GH_TOKEN}"),
        ("allowed_domains", "$GH_TOKEN"),
    ],
)
def test_eligibility_checks_env_and_setup(batch, where, reference):
    template = f"private-prefix{reference}/private-suffix"
    if where == "env":
        batch = replace(batch, env={"TOKEN": template})
    elif where == "service":
        service = ServiceSpec("cache", "cache:1", 6379, env={"TOKEN": template})
        batch = replace(batch, services=(service,))
    else:
        setup = {
            "command": "true",
            "key": "key",
            "sandbox": None,
            "write": (),
            "allowed_domains": (),
        }
        setup[where] = (template,) if where in ("write", "allowed_domains") else template
        batch = replace(batch, setup=setup)
    assert remote_steps.ineligible_reason(batch) == "references local variable GH_TOKEN"


def test_eligibility_allows_host_templates_and_shell_variables(batch):
    setup = {
        "command": 'mkdir -p "$HELMRAISER_WORKTREE/cache"',
        "key": "key",
        "sandbox": "host",
        "write": ("${HELMRAISER_WORKTREE}/cache",),
        "allowed_domains": (),
    }
    batch = replace(
        batch,
        env={"DIR": "${HELMRAISER_WORKTREE}/tmp", "LITERAL": "$$IGNORED:$${ALSO_IGNORED}"},
        setup=setup,
        steps=(VerifyStep("shell", 'LOCAL=value; echo "$LOCAL"'),),
    )
    assert remote_steps.ineligible_reason(batch) is None


def test_eligibility_requires_process_isolation_and_no_host_step(batch):
    host_step = replace(batch.steps[0], sandbox="host")
    batch = replace(batch, steps=(host_step,), env={"TOKEN": "$GH_TOKEN"})
    assert remote_steps.ineligible_reason(replace(batch, isolation_level="none")) == (
        "requires process isolation"
    )
    assert remote_steps.ineligible_reason(batch) == "step uses sandbox: host"


def test_eligibility_checks_gitmodules_at_requested_head(batch):
    (batch.project / ".gitmodules").touch()
    assert remote_steps.ineligible_reason(batch) is None
    _git(batch.project, "add", ".gitmodules")
    _git(batch.project, "commit", "-m", "Add .gitmodules")
    head = _git(batch.project, "rev-parse", "HEAD")
    assert remote_steps.ineligible_reason(replace(batch, head=head)) == ".gitmodules in head commit"
    assert remote_steps.ineligible_reason(batch) is None


def test_acquire_slot(tmp_path):
    host = hosts.Host("lab", "dev@lab", 22, 2, tmp_path / "host", None)
    directory = tmp_path / "hosts/lab"
    with pytest.raises(RuntimeError, match="release first slot"):
        with remote_steps.acquire_slot(host, tmp_path) as first:
            assert Path(first.name) == directory / "slot-0.lock"
            with remote_steps.acquire_slot(host, tmp_path) as second:
                assert Path(second.name) == directory / "slot-1.lock"
                assert remote_steps.acquire_slot(host, tmp_path) is None
            with remote_steps.acquire_slot(host, tmp_path) as reuse:
                assert reuse.name == second.name
            raise RuntimeError("release first slot")

    with remote_steps.acquire_slot(host, tmp_path) as reuse:
        assert reuse.name == first.name
    assert {file.name for file in directory.iterdir()} == {"slot-0.lock", "slot-1.lock"}
