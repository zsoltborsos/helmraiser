"""CLI intake acceptance checks against temporary Git repositories."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from helmraiser.cli import app, commands, supervisor
from helmraiser.loop import intake
from helmraiser.task.model import VerifyStep
from tests.mocks.scripted_pi_adapter import ScriptedPiAdapter

DRAFT = """---
id: fix-widget
title: Fix the widget
project: {project}
status: draft
policy: review
verify:
  - name: tests
    run: echo verify
    timeout: 12
evidence:
  - name: evidence
    run: echo evidence
    timeout: 34
    artifacts: [out.txt]
    criteria: works
---
Make the widget work.
"""


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


@dataclass
class Preflight:
    calls: list[tuple[str, str, list[VerifyStep]]] = field(default_factory=list)
    error: str | None = None
    exit_code: int = 0
    output: str = "regression marker"

    def run(self, repo: Path, steps: list[VerifyStep], *, config, data_dir, ref: str) -> dict:
        head = git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
        self.calls.append((ref, head, steps))
        return {
            "head": head,
            "error": self.error,
            "commands": [
                {
                    "name": step.name,
                    "command": step.run,
                    "red_on_base": step.red_on_base,
                    "red_output": step.red_output,
                    "exit_code": self.exit_code if index == 0 else 0,
                    "seconds": 0.25,
                    "output": self.output,
                    "tail": "shown output",
                    "hints": [],
                }
                for index, step in enumerate(steps)
                if self.error is None
            ],
        }


@pytest.fixture
def draft(tmp_project: Path) -> Path:
    path = tmp_project / "intake.md"
    path.write_text(DRAFT.format(project=tmp_project), encoding="utf-8")
    return path


@pytest.fixture
def preflight(monkeypatch, configured_config) -> Preflight:
    stub = Preflight()
    monkeypatch.setattr(commands, "load_config", lambda: configured_config)
    monkeypatch.setattr(commands, "get_intake_adapter", lambda _: ScriptedPiAdapter({}))
    monkeypatch.setattr(intake, "run_preflight_steps", stub.run)
    monkeypatch.setattr(supervisor, "code_version", lambda: supervisor.CodeVersion("abc", "tree"))
    return stub


def invoke(draft: Path, data_dir: Path, *options: str) -> Result:
    return CliRunner().invoke(app, ["intake", str(draft), "--data-dir", str(data_dir), *options])


def check(draft: Path, data_dir: Path, *options: str) -> dict:
    result = invoke(draft, data_dir, "--check", "--json", *options)
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_passing_check_stores_normalized_result(draft, data_dir, preflight, tmp_project):
    payload = check(draft, data_dir)

    head = git(tmp_project, "rev-parse", "HEAD")
    assert preflight.calls == [
        (
            "HEAD",
            head,
            [VerifyStep("tests", "echo verify", 12), VerifyStep("evidence", "echo evidence", 34)],
        )
    ]
    (entry,) = (data_dir / "intake-checks").glob("*.json")
    stored = json.loads(entry.read_text())
    assert stored == {
        "commit": head,
        "created_at": stored["created_at"],
        "result": payload["check"],
    }
    assert isinstance(stored["created_at"], (int, float)) and stored["created_at"] > 0
    assert "reused" not in payload["check"]


@pytest.mark.parametrize("failure", ["command", "preflight"])
def test_failed_check_is_not_stored(draft, data_dir, preflight, failure):
    if failure == "command":
        preflight.exit_code = 1
    else:
        preflight.error = "setup: exit 1"

    for _ in range(2):
        result = invoke(draft, data_dir, "--check", "--json")
        assert result.exit_code == 2, result.output
        assert json.loads(result.output)["check"]["summary"] == "fail(1)"
        assert not list((data_dir / "intake-checks").glob("*.json"))
    assert len(preflight.calls) == 2
