"""Manual scout candidate contracts and draft workflow."""

from __future__ import annotations

import asyncio
import json
import re
import signal
import subprocess
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from helmraiser import config as config_module
from helmraiser.cli import app, scout_commands
from helmraiser.ledger.db import Ledger, TaskActive, default_data_dir
from helmraiser.loop import scout as scout_loop
from helmraiser.loop import spend
from helmraiser.loop.scout import (
    ScoutError,
    _leeboard_brief,
    _recent_log,
    _state_documents,
    build_scout_prompt,
    classify_preflight_step,
    close_stale_reported,
    collect_scout_inputs,
    draft_acceptance_scope_hash,
    draft_drop_class,
    drop_draft,
    normalize_scout_preflight,
    parse_candidates,
    promote_draft,
    render_draft,
    render_scout_report,
    report_draft,
)
from helmraiser.loop.scout_findings import collect_review_findings
from helmraiser.loop.scout_state import draft_staleness, head_commit
from helmraiser.loop.scout_triage import owner_decision
from helmraiser.pi.directives import render_scout_directives
from helmraiser.task.loader import parse_task
from helmraiser.task.model import VerifyStep, project_slug
from helmraiser.task.project import load_project_defaults
from helmraiser.utils.markdown import parse_frontmatter, serialize_frontmatter
from tests.conftest import FakeLb, FakePi
from tests.loop.test_preflight import srt_calls
from tests.loop.test_preflight import srt_log as _srt_log_fixture  # noqa: F401
from tests.loop.test_scout_triage import seed_draft as seed_task_file

runner = CliRunner()


@pytest.fixture
def scout_srt_log(request: pytest.FixtureRequest) -> Path:
    return request.getfixturevalue("_srt_log_fixture")


def candidate(**overrides: object) -> dict[str, object]:
    value: dict[str, object] = {
        "id": "tighten-parser",
        "title": "Tighten parser validation",
        "why": "The parser accepts an invalid value.",
        "evidence": ["src/parser.py:12"],
        "files": ["src/parser.py", "tests/test_parser.py"],
        "change": "Reject invalid values and add a regression test.",
        "verify_hints": ["pytest tests/test_parser.py"],
        "size": "S",
        "needs_owner_ruling": False,
        "ruling_question": None,
    }
    value.update(overrides)
    return value


def intake_proposal(*, name: str = "tests", timeout: int = 120) -> str:
    return f"""```yaml
verify:
  - name: {name}
    run: pytest tests/new_test.py
    timeout: {timeout}
evidence: []
policy: review
plan: false
isolation: process
budget:
  max_cost_usd: 1
  max_minutes: 30
  max_iterations: 2
```"""


def project_file(repo: Path, text: str) -> None:
    path = repo / ".helmraiser" / "project.toml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")


FINDINGS_LENS_NOW = 1_700_000_000.0
FINDINGS_LENS_FINDING = {
    "severity": "minor",
    "file": "src/parser.py",
    "line": 12,
    "note": "Parser still accepts an invalid value.",
}


def _seed_findings_lens_run(
    ledger: Ledger,
    project: Path,
    run_id: str,
    *,
    ended_at: float | None = FINDINGS_LENS_NOW,
    started_at: float | None = None,
    status: str = "landed",
    delivery: str = "merge",
    reviews: tuple[dict[str, object], ...] = ({"findings": [FINDINGS_LENS_FINDING]},),
    land_results: tuple[str, ...] = (),
) -> None:
    from tests.ledger.test_db import make_spec, run_row

    task = ledger.upsert_task(make_spec(project, f"task-{run_id}"), "snapshot")
    initial_status = status if ended_at is None else "running"
    if started_at is None:
        started_at = (FINDINGS_LENS_NOW if ended_at is None else ended_at) - 60
    ledger.create_run(
        {
            **run_row(run_id, task, str(project.resolve()), initial_status),
            "started_at": started_at,
            "delivery": delivery,
        }
    )
    for review in reviews:
        ledger.append_event(run_id, "helmraiser", "review_verdict", review)
    for result in land_results:
        ledger.append_event(run_id, "helmraiser", "land", {"result": result})
    if ended_at is not None:
        ledger.finish_run(run_id, status, ended_at=ended_at)


class TestScoutInputs:
    def test_findings_lens_scout_inputs(
        self, tmp_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr("helmraiser.loop.scout._leeboard_brief", lambda repo: None)
        with Ledger(tmp_path / "ledger.db") as ledger:
            _seed_findings_lens_run(ledger, tmp_project, "recent")
            default = collect_scout_inputs(tmp_project, ledger, ())
            docs = collect_scout_inputs(tmp_project, ledger, (), lens="docs")
            inputs = collect_scout_inputs(
                tmp_project, ledger, (), lens="findings", now=FINDINGS_LENS_NOW
            )
            with monkeypatch.context() as clock:
                clock.setattr(time, "time", lambda: FINDINGS_LENS_NOW)
                assert collect_scout_inputs(tmp_project, ledger, (), lens="findings") == inputs

        assert "review_findings" not in default
        assert docs == default
        review_findings = inputs["review_findings"]
        assert inputs == {**default, "review_findings": review_findings}
        (run,) = review_findings["runs"]
        assert run["run_id"] == "recent"
        assert run["findings"] == [FINDINGS_LENS_FINDING]
        prompt = build_scout_prompt(inputs, 3)
        assert json.loads(prompt.split("Scout inputs:\n", 1)[1]) == inputs

    def test_findings_lens_window_and_metadata(self, tmp_path: Path):
        project = tmp_path / "repo"
        now = FINDINGS_LENS_NOW
        with Ledger(tmp_path / "ledger.db") as ledger:
            _seed_findings_lens_run(
                ledger, project, "recent", ended_at=now - 13 * 86400, started_at=now - 30 * 86400
            )
            _seed_findings_lens_run(ledger, project, "cutoff", ended_at=now - 14 * 86400)
            _seed_findings_lens_run(ledger, project, "old", ended_at=now - 15 * 86400)
            _seed_findings_lens_run(ledger, project, "failed", status="failed")
            _seed_findings_lens_run(ledger, project, "waiting", status="awaiting_approval")
            _seed_findings_lens_run(ledger, project, "no-end", ended_at=None)
            _seed_findings_lens_run(ledger, tmp_path / "other", "other")

            result = collect_review_findings(ledger, str(project), now)

        assert result == {
            "window_days": 14,
            "max_findings": 40,
            "total_findings": 2,
            "omitted": 0,
            "runs": [
                {
                    "run_id": "recent",
                    "task": "task-recent",
                    "title": "Task task-recent",
                    "ended_at": "2023-11-01T22:13:20+00:00",
                    "approval_note": None,
                    "findings": [FINDINGS_LENS_FINDING],
                },
                {
                    "run_id": "cutoff",
                    "task": "task-cutoff",
                    "title": "Task task-cutoff",
                    "ended_at": "2023-10-31T22:13:20+00:00",
                    "approval_note": None,
                    "findings": [FINDINGS_LENS_FINDING],
                },
            ],
        }

    def test_findings_lens_last_review_and_merged_runs_only(self, tmp_path: Path):
        project = tmp_path / "repo"
        earlier = {"findings": [{"note": "Superseded after rework"}]}
        with Ledger(tmp_path / "ledger.db") as ledger:
            _seed_findings_lens_run(
                ledger, project, "local", reviews=(earlier, {"findings": [FINDINGS_LENS_FINDING]})
            )
            _seed_findings_lens_run(
                ledger, project, "merged", delivery="pr", land_results=("blocked", "merged")
            )
            for run_id, results in (
                ("open", ()),
                ("blocked", ("merged", "blocked")),
                ("failed", ("merged", "failed")),
            ):
                _seed_findings_lens_run(
                    ledger, project, run_id, delivery="pr", land_results=results
                )
            _seed_findings_lens_run(ledger, project, "no-review", reviews=())
            for run_id, last in (
                ("empty", {"findings": []}),
                ("missing", {}),
                ("malformed", {"findings": FINDINGS_LENS_FINDING}),
            ):
                _seed_findings_lens_run(ledger, project, run_id, reviews=(earlier, last))

            result = collect_review_findings(ledger, str(project), FINDINGS_LENS_NOW)

        assert result["total_findings"] == 2
        assert [(row["run_id"], row["findings"]) for row in result["runs"]] == [
            ("local", [FINDINGS_LENS_FINDING]),
            ("merged", [FINDINGS_LENS_FINDING]),
        ]

    def test_findings_lens_approval_notes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        project = tmp_path / "repo"
        now = FINDINGS_LENS_NOW
        long_note = " " + "x" * 699
        ineligible = [
            ("merge", "approved", None),
            ("merge", "approved", " \t\n"),
            ("merge", "declined", "Not approved"),
            ("scope", "approved", "Scope note"),
            ("rework", "approved", "Rework note"),
        ]
        with Ledger(tmp_path / "ledger.db") as ledger:
            _seed_findings_lens_run(ledger, project, "approved")
            _seed_findings_lens_run(ledger, project, "no-note")
            with monkeypatch.context() as clock:
                clock.setattr(time, "time", lambda: now - 3)
                pending = ledger.record_approval("approved", "merge", "pending")
                ledger.record_approval("approved", "merge", "approved", "Older decision")
                clock.setattr(time, "time", lambda: now - 2)
                assert ledger.decide_approval(pending, "approved", long_note)
                clock.setattr(time, "time", lambda: now - 1)
                for kind, decision, note in ineligible:
                    ledger.record_approval("approved", kind, decision, note)
                    ledger.record_approval("no-note", kind, decision, note)

            result = collect_review_findings(ledger, str(project), now)

        assert {row["run_id"]: row["approval_note"] for row in result["runs"]} == {
            "approved": " " + "x" * 599,
            "no-note": None,
        }

    def test_findings_lens_cap_and_order(self, tmp_path: Path):
        project = tmp_path / "repo"
        now = FINDINGS_LENS_NOW
        with Ledger(tmp_path / "ledger.db") as ledger:
            for run_id, end, count in (
                ("oldest", now - 2, 3),
                ("same-time-z", now, 15),
                ("cut", now - 1, 12),
                ("same-time-a", now, 15),
            ):
                findings = [
                    {"severity": "severe" if i in (3, 6) else "minor", "note": str(i)}
                    for i in range(count)
                ]
                _seed_findings_lens_run(
                    ledger, project, run_id, ended_at=end, reviews=({"findings": findings},)
                )

            result = collect_review_findings(ledger, str(project), now)
            empty = collect_review_findings(ledger, str(project), now + 15 * 86400)

        assert result["total_findings"] == 45
        assert result["omitted"] == 5
        assert [row["run_id"] for row in result["runs"]] == ["same-time-a", "same-time-z", "cut"]
        assert [len(row["findings"]) for row in result["runs"]] == [15, 15, 10]
        ordered = ["3", "6", "0", "1", "2", "4", "5", "7", "8", "9", "10", "11", "12", "13", "14"]
        assert [[finding["note"] for finding in row["findings"]] for row in result["runs"]] == [
            ordered,
            ordered,
            ordered[:10],
        ]
        assert empty == {
            "window_days": 14,
            "max_findings": 40,
            "total_findings": 0,
            "omitted": 0,
            "runs": [],
        }

    def test_findings_lens_normalization(self, tmp_path: Path):
        project = tmp_path / "repo"
        with Ledger(tmp_path / "ledger.db") as ledger:
            findings = [
                "not a finding",
                {"severity": "unknown", "file": 42, "line": True, "note": 1},
                {"severity": "severe", "file": "src/a.py", "line": "8", "note": "x" * 699 + "!"},
                {"line": 9, "note": "Keep this"},
                {},
            ]
            _seed_findings_lens_run(ledger, project, "dirty", reviews=({"findings": findings},))

            result = collect_review_findings(ledger, str(project), FINDINGS_LENS_NOW)

        assert result["total_findings"] == 4
        (run,) = result["runs"]
        assert run["findings"] == [
            {"severity": "severe", "file": "src/a.py", "line": None, "note": "x" * 600},
            {"severity": "minor", "file": None, "line": None, "note": ""},
            {"severity": "minor", "file": None, "line": 9, "note": "Keep this"},
            {"severity": "minor", "file": None, "line": None, "note": ""},
        ]

    def test_project_exclusions_are_normalized_and_validated(self, tmp_project: Path):
        project_file(tmp_project, '[scout]\nexclude = ["docs/private/", "projects\\\\paused"]\n')
        assert load_project_defaults(tmp_project).scout_exclude == (
            "docs/private",
            "projects/paused",
        )

    @pytest.mark.parametrize("value", ['"/etc"', '"../other"', '"a/../b"', '"C:\\\\secret"', '""'])
    def test_project_exclusions_reject_unsafe_paths(self, tmp_project: Path, value: str):
        project_file(tmp_project, f"[scout]\nexclude = [{value}]\n")
        with pytest.raises(ValueError, match="safe relative paths"):
            load_project_defaults(tmp_project)

    def test_state_documents_are_root_and_one_project_level_only(self, tmp_project: Path):
        (tmp_project / "STATUS.md").write_text("root")
        child = tmp_project / "projects" / "one"
        child.mkdir(parents=True)
        (child / "TASKS.md").write_text("child")
        nested = child / "nested"
        nested.mkdir()
        (nested / "STATUS.md").write_text("ignored")

        assert _state_documents(tmp_project) == [
            {"path": "STATUS.md", "content": "root"},
            {"path": "projects/one/TASKS.md", "content": "child"},
        ]

    def test_state_documents_never_follow_symlinks_out_of_the_repository(
        self, tmp_project: Path, tmp_path: Path
    ):
        outside = tmp_path / "outside"
        (outside / "secret").mkdir(parents=True)
        (outside / "STATUS.md").write_text("outside root")
        (outside / "secret" / "TASKS.md").write_text("outside project")
        (tmp_project / "STATUS.md").symlink_to(outside / "STATUS.md")
        projects = tmp_project / "projects"
        projects.mkdir()
        (projects / "linked").symlink_to(outside / "secret")
        real = projects / "real"
        real.mkdir()
        (real / "TASKS.md").write_text("inside")

        assert _state_documents(tmp_project) == [
            {"path": "projects/real/TASKS.md", "content": "inside"},
        ]

    def test_a_symlinked_projects_directory_is_not_read(self, tmp_project: Path, tmp_path: Path):
        outside = tmp_path / "elsewhere"
        (outside / "one").mkdir(parents=True)
        (outside / "one" / "STATUS.md").write_text("outside")
        (tmp_project / "projects").symlink_to(outside)

        assert _state_documents(tmp_project) == []

    def test_recent_log_is_limited_to_40(self, tmp_project: Path):
        for number in range(45):
            subprocess.run(
                ["git", "commit", "--allow-empty", "-m", f"commit {number}"],
                cwd=tmp_project,
                check=True,
                capture_output=True,
            )
        log = _recent_log(tmp_project)
        assert len(log) == 40
        assert "commit 44" in log[0]

    @pytest.mark.parametrize("classification", [None, "wrong", "unwanted", "duplicate", "unusable"])
    def test_prompt_contains_tasks_drop_reason_and_exclusions(
        self, tmp_project: Path, tmp_path: Path, classification: str | None
    ):
        ledger = Ledger(tmp_path / "ledger.db")
        snapshot = serialize_frontmatter(
            {
                "id": "old",
                "drop_reason": "Already fixed",
                **({"drop_class": classification} if classification is not None else {}),
            },
            "",
        )
        from tests.ledger.test_db import make_spec

        ledger.upsert_task(
            make_spec(tmp_project, "old", status="dropped", title="Old title"), snapshot
        )
        inputs = collect_scout_inputs(tmp_project, ledger, ("private",))
        prompt = build_scout_prompt(inputs, 3)
        assert "Old title" in prompt and "Already fixed" in prompt and "private" in prompt
        expected = [
            {
                "id": ledger.list_tasks()[0]["id"],
                "title": "Old title",
                "reason": "Already fixed",
                "class": classification,
            }
        ]
        assert inputs["dropped_drafts"] == expected
        assert json.loads(prompt.split("Scout inputs:\n", 1)[1])["dropped_drafts"] == expected

    @pytest.mark.parametrize(
        "frontmatter",
        [
            {},
            {"drop_class": None},
            {"drop_class": "unknown"},
            {"drop_class": 12},
            {"drop_class": []},
        ],
    )
    def test_unknown_drop_class(self, frontmatter):
        assert draft_drop_class(frontmatter) is None

    def test_project_notes_are_in_scout_prompt(self, tmp_project: Path, tmp_path: Path):
        ledger = Ledger(tmp_path / "ledger.db")
        notes = "Never invoke the socket-opening test CLI."

        inputs = collect_scout_inputs(tmp_project, ledger, (), notes)
        prompt = build_scout_prompt(inputs, 3)

        assert inputs["project_notes"] == notes
        assert notes in prompt
        assert "constraints on every candidate" in prompt
        assert "verify_hints" in prompt

    def test_leeboard_is_filtered_and_reaches_scout_prompt(
        self,
        tmp_project: Path,
        tmp_path: Path,
        fake_lb: FakeLb,
        monkeypatch: pytest.MonkeyPatch,
    ):
        fake_lb.write_script(
            {
                "brief": {
                    "stdout": json.dumps(
                        {
                            "project": "demo",
                            "holds": [
                                {"title": "No cloud", "secret": "hidden"},
                                {"title": "Wait for owner"},
                                {"title": ""},
                                {"title": "  "},
                                {"title": 42},
                                {},
                                "not an entry",
                                None,
                            ],
                            "grants": [{"title": "Owner merges"}],
                            "rules": [{"title": "Use pipefail"}],
                            "references": [{"title": "hidden"}],
                            "inbox": [{"title": "hidden"}],
                            "repoState": ["hidden"],
                            "secret": "hidden",
                        }
                    )
                }
            }
        )
        monkeypatch.setenv("LEEBOARD_HARNESS", "pi")
        monkeypatch.setenv("LEEBOARD_SESSION", "parent-session")
        ledger = Ledger(tmp_path / "ledger.db")
        inputs = collect_scout_inputs(tmp_project, ledger, ())
        assert inputs["leeboard"] == {
            "holds": ["No cloud", "Wait for owner"],
            "grants": ["Owner merges"],
            "rules": ["Use pipefail"],
        }
        prompt = build_scout_prompt(inputs, 3)
        prompt_inputs = json.loads(prompt.split("Scout inputs:\n", 1)[1])
        assert prompt_inputs["leeboard"] == inputs["leeboard"]
        assert "secret" not in prompt and "hidden" not in prompt
        (call,) = fake_lb.calls()
        assert call["argv"] == ["brief", "--cwd", str(tmp_project), "--json"]
        assert call["env"]["LEEBOARD_HARNESS"] == "helmraiser"
        assert call["env"]["LEEBOARD_SESSION"] is None

    @pytest.mark.parametrize(
        "response",
        [
            {"exit": 1, "stderr": "lb: unavailable"},
            {"exit": 3, "stdout": "{}"},
            {"stdout": "not json"},
            {"stdout": "[]"},
            {"stdout": "null"},
        ],
    )
    def test_leeboard_failures_are_silent(
        self, tmp_project: Path, fake_lb: FakeLb, response: dict, capsys
    ):
        fake_lb.write_script({"brief": response})
        assert _leeboard_brief(tmp_project) is None
        assert capsys.readouterr() == ("", "")

    def test_leeboard_missing_is_silent(
        self, tmp_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
    ):
        monkeypatch.setenv("PATH", str(tmp_path))
        assert _leeboard_brief(tmp_project) is None
        assert capsys.readouterr() == ("", "")

    @pytest.mark.parametrize("timeout", [False, True])
    def test_leeboard_subprocess_errors_are_silent(
        self, tmp_project: Path, monkeypatch: pytest.MonkeyPatch, timeout: bool, capsys
    ):
        def fail(argv, **kwargs):
            assert kwargs["timeout"] == 30
            assert kwargs["shell"] is False
            if timeout:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            raise OSError("cannot start lb")

        monkeypatch.setattr("helmraiser.loop.scout.subprocess.run", fail)
        assert _leeboard_brief(tmp_project) is None
        assert capsys.readouterr() == ("", "")

    def test_leeboard_missing_or_malformed_lists_are_empty(
        self, tmp_project: Path, fake_lb: FakeLb
    ):
        fake_lb.write_script(
            {"brief": {"stdout": json.dumps({"holds": {"title": "ignored"}, "rules": None})}}
        )
        assert _leeboard_brief(tmp_project) == {"holds": [], "grants": [], "rules": []}


class TestScoutPreflightClassification:
    @pytest.mark.parametrize(
        "code,hints,expected",
        [(1, [], "expected red"), (0, [], "fail"), (1, ["sandbox hint"], "sandbox")],
    )
    def test_declared_red(self, tmp_project, code, hints, expected):
        result = {
            "red_on_base": True,
            "red_output": "specific failure",
            "output": "specific failure",
            "exit_code": code,
            "hints": hints,
            "tail": "original",
        }
        assert classify_preflight_step(tmp_project, result, ()) == expected
        normalized = normalize_scout_preflight(tmp_project, {"commands": [result]}, ())
        assert normalized["steps"][0]["class"] == expected
        if code == 0:
            assert "cannot detect the change" in normalized["steps"][0]["tail"]
        assert result["tail"] == "original"

    @pytest.mark.parametrize(
        ("output", "files", "expected"),
        [
            ("Could not find 'src/config.test.ts'", ("src/config.test.ts",), "expected red"),
            (
                "ERROR: file or directory not found: tests/new_test.py",
                ("tests/new_test.py",),
                "expected red",
            ),
            (
                "python: can't open file 'tools/new.py': [Errno 2] No such file or directory",
                ("tools/new.py",),
                "expected red",
            ),
            (
                "Error: Cannot find module 'src/new-module.ts'",
                ("src/new-module.ts",),
                "expected red",
            ),
            (
                "AssertionError: tests/new_test.py should return true",
                ("tests/new_test.py",),
                "fail",
            ),
            (
                "AssertionError: Could not find 'tests/new_test.py' in the response",
                ("tests/new_test.py",),
                "fail",
            ),
            ("Could not find 'src/unrelated.ts'", ("src/config.test.ts",), "fail"),
        ],
    )
    def test_missing_target_classification(
        self, tmp_project: Path, output: str, files: tuple[str, ...], expected: str
    ):
        result = {"passed": False, "exit_code": 1, "output": output, "hints": []}
        assert classify_preflight_step(tmp_project, result, files) == expected

    def test_existing_head_path_is_not_expected_red(self, tmp_project: Path):
        result = {
            "passed": False,
            "exit_code": 1,
            "output": "Could not find 'README.md'",
            "hints": [],
        }
        # The same diagnostic for a path that is missing at HEAD is expected red, so
        # only the HEAD existence check makes this one a plain failure.
        assert classify_preflight_step(tmp_project, result, ("README.md",)) == "fail"
        missing = {**result, "output": "Could not find 'NEW.md'"}
        assert classify_preflight_step(tmp_project, missing, ("NEW.md",)) == "expected red"

    def test_sandbox_precedes_coincidental_missing_path(self, tmp_project: Path):
        result = {
            "passed": False,
            "exit_code": 1,
            "output": "listen EPERM /tmp/tsx.pipe; Could not find 'src/config.test.ts'",
            "hints": ["Unix sockets are blocked by the sandbox"],
        }
        assert classify_preflight_step(tmp_project, result, ("src/config.test.ts",)) == "sandbox"

    def test_report_includes_top_level_preflight_error(self):
        report = render_scout_report(
            scout_id="scout",
            candidates=[],
            drafted=["project:task"],
            skipped=[],
            usage={},
            preparations=[
                {
                    "task_id": "project:task",
                    "intake_status": "proposed",
                    "proposal": {},
                    "preflight": {
                        "summary": "fail(1)",
                        "error": "services: redis failed to start",
                        "steps": [],
                    },
                }
            ],
        )
        assert "Preflight error: services: redis failed to start" in report

    @pytest.mark.parametrize(
        ("classes", "error", "summary"),
        [
            (("green", "green"), None, "green"),
            (("green", "expected red"), None, "expected red"),
            (("expected red", "sandbox"), None, "sandbox(1)"),
            (("sandbox", "fail", "fail"), None, "fail(2)"),
            ((), "setup: exit 1", "fail(1)"),
        ],
    )
    def test_summary_precedence(
        self,
        tmp_project: Path,
        classes: tuple[str, ...],
        error: str | None,
        summary: str,
        monkeypatch: pytest.MonkeyPatch,
    ):
        import helmraiser.loop.preflight as preflight_module

        monkeypatch.setattr(
            preflight_module,
            "classify_preflight_step",
            lambda repo, result, files: result["scripted_class"],
        )
        commands = [
            {
                "name": f"step-{n}",
                "exit_code": 0 if value == "green" else 1,
                "passed": value == "green",
                "seconds": 0.1,
                "tail": value,
                "output": value,
                "hints": ["hint"] if value == "sandbox" else [],
                "scripted_class": value,
            }
            for n, value in enumerate(classes)
        ]
        normalized = normalize_scout_preflight(
            tmp_project, {"commands": commands, "error": error}, ("new.py",)
        )
        assert normalized["summary"] == summary
        assert all("output" not in step for step in normalized["steps"])


class TestScoutContract:
    def test_directive_is_read_only_and_requires_exact_json(self, tmp_project: Path):
        text = render_scout_directives(
            scout_id="s", project=tmp_project, worktree="/tree", exclusions=("private",)
        )
        assert "never modify, create, or delete" in text
        assert "host, cloud, provider" in text
        assert "Do not reopen recorded owner" in text
        assert "only one strict JSON list" in text
        assert "private" in text

    def test_valid_candidates_parse(self):
        (parsed,) = parse_candidates(json.dumps([candidate()]), ())
        assert parsed.id == "tighten-parser"
        assert parsed.evidence == ("src/parser.py:12",)
        assert parsed.verify_hints == ("pytest tests/test_parser.py",)

    def test_structured_hints(self, tmp_project):
        command = "python - <<'PY'\n  print('guard')\n\nPY\n"
        hint = {
            "command": command,
            "timeout": 1500,
            "red_on_base": True,
            "red_output": 'GUARD MISSED: "x"',
            "purpose": "Probe guard",
        }
        (parsed,) = parse_candidates(
            json.dumps([candidate(verify_hints=["first", hint, "last"])]), ()
        )
        assert parsed.verify_hints == ("first", hint, "last")
        text = render_draft(parsed, tmp_project, "s")
        assert (
            '- first\n- Probe guard (red_on_base, red_output: "GUARD MISSED: \\"x\\"", timeout: 1500 s)'
            in text
        )
        block = (
            "  ```sh\n" + "\n".join("  " + line for line in command.split("\n")) + "\n  ```\n- last"
        )
        assert block in text
        from helmraiser.loop.scout import candidate_dict

        assert json.loads(json.dumps(candidate_dict(parsed)))["verify_hints"] == [
            "first",
            hint,
            "last",
        ]

    @pytest.mark.parametrize(
        "hint, expected",
        [
            ({"run": "echo run", "unknown": 1}, {"command": "echo run"}),
            ({"command": "echo cmd", "run": "echo run"}, {"command": "echo cmd"}),
            (
                {"command": " ", "run": "echo run", "purpose": "", "red_on_base": False},
                {"command": "echo run", "purpose": "", "red_on_base": False},
            ),
        ],
    )
    def test_hint_normalization(self, tmp_project, hint, expected):
        (parsed,) = parse_candidates(json.dumps([candidate(verify_hints=[hint])]), ())
        assert parsed.verify_hints == (expected,)
        assert "- Check\n\n  ```sh" in render_draft(parsed, tmp_project, "s")

    @pytest.mark.parametrize(
        "hint",
        [
            {},
            {"command": " "},
            {"command": None},
            {"run": 1},
            *[{"command": "true", "timeout": value} for value in [True, 0, -1, 1.5, "1", None]],
            {"command": "true", "red_on_base": 1},
            {"command": "true", "red_output": " "},
            {"command": "true", "red_output": False},
            {"command": "true", "purpose": None},
        ],
    )
    def test_invalid_hints(self, hint):
        rejected = []
        assert (
            parse_candidates(json.dumps([candidate(verify_hints=[hint])]), (), rejected=rejected)
            == []
        )
        assert len(rejected) == 1 and "verify_hints" in rejected[0]

    @pytest.mark.parametrize(
        ("payload", "message"),
        [
            ("not json", "malformed scout JSON"),
            (json.dumps({}), "must be a JSON list"),
            (json.dumps([candidate(extra=True)]), "invalid keys"),
            (json.dumps([candidate(id="../escape")]), "safe task id"),
            (json.dumps([candidate(title="")]), "title must be"),
            (json.dumps([candidate(evidence=[])]), "evidence must be"),
            (json.dumps([candidate(evidence=["src/a.py"])]), "invalid evidence path"),
            (json.dumps([candidate(files=[])]), "files must be"),
            (json.dumps([candidate(size="XL")]), "size must be"),
            (json.dumps([candidate(needs_owner_ruling="yes")]), "must be a boolean"),
            (
                json.dumps([candidate(needs_owner_ruling=True, ruling_question="")]),
                "non-empty ruling_question",
            ),
        ],
    )
    def test_invalid_candidates(self, payload: str, message: str):
        if payload in ("not json", "{}"):
            with pytest.raises(ScoutError, match=message):
                parse_candidates(payload, ())
        else:
            rejected = []
            assert parse_candidates(payload, (), rejected=rejected) == []
            assert len(rejected) == 1 and message in rejected[0]

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("files", ["../secret"]),
            ("files", ["/etc/passwd"]),
            ("files", ["private/a.py"]),
            ("evidence", ["private/a.py:1"]),
        ],
    )
    def test_unsafe_and_excluded_paths_fail(self, field: str, value: list[str]):
        rejected = []
        assert (
            parse_candidates(
                json.dumps([candidate(**{field: value})]), ("private",), rejected=rejected
            )
            == []
        )
        assert len(rejected) == 1 and re.search("invalid .* path", rejected[0])

    def test_rejection_labels_and_continuation(self):
        rejected = []
        payload = [
            None,
            candidate(id=None),
            candidate(id=" "),
            candidate(verify_hints=[{}]),
            candidate(),
            candidate(id="second", verify_hints=[{"command": "true"}]),
        ]
        parsed = parse_candidates(json.dumps(payload), (), rejected=rejected)
        assert [item.id for item in parsed] == ["tighten-parser", "second"]
        assert [item.split(":", 1)[0] for item in rejected] == ["1", "2", "3", "tighten-parser"]
        assert parse_candidates(json.dumps(payload), ()) == parsed

    @pytest.mark.parametrize("delivery", ["pr", None])
    def test_generated_draft_is_deterministic_and_loadable(
        self, tmp_project: Path, delivery: str | None
    ):
        if delivery is not None:
            project_file(tmp_project, f'[defaults]\ndelivery = "{delivery}"\n')
        (parsed,) = parse_candidates(json.dumps([candidate()]), ())
        text = render_draft(parsed, tmp_project, "00000000-0000-4000-8000-000000000000")
        assert text == render_draft(parsed, tmp_project, "00000000-0000-4000-8000-000000000000")
        frontmatter = parse_frontmatter(text)["frontmatter"]
        assert "delivery" not in frontmatter
        assert frontmatter == {
            "id": "tighten-parser",
            "title": "Tighten parser validation",
            "project": str(tmp_project.resolve()),
            "policy": "review",
            "isolation": "process",
            "status": "draft",
            "source": "scout 00000000-0000-4000-8000-000000000000",
            "paths": ["src/parser.py", "tests/test_parser.py"],
            "size": "S",
            "tags": ["scout"],
        }
        spec = parse_task(text, tmp_project / ".helmraiser/tasks/tighten-parser.md", {})

        assert spec.id == "tighten-parser" and spec.status == "draft"
        assert spec.paths == ("src/parser.py", "tests/test_parser.py")
        assert spec.policy == "review"
        assert spec.delivery == (delivery or "merge")
        assert spec.isolation == "process" and spec.tags == ("scout",)
        assert spec.extra["size"] == "S"
        assert spec.extra["source"] == "scout 00000000-0000-4000-8000-000000000000"
        assert "## Goal" in spec.body and "`src/parser.py:12`" in spec.body
        assert "## Change" in spec.body and "`tests/test_parser.py`" in spec.body
        assert spec.body.endswith("## Verify hints\n\n- pytest tests/test_parser.py")

    def test_draft_paths_preserve_first_occurrence_order(self, tmp_project: Path):
        (parsed,) = parse_candidates(json.dumps([candidate(files=["z.py", "a.py", "z.py"])]), ())
        spec = parse_task(render_draft(parsed, tmp_project, "test"), tmp_project / "t.md", {})
        assert spec.paths == ("z.py", "a.py")

    def test_project_notes_are_appended_once_to_drafts(self, tmp_project: Path):
        notes = "Use node --import tsx, never the tsx CLI."
        (parsed,) = parse_candidates(json.dumps([candidate()]), ())
        text = render_draft(parsed, tmp_project, "00000000-0000-4000-8000-000000000000", notes)
        assert text.count("## Project notes (Helmraiser)") == 1
        assert text.count(notes) == 1

        (already_carried,) = parse_candidates(
            json.dumps([candidate(change=f"Make the change. {notes}")]), ()
        )
        text = render_draft(
            already_carried,
            tmp_project,
            "00000000-0000-4000-8000-000000000000",
            notes,
        )
        assert text.count(notes) == 1
        assert "## Project notes (Helmraiser)" not in text


@pytest.fixture
def cli_config(monkeypatch: pytest.MonkeyPatch, configured_config: dict) -> dict:
    config = configured_config
    config["subscriptions"]["openai-codex"] = {"live": False}
    monkeypatch.setattr(scout_commands, "load_config", lambda: config)
    monkeypatch.setattr(
        spend,
        "live_for",
        lambda ledger, config, now, *, refresh=False: {
            "openai-codex": {"week": {"fraction": 0.10, "resets_at": now + spend.WEEK_SECONDS / 2}}
        },
    )
    return config


INTERRUPTED_SCOUT_ID = "00000000-0000-4000-8000-000000000001"


@pytest.fixture
def interrupted_scout_config(cli_config: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cli_config["worktree_root"] = str(tmp_path / "worktrees")
    monkeypatch.setattr("helmraiser.task.project.load_config", lambda: cli_config)
    monkeypatch.setattr("helmraiser.loop.scout.find_lb", lambda: None)


def run_scout(repo: Path, data_dir: Path, *args: str):
    return runner.invoke(
        app,
        ["scout", str(repo), "--data-dir", str(data_dir), "--json", *args],
    )


def seed_draft(ledger: Ledger, repo: Path, **overrides: object) -> str:
    (item,) = parse_candidates(json.dumps([candidate(**overrides)]), ())
    path = repo / ".helmraiser" / "tasks" / f"{item.id}.md"
    text = render_draft(item, repo, "00000000-0000-4000-8000-000000000000")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    spec = parse_task(text, path.resolve(), {})
    return ledger.upsert_task(spec, text)


REPORTED_SWEEP_NOW = datetime(2026, 1, 10, tzinfo=UTC).timestamp()


def seed_scouted_draft(ledger: Ledger, repo: Path, commit: str | None, **overrides: object) -> str:
    task_id = seed_draft(ledger, repo, **overrides)
    scout_id = ledger.create_scout(
        {
            "id": "00000000-0000-4000-8000-000000000000",
            "project": str(repo),
            "model": "p/m",
            "report_path": str(repo / "report.md"),
            "head_commit": commit,
            "outcome": "succeeded",
        }
    )
    ledger.create_scout_draft(task_id, scout_id, candidate(**overrides))
    return task_id


def _commit_paths(repo: Path, *paths: str) -> None:
    for args in (["add", "--"], ["commit", "--only", "-m", "Update files", "--"]):
        subprocess.run(
            ["git", "--literal-pathspecs", *args, *paths],
            cwd=repo,
            capture_output=True,
            check=True,
        )


def test_draft_staleness_compares_committed_premise(tmp_project: Path, tmp_path: Path):
    evidence_only = "notes/premise:[a].md"
    overlapping = "obsolete.py"
    declared_only = "declared.py"
    uncommitted = "uncommitted.py"
    intake_only = "intake-only.py"
    (tmp_project / "notes").mkdir()
    premise = (evidence_only, overlapping, declared_only, uncommitted)
    for name in (*premise, intake_only):
        (tmp_project / name).write_text("before\n")
    _commit_paths(tmp_project, *premise, intake_only)

    with Ledger(tmp_path / "data" / "helmraiser.db") as ledger:
        task_id = seed_scouted_draft(
            ledger,
            tmp_project,
            head_commit(tmp_project),
            evidence=["./notes//premise:[a].md:1", f"{overlapping}:1"],
            files=[overlapping, declared_only, uncommitted],
        )
        row = ledger.get_task(task_id)
        path = Path(row["source_path"])
        parsed = parse_frontmatter(row["snapshot"])
        parsed["frontmatter"]["paths"].append(intake_only)
        text = serialize_frontmatter(parsed["frontmatter"], parsed["body"])
        path.write_text(text)
        ledger.upsert_task(parse_task(text, path, {}), text)

        (tmp_project / uncommitted).write_text("staged\n")
        subprocess.run(
            ["git", "add", "--", uncommitted], cwd=tmp_project, capture_output=True, check=True
        )
        (tmp_project / uncommitted).write_text("unstaged\n")
        assert draft_staleness(ledger, task_id) == []

        for name in (evidence_only, declared_only, intake_only):
            (tmp_project / name).write_text("after\n")
        (tmp_project / overlapping).unlink()
        _commit_paths(tmp_project, evidence_only, declared_only, intake_only, overlapping)
        assert draft_staleness(ledger, task_id) == [declared_only, evidence_only, overlapping]


@pytest.mark.parametrize("commit", [None, "1" * 40])
def test_draft_staleness_unknown(tmp_project: Path, tmp_path: Path, commit: str | None):
    with Ledger(tmp_path / "data" / "helmraiser.db") as ledger:
        unlinked = seed_draft(ledger, tmp_project, id="unlinked")
        task_id = seed_scouted_draft(ledger, tmp_project, commit)
        assert draft_staleness(ledger, unlinked) is None
        assert draft_staleness(ledger, task_id) is None


def test_draft_staleness_git_launch_failure(
    tmp_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    with Ledger(tmp_path / "data" / "helmraiser.db") as ledger:
        task_id = seed_scouted_draft(ledger, tmp_project, head_commit(tmp_project))
        git = Mock(side_effect=OSError("git unavailable"))
        monkeypatch.setattr("helmraiser.loop.scout_state.subprocess.run", git)
        assert draft_staleness(ledger, task_id) is None
        git.assert_called_once()


def seed_draft_owner(ledger: Ledger, repo: Path, scout_id: str, lens: str) -> None:
    ledger.create_scout(
        {
            "id": scout_id,
            "project": str(repo),
            "lens": lens,
            "model": "p/m",
            "report_path": str(repo / "report.md"),
            "outcome": "failed",
        }
    )


@pytest.mark.parametrize("args", [[], ["--force"], ["--force", "--scout-id", "test"]])
def test_missing_scout_model(cli_config, tmp_project, tmp_path, fake_pi, args):
    cli_config["routing"]["scout"]["model"] = None
    base = tmp_path / "data"
    result = run_scout(tmp_project, base, *args)
    assert result.exit_code == 2, result.output
    assert json.loads(result.output) == {
        "error": "models_not_configured",
        "missing": ["routing.scout.model"],
    }
    assert not base.exists()
    assert not fake_pi.calls()


@pytest.fixture
def scout_fallback_config(cli_config, tmp_project, monkeypatch):
    cli_config["routing"]["scout"].update(
        enabled=True,
        focus_projects=[str(tmp_project)],
        fallback="opencode-go/scout-backup:medium",
    )
    cli_config["subscriptions"]["opencode-go"] = {"live": False}
    fractions = {"openai-codex": 0.10, "opencode-go": 0.10}
    monkeypatch.setattr(
        spend,
        "live_for",
        lambda ledger, config, now, *, refresh: {
            provider: {"week": {"fraction": fraction, "resets_at": now + spend.WEEK_SECONDS / 2}}
            for provider, fraction in fractions.items()
        },
    )
    return cli_config["routing"]["scout"], fractions


@pytest.mark.parametrize("primary", ["usable", "held", "exhausted"])
def test_scout_fallback_selects_and_records_model(
    scout_fallback_config, tmp_project, tmp_path, fake_pi, scout_srt_log, primary
):
    scout, fractions = scout_fallback_config
    data_dir = tmp_path / "data"
    ledger = Ledger(data_dir / "helmraiser.db")
    if primary == "held":
        ledger.hold_provider("openai-codex", time.time() + 3600, "maintenance", manual=True)
    elif primary == "exhausted":
        fractions["openai-codex"] = 0.90
    fake_pi.write_script({"sessions": {"*-scout": {"text": "[]"}}})
    expected = scout["model"] if primary == "usable" else scout["fallback"]

    result = run_scout(tmp_project, data_dir)

    assert result.exit_code == 0, result.output
    (call,) = fake_pi.calls()
    assert call["argv"][call["argv"].index("--model") + 1] == expected
    (row,) = ledger.list_scouts()
    assert row["model"] == expected


def test_findings_lens_uses_scout_fallback(
    scout_fallback_config, tmp_project, tmp_path, fake_pi, scout_srt_log
):
    scout, _ = scout_fallback_config
    data_dir = tmp_path / "data"
    with Ledger(data_dir / "helmraiser.db") as ledger:
        ledger.hold_provider("openai-codex", time.time() + 3600, "maintenance", manual=True)
        fake_pi.write_script({"sessions": {"*-scout": {"text": "[]"}}})

        result = run_scout(tmp_project, data_dir, "--lens", "findings")

        assert result.exit_code == 0, result.output
        (row,) = ledger.list_scouts()
    (call,) = fake_pi.calls()
    assert call["argv"][call["argv"].index("--model") + 1] == scout["fallback"]
    assert row["model"] == scout["fallback"]
    assert row["lens"] == "findings"


@pytest.mark.parametrize(
    ("max_used", "primary_used", "fallback_used", "model_key"),
    [
        (0.85, 0.60, 0.60, "model"),
        (0.85, 0.90, 0.60, "fallback"),
        (0.10, 0.10, 0.90, "model"),
    ],
)
def test_scout_max_used_selects_and_records_model(
    scout_fallback_config,
    tmp_project,
    tmp_path,
    fake_pi,
    scout_srt_log,
    max_used,
    primary_used,
    fallback_used,
    model_key,
):
    scout, fractions = scout_fallback_config
    scout["max_used"] = max_used
    fractions.update({"openai-codex": primary_used, "opencode-go": fallback_used})
    data_dir = tmp_path / "data"
    fake_pi.write_script({"sessions": {"*-scout": {"text": "[]"}}})

    result = run_scout(tmp_project, data_dir)

    assert result.exit_code == 0, result.output
    (call,) = fake_pi.calls()
    assert call["argv"][call["argv"].index("--model") + 1] == scout[model_key]
    (row,) = Ledger(data_dir / "helmraiser.db").list_scouts()
    assert row["model"] == scout[model_key]


def test_scout_fallback_force_still_requires_usable_model(
    scout_fallback_config, tmp_project, tmp_path, fake_pi, scout_srt_log
):
    scout, fractions = scout_fallback_config
    fractions.update({"openai-codex": 0.90, "opencode-go": 0.90})
    data_dir = tmp_path / "data"
    fake_pi.write_script({"sessions": {"*-scout": {"text": "[]"}}})

    result = run_scout(tmp_project, data_dir, "--force")

    assert result.exit_code == 1, result.output
    error = json.loads(result.output)["error"]
    assert f"no headroom: {scout['model']}" in error
    assert f"no headroom: {scout['fallback']}" in error
    assert Ledger(data_dir / "helmraiser.db").list_scouts() == []
    assert fake_pi.calls() == []


@pytest.mark.parametrize(
    ("max_used", "used", "held", "reason"),
    [
        (0.85, 0.85, False, "has no headroom and is used at or above max_used 0.85"),
        (0.85, 0.90, False, "has no headroom and is used at or above max_used 0.85"),
        (None, 0.60, False, "has no headroom"),
        (0.85, 0.60, True, "is held"),
    ],
)
def test_scout_max_used_refuses_ineligible_model(
    scout_fallback_config,
    tmp_project,
    tmp_path,
    fake_pi,
    scout_srt_log,
    max_used,
    used,
    held,
    reason,
):
    scout, fractions = scout_fallback_config
    scout.pop("fallback")
    if max_used is not None:
        scout["max_used"] = max_used
    fractions["openai-codex"] = used
    data_dir = tmp_path / "data"
    ledger = Ledger(data_dir / "helmraiser.db")
    if held:
        ledger.hold_provider("openai-codex", time.time() + 3600, "maintenance", manual=True)
    fake_pi.write_script({"sessions": {"*-scout": {"text": "[]"}}})

    result = run_scout(tmp_project, data_dir)

    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["error"] == f"scout subscription {reason}: {scout['model']}"
    assert ledger.list_scouts() == []
    assert fake_pi.calls() == []


@pytest.mark.parametrize(
    ("message", "quota"),
    [("quota exhausted for this billing period", True), ("upstream disconnected", False)],
)
def test_scout_fallback_session_failure_holds_only_on_quota(
    scout_fallback_config,
    tmp_project,
    tmp_path,
    fake_pi,
    scout_srt_log,
    monkeypatch,
    message,
    quota,
):
    from helmraiser.loop import scout as scout_module
    from helmraiser.loop.budget import PAUSE_SECONDS

    scout, fractions = scout_fallback_config
    fractions["openai-codex"] = 0.90
    fixed_now = time.time()
    monkeypatch.setattr(scout_module, "time", SimpleNamespace(time=lambda: fixed_now))
    data_dir = tmp_path / "data"
    fake_pi.write_script(
        {"sessions": {"*-scout": {"stop_reason": "error", "error_message": message}}}
    )

    result = run_scout(tmp_project, data_dir)

    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["error"] == message
    (call,) = fake_pi.calls()
    assert call["argv"][call["argv"].index("--model") + 1] == scout["fallback"]
    ledger = Ledger(data_dir / "helmraiser.db")
    (row,) = ledger.list_scouts()
    assert (row["outcome"], row["model"], row["error"]) == ("failed", scout["fallback"], message)
    holds = ledger.provider_holds(fixed_now)
    if quota:
        assert holds == {
            "opencode-go": {"until": fixed_now + PAUSE_SECONDS, "detail": message, "manual": False}
        }
    else:
        assert holds == {}


@pytest.mark.usefixtures("interrupted_scout_config")
class TestScoutInterruption:
    @pytest.mark.parametrize("point", ["after-commit", "before-admission"])
    def test_scout_interrupt_at_admission(
        self, tmp_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str
    ):
        data_dir = tmp_path / "data"
        report_path = data_dir / "runs" / INTERRUPTED_SCOUT_ID / "scout.md"
        db_path = data_dir / "helmraiser.db"
        if point == "before-admission":
            # The same ID, lens and report path do not prove this invocation owns the row.
            with Ledger(db_path) as ledger:
                ledger.create_scout(
                    {
                        "id": INTERRUPTED_SCOUT_ID,
                        "project": str(tmp_project),
                        "model": "openai-codex/gpt-6.1-sol:high",
                        "lens": "docs",
                        "report_path": str(report_path),
                        "started_at": 1.0,
                    }
                )
                prior_row = ledger.get_scout(INTERRUPTED_SCOUT_ID)

        create = Ledger.create_scout

        def interrupted_create(ledger, *args, **kwargs):
            if point == "after-commit":
                create(ledger, *args, **kwargs)
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler)
            handler(signal.SIGTERM, None)

        monkeypatch.setattr(Ledger, "create_scout", interrupted_create)
        adapter = SimpleNamespace(run=Mock(side_effect=AssertionError("unexpected scout session")))
        monkeypatch.setattr(scout_commands, "get_scout_adapter", lambda *_: adapter)
        result = run_scout(
            tmp_project, data_dir, "--force", "--scout-id", INTERRUPTED_SCOUT_ID, "--lens", "docs"
        )

        adapter.run.assert_not_called()
        assert not (tmp_path / "worktrees").exists()
        with Ledger(db_path) as ledger:
            row = ledger.get_scout(INTERRUPTED_SCOUT_ID)
        if point == "before-admission":
            assert result.exit_code == 130, result.output
            assert row == prior_row
            assert not report_path.exists()
        else:
            assert result.exit_code == 1, result.output
            payload = json.loads(result.output)
            assert (payload["outcome"], payload["error"]) == ("failed", "interrupted")
            assert (payload["scout_id"], payload["lens"]) == (INTERRUPTED_SCOUT_ID, "docs")
            assert payload["written_task_ids"] == payload["written_paths"] == []
            assert row is not None and row["ended_at"] is not None
            assert (row["outcome"], row["error"], row["lens"]) == ("failed", "interrupted", "docs")
            assert row["drafts_written"] == []
            assert row["report_path"] == payload["report_path"] == str(report_path)
            assert "## Failure\n\ninterrupted" in report_path.read_text()

    @pytest.mark.parametrize("point", ["draft-committed", "intake-uncommitted"])
    def test_scout_interrupt_preserves_recorded_draft(
        self, tmp_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str
    ):
        from helmraiser.loop.intake import IntakeOutcome
        from tests.mocks.scripted_pi_adapter import PiScript, ScriptedPiAdapter

        data_dir = tmp_path / "data"
        worktrees: list[Path] = []

        def capture_worktree(path: Path) -> None:
            assert path != tmp_project and path.is_dir()
            worktrees.append(path)

        script = PiScript(final_text=json.dumps([candidate()]), action=capture_worktree)
        adapter = ScriptedPiAdapter({"scout": script})
        monkeypatch.setattr(scout_commands, "get_scout_adapter", lambda *_: adapter)

        def propose(spec, **kwargs):
            assert point == "intake-uncommitted"
            return IntakeOutcome(spec=spec, proposal={}, notes=[], errors=[])

        monkeypatch.setattr(scout_commands, "run_intake", propose)
        monkeypatch.setattr(
            scout_commands,
            "run_acceptance_check",
            lambda *a, **kw: pytest.fail("unexpected preflight"),
        )
        if point == "draft-committed":
            create = Ledger.create_scout_draft

            def interrupted_create(ledger, *args, **kwargs):
                create(ledger, *args, **kwargs)
                raise KeyboardInterrupt

            monkeypatch.setattr(Ledger, "create_scout_draft", interrupted_create)
        else:

            def interrupted_intake(ledger, task_id, *, status, **kwargs):
                assert status == "proposed"
                with ledger._write() as conn:
                    conn.execute(
                        "UPDATE scout_drafts SET intake_status = ? WHERE task_id = ?",
                        (status, task_id),
                    )
                    raise KeyboardInterrupt

            monkeypatch.setattr(Ledger, "set_scout_draft_intake", interrupted_intake)

        result = run_scout(
            tmp_project, data_dir, "--force", "--scout-id", INTERRUPTED_SCOUT_ID, "--lens", "docs"
        )

        (worktree,) = worktrees
        assert not worktree.exists()
        assert result.exit_code == 1, result.output
        payload = json.loads(result.output)
        assert (payload["outcome"], payload["error"]) == ("failed", "interrupted")
        assert (payload["scout_id"], payload["lens"]) == (INTERRUPTED_SCOUT_ID, "docs")
        path = tmp_project / ".helmraiser/tasks/tighten-parser.md"
        assert path.is_file()
        assert payload["written_paths"] == [str(path)]
        with Ledger(data_dir / "helmraiser.db") as ledger:
            (task,) = ledger.list_tasks(status="draft")
            task_id = task["task_id"]
            draft = ledger.get_scout_draft(task_id)
            row = ledger.get_scout(INTERRUPTED_SCOUT_ID)
        assert payload["written_task_ids"] == [task_id]
        assert draft is not None and draft["scout_id"] == INTERRUPTED_SCOUT_ID
        assert draft["intake_status"] == "pending"
        assert row is not None and row["ended_at"] is not None
        assert (row["outcome"], row["error"], row["lens"]) == ("failed", "interrupted", "docs")
        assert row["drafts_written"] == [task_id]
        assert row["report_path"] == payload["report_path"]
        report = Path(row["report_path"]).read_text()
        assert f"## Drafted\n\n- `{task_id}`\n" in report
        assert "## Failure\n\ninterrupted" in report

    def test_scout_interrupt_sigterm_active_session(
        self, tmp_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        class Adapter:
            worktree: Path | None = None
            second_call_returned = False

            async def run(self, request, *_):
                assert request.cwd != tmp_project and request.cwd.is_dir()
                self.worktree = request.cwd
                handler = signal.getsignal(signal.SIGTERM)
                assert callable(handler), "active scout did not install a SIGTERM handler"
                with pytest.raises(KeyboardInterrupt):
                    handler(signal.SIGTERM, None)
                handler(signal.SIGTERM, None)
                self.second_call_returned = True
                raise KeyboardInterrupt

        adapter = Adapter()
        monkeypatch.setattr(scout_commands, "get_scout_adapter", lambda *_: adapter)
        data_dir = tmp_path / "data"
        previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            result = run_scout(
                tmp_project,
                data_dir,
                "--force",
                "--scout-id",
                INTERRUPTED_SCOUT_ID,
                "--lens",
                "docs",
            )
            assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN
        finally:
            signal.signal(signal.SIGTERM, previous)

        assert adapter.second_call_returned, result.output
        assert adapter.worktree is not None and not adapter.worktree.exists()
        assert result.exit_code == 1, result.output
        payload = json.loads(result.output)
        assert (payload["outcome"], payload["error"]) == ("failed", "interrupted")
        assert (payload["scout_id"], payload["lens"]) == (INTERRUPTED_SCOUT_ID, "docs")
        assert payload["written_task_ids"] == payload["written_paths"] == []
        with Ledger(data_dir / "helmraiser.db") as ledger:
            row = ledger.get_scout(INTERRUPTED_SCOUT_ID)
        assert row is not None and row["ended_at"] is not None
        assert (row["outcome"], row["error"], row["lens"]) == ("failed", "interrupted", "docs")
        assert row["drafts_written"] == []
        assert row["report_path"] == payload["report_path"]
        report = Path(row["report_path"]).read_text()
        assert "## Drafted\n\n- None.\n" in report
        assert "## Failure\n\ninterrupted" in report

    @pytest.mark.parametrize("delivery", ["engine-task", "event-loop"])
    def test_scout_interrupt_stops_pi_child(
        self, tmp_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delivery: str
    ):
        from helmraiser.pi.adapter import PiJsonAdapter
        from helmraiser.runner.engine import ExecutionEngine
        from helmraiser.runner.process_control import ProcessController, ProcessIdentity

        class Adapter(PiJsonAdapter):
            worktree: Path | None = None

            async def run(self, req, on_event, run_id):
                assert req.cwd != tmp_project and req.cwd.is_dir()
                self.worktree = req.cwd
                return await super().run(replace(req, timeout_s=2), on_event, run_id)

        identity = ProcessIdentity(4242, 4242, "start-token")
        events: list[tuple[str, ProcessIdentity]] = []

        def terminate(child: ProcessIdentity) -> bool:
            events.append(("terminate", child))
            return True

        controller = Mock(spec=ProcessController)
        controller.identify.return_value = identity
        controller.terminate.side_effect = terminate
        adapter = Adapter(engine=ExecutionEngine(process_controller=controller))
        monkeypatch.setattr(scout_commands, "get_scout_adapter", lambda *_: adapter)

        async def drain():
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler)
            if delivery == "engine-task":
                handler(signal.SIGTERM, None)
            else:
                asyncio.get_running_loop().call_soon(handler, signal.SIGTERM, None)

        async def spawn(*args, **kwargs):
            async def wait():
                assert events == [("terminate", identity)]
                assert adapter.worktree is not None and adapter.worktree.is_dir()
                events.append(("wait", identity))
                proc.returncode = -signal.SIGTERM
                return proc.returncode

            proc = SimpleNamespace(
                pid=identity.leader_pid,
                returncode=None,
                stdin=SimpleNamespace(write=Mock(), close=Mock(), drain=drain),
                # Empty, open pipes keep the engine awaiting output when the loop is interrupted.
                stdout=asyncio.StreamReader(),
                stderr=asyncio.StreamReader(),
                wait=wait,
            )
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        result = run_scout(tmp_project, tmp_path / "data", "--force")

        assert events == [("terminate", identity), ("wait", identity)]
        controller.identify.assert_called_once_with(identity.leader_pid)
        controller.kill.assert_not_called()
        assert adapter.worktree is not None and not adapter.worktree.exists()
        assert result.exit_code == 1, result.output
        payload = json.loads(result.output)
        assert (payload["outcome"], payload["error"]) == ("failed", "interrupted")


TRIAGE_REASON = "Private triage reason that must not reach scout or owner output."


def triage_reply(*task_ids: str, decision: str = "report") -> str:
    return json.dumps(
        [{"id": task_id, "decision": decision, "reason": TRIAGE_REASON} for task_id in task_ids]
    )


def triage_prompt_drafts(call: dict) -> list[dict]:
    return json.loads(call["prompt"].split("\n", 1)[1])["drafts"]


def triage_session_count(ledger: Ledger) -> int:
    return ledger._get_conn().execute("SELECT COUNT(*) FROM triage_sessions").fetchone()[0]


@pytest.mark.import_weight
def test_auto_queue_import_weight(tmp_path, tmp_project, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    monkeypatch.setenv("HELMRAISER_CONFIG_DIR", str(config_dir))
    scout = {
        "focus_projects": [str(tmp_project)],
        "triage": True,
        "auto_queue": {"projects": [str(tmp_project)]},
    }
    (config_dir / "config.json").write_text(json.dumps({"routing": {"scout": scout}}))
    data_dir = tmp_path / "data"
    with Ledger(data_dir / "helmraiser.db") as ledger:
        seed_draft(ledger, tmp_project)
    script = dedent(r"""
        import json
        import re
        import sys

        from typer.testing import CliRunner
        from helmraiser.cli.app import app

        runner = CliRunner()
        for command in (["status"], ["drafts", "list"]):
            args = [*command, "--json", "--data-dir", sys.argv[1]]
            result = runner.invoke(app, args, catch_exceptions=False)
            assert result.exit_code == 0, result.output
            json.loads(result.stdout)
            assert "helmraiser.loop.scout_auto" not in sys.modules, command
        help_result = runner.invoke(app, ["drafts", "auto-queue", "--help"], env={"COLUMNS": "120"})
        assert help_result.exit_code == 0, help_result.output
        help_text = re.sub(r"\x1b\[[0-9;]*m", "", help_result.output)
        assert "--json" in help_text and "--data-dir" in help_text
        assert "helmraiser.loop.scout_auto" not in sys.modules
        """)
    process = subprocess.run(
        [sys.executable, "-c", script, str(data_dir)], capture_output=True, text=True
    )
    assert process.returncode == 0, process.stdout + process.stderr


class TestScoutCommand:
    @pytest.mark.parametrize("auto_enabled", [False, True])
    @pytest.mark.parametrize("triage_outcome", ["succeeded", "malformed", "interrupted"])
    def test_automatic_triage_keeps_scout_result_and_report(
        self,
        tmp_project,
        tmp_path,
        fake_pi,
        scout_srt_log,
        cli_config,
        monkeypatch,
        triage_outcome,
        auto_enabled,
    ):
        cli_config["routing"]["scout"]["triage"] = True
        if auto_enabled:
            cli_config["routing"]["scout"]["auto_queue"] = {"projects": [str(tmp_project)]}
            # Successful triage for this non-focus project still cannot queue any draft.
            from helmraiser.loop import scout_auto

            monkeypatch.setattr(scout_auto, "load_config", lambda: cli_config)
        ids = [f"{project_slug(tmp_project)}:{slug}" for slug in ("one", "two")]
        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {
                        "text": json.dumps(
                            [
                                candidate(id="one", title="One"),
                                candidate(
                                    id="two",
                                    title="Two",
                                    files=["other.py"],
                                    evidence=["other.py:1"],
                                ),
                            ]
                        ),
                        "cost": 0.12,
                        "tokens_in": 11,
                        "tokens_out": 22,
                    },
                    "*-intake": {"text": intake_proposal()},
                    "*-triage": {
                        "text": (
                            triage_reply(*ids) if triage_outcome == "succeeded" else TRIAGE_REASON
                        ),
                        "cost": 0.27,
                        "tokens_in": 70,
                        "tokens_out": 33,
                    },
                }
            }
        )
        monkeypatch.setattr(
            "helmraiser.loop.intake.run_preflight_steps",
            lambda *a, **k: {"commands": [], "error": None},
        )
        from helmraiser.pi.adapter import PiJsonAdapter

        adapter_run = PiJsonAdapter.run
        previous = signal.getsignal(signal.SIGTERM)
        triage_entered = []

        async def observe_entry(adapter, request, on_event, run_id):
            if request.stage == "triage":
                assert (data_dir / "status.json").is_file()
                with Ledger(data_dir / "helmraiser.db") as reader:
                    (row,) = reader.list_scouts()
                    assert row["outcome"] == "succeeded" and row["ended_at"] is not None
                    assert all(
                        reader.get_scout_draft(task_id)["intake_status"] == "proposed"
                        for task_id in ids
                    )
                triage_entered.append(request)
                if triage_outcome == "interrupted":
                    handler = signal.getsignal(signal.SIGTERM)
                    assert callable(handler) and handler is not previous
                    handler(signal.SIGTERM, None)
            return await adapter_run(adapter, request, on_event, run_id)

        monkeypatch.setattr(PiJsonAdapter, "run", observe_entry)
        data_dir = tmp_path / "data"
        result = run_scout(tmp_project, data_dir, "--force")
        assert result.exit_code == 0, result.output
        assert result.stderr == ""
        assert signal.getsignal(signal.SIGTERM) == previous
        assert len(triage_entered) == 1
        output = json.loads(result.stdout)
        assert output["outcome"] == "succeeded"
        assert output["written_task_ids"] == ids
        assert output["usage"]["cost_usd"] == 0.12
        session_id = output["triage"]["session_id"]
        expected_outcome = "succeeded" if triage_outcome == "succeeded" else "failed"
        assert output["triage"] == {"session_id": session_id, "outcome": expected_outcome}
        if auto_enabled:
            assert output["auto_queue"] == (
                [
                    {
                        "task_id": task_id,
                        "queued": False,
                        "reason": "project is not a focus project",
                    }
                    for task_id in ids
                ]
                if triage_outcome == "succeeded"
                else []
            )
        else:
            assert "auto_queue" not in output
        report_path = Path(output["report_path"])
        report = report_path.read_text()
        record = report_path.with_name("auto-queue.json")
        if auto_enabled and triage_outcome == "succeeded":
            assert json.loads(record.read_text(encoding="utf-8")) == output["auto_queue"]
        else:
            assert not record.exists()
        assert TRIAGE_REASON not in result.output and TRIAGE_REASON not in report
        assert session_id not in report
        with Ledger(data_dir / "helmraiser.db") as ledger:
            row = ledger.get_scout(output["scout_id"])
            assert row["outcome"] == "succeeded" and row["cost_usd"] == 0.12
            assert row["drafts_written"] == ids
            assert [row["task_id"] for row in ledger.list_tasks(status="draft")] == ids
            assert all(
                Path(r["source_path"]).read_text() == r["snapshot"]
                for r in ledger.list_tasks(status="draft")
            )
            assert triage_session_count(ledger) == 1
            session = ledger.get_triage_session(session_id)
            assert (
                session["outcome"] == expected_outcome
                and session["model"] == "openai-codex/gpt-6-astra:high"
            )
            assert session["cost_usd"] == (0 if triage_outcome == "interrupted" else 0.27)
            assert row["ended_at"] <= session["started_at"]
            decisions = ledger.triage_decisions()
            if triage_outcome == "succeeded":
                assert sorted(d["task_id"] for d in decisions) == ids
                assert all(
                    d["reason"] == TRIAGE_REASON and d["session_id"] == session_id
                    for d in decisions
                )
            else:
                assert decisions == []
                assert session["error"] == (
                    "interrupted"
                    if triage_outcome == "interrupted"
                    else "triage verdict is not valid JSON"
                )
        if triage_outcome != "interrupted":
            *earlier, triage_call = fake_pi.calls()
            assert [call["session_id"].rsplit("-", 1)[1] for call in earlier] == [
                "scout",
                "intake",
                "intake",
            ]
            assert triage_call["session_id"] == f"{session_id}-triage"
            assert triage_call["cwd"] == str(tmp_project)
            assert [d["id"] for d in triage_prompt_drafts(triage_call)] == ids
            allow_write = srt_calls(scout_srt_log)[-1]["settings"]["filesystem"]["allowWrite"]
            assert str(tmp_project) not in allow_write
            assert str(triage_entered[0].session_dir) in allow_write
            assert str(triage_entered[0].run_dir) not in allow_write
        assert not triage_entered[0].run_dir.exists()

    @pytest.mark.parametrize("auto_enabled", [False, True])
    @pytest.mark.parametrize(
        "mode", ["disabled", "failed", "empty", "upgrade", "skip", "start-error"]
    )
    def test_automatic_triage_no_session_leaves_scout_json_unchanged(
        self,
        tmp_project,
        tmp_path,
        fake_pi,
        scout_srt_log,
        cli_config,
        monkeypatch,
        mode,
        auto_enabled,
    ):
        from helmraiser.loop import scout_triage

        data_dir = tmp_path / "data"
        cli_config["routing"]["scout"]["triage"] = mode != "disabled"
        if auto_enabled:
            cli_config["routing"]["scout"]["auto_queue"] = {"projects": [str(tmp_project)]}
        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {
                        "text": {"failed": "bad scout output", "empty": "[]"}.get(
                            mode, json.dumps([candidate()])
                        )
                    },
                    "*-intake": {"text": intake_proposal()},
                }
            }
        )
        monkeypatch.setattr(
            "helmraiser.loop.intake.run_preflight_steps",
            lambda *a, **k: {"commands": [], "error": None},
        )
        called = []
        original = scout_triage.triage_scout

        def triage(*args):
            called.append(True)
            if mode == "skip":
                return scout_triage.TriageResult(
                    None, "skipped", skip_reason="provider held\n  until later"
                )
            if mode == "start-error":
                raise RuntimeError(TRIAGE_REASON)
            return original(*args)

        monkeypatch.setattr(scout_triage, "triage_scout", triage)
        if mode == "upgrade":
            from tests.ledger.test_db import make_v13_ledger

            data_dir.mkdir()
            make_v13_ledger(data_dir / "helmraiser.db", run_status="running")
        result = run_scout(tmp_project, data_dir, "--force")
        assert result.exit_code == int(mode == "failed"), result.output
        output = json.loads(result.stdout)
        assert "triage" not in output
        if auto_enabled:
            assert output["auto_queue"] == []
        else:
            assert "auto_queue" not in output
        assert output["outcome"] == ("failed" if mode == "failed" else "succeeded")
        expected_stderr = {
            "upgrade": "triage skipped: ledger upgrade to version 14 pending: 1 run still running\n",
            "skip": "triage skipped: provider held until later\n",
            "start-error": "triage skipped: could not start or settle the session\n",
        }.get(mode, "")
        assert result.stderr == expected_stderr
        assert bool(called) == bool(expected_stderr)
        assert all(not call["session_id"].endswith("-triage") for call in fake_pi.calls())
        with Ledger(data_dir / "helmraiser.db") as ledger:
            assert ledger.get_scout(output["scout_id"])["outcome"] == output["outcome"]
            if ledger.triage_available:
                assert triage_session_count(ledger) == 0
            else:
                assert mode == "upgrade"

    @pytest.mark.parametrize(
        "mode",
        [
            "json",
            "text",
            "action-error",
            "publish-error",
            "publish-interrupted",
            "save-interrupted",
        ],
    )
    def test_auto_queue_after_successful_triage(
        self, tmp_project, tmp_path, cli_config, monkeypatch, fake_pi, scout_srt_log, mode
    ):
        cli_config["routing"]["scout"].update(
            triage=True,
            focus_projects=[str(tmp_project)],
            auto_queue={"projects": [str(tmp_project)]},
        )
        config_path = tmp_path / "auto-config.json"
        config_path.write_text(json.dumps(cli_config))
        monkeypatch.setattr(config_module, "CONFIG_FILE", config_path)
        slugs = ["z-first", "a-second"]
        ids = [f"{project_slug(tmp_project)}:{slug}" for slug in slugs]
        (tmp_project / ".helmraiser").mkdir(exist_ok=True)
        (tmp_project / ".helmraiser/notes.md").write_text("# Direction\n\nStrengthen tests.\n")
        (tmp_project / "tests").mkdir(exist_ok=True)
        candidates = []
        for slug in slugs:
            test_path = f"tests/test_{slug.replace('-', '_')}.py"
            (tmp_project / test_path).write_text("def test_widget():\n    assert True\n")
            candidates.append(
                candidate(
                    id=slug,
                    title=f"False picture: {slug}",
                    files=[test_path],
                    evidence=[f"{test_path}:1"],
                )
            )
        subprocess.run(["git", "-C", str(tmp_project), "add", "tests"], check=True)
        subprocess.run(["git", "-C", str(tmp_project), "commit", "-qm", "Add tests"], check=True)
        proposal = (
            intake_proposal()
            .replace(
                "    timeout: 120\n",
                '    timeout: 120\n    red_on_base: true\n    red_output: "MUTANT SURVIVED: widget"\n',
            )
            .replace("plan: false", "plan: false\nrisk: normal")
        )
        votes = json.loads(triage_reply(ids[1], decision="queue")) + json.loads(
            triage_reply(ids[0])
        )
        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {"text": json.dumps(candidates)},
                    "*-intake": {"text": proposal},
                    "*-triage": {"text": json.dumps(votes)},
                }
            }
        )

        def preflight(repo, steps, **kwargs):
            return {
                "head": head_commit(repo),
                "commands": [
                    {
                        "name": step.name,
                        "command": step.run,
                        "red_on_base": step.red_on_base,
                        "red_output": step.red_output,
                        "exit_code": 1,
                        "passed": False,
                        "output": "MUTANT SURVIVED: widget",
                        "seconds": 0.1,
                    }
                    for step in steps
                ],
            }

        monkeypatch.setattr("helmraiser.loop.intake.run_preflight_steps", preflight)
        if mode == "action-error":
            from helmraiser.loop import scout_auto

            def fail(*args):
                raise RuntimeError(TRIAGE_REASON)

            monkeypatch.setattr(scout_auto, "auto_queue_drafts", fail)
        if mode == "save-interrupted":
            upsert = Ledger.upsert_task

            def interrupt_after_commit(ledger, spec, document):
                task_id = upsert(ledger, spec, document)
                if task_id == ids[1] and spec.status == "queued":
                    raise KeyboardInterrupt
                return task_id

            monkeypatch.setattr(Ledger, "upsert_task", interrupt_after_commit)
        publications = []
        write = scout_commands.write_status

        def publish(ledger, directory):
            publications.append([row["task_id"] for row in ledger.list_tasks(status="queued")])
            if mode == "publish-interrupted":
                raise KeyboardInterrupt
            if mode == "publish-error" and publications[-1]:
                raise OSError(TRIAGE_REASON)
            write(ledger, directory)

        monkeypatch.setattr(scout_commands, "write_status", publish)
        data_dir = tmp_path / "data"
        options = ["--force", "--lens", "tests"]
        if mode == "text":
            result = runner.invoke(
                app, ["scout", str(tmp_project), "--data-dir", str(data_dir), *options]
            )
        else:
            result = run_scout(tmp_project, data_dir, *options)
        if mode == "publish-interrupted":
            assert publications == [[]]
            assert [call["session_id"].rsplit("-", 1)[1] for call in fake_pi.calls()] == [
                "scout",
                "intake",
                "intake",
            ]
            with Ledger(data_dir / "helmraiser.db") as ledger:
                (scout,) = ledger.list_scouts()
                assert scout["outcome"] == "succeeded"
                assert triage_session_count(ledger) == 0
                assert all(ledger.get_task(task_id)["status"] == "draft" for task_id in ids)
            assert result.exit_code != 0
            return
        assert result.exit_code == 0, result.output
        assert result.stderr == "" and TRIAGE_REASON not in result.output
        if mode == "text":
            assert [
                line.strip() for line in result.stdout.splitlines() if "auto-queue" in line
            ] == [
                f"auto-queue {ids[0]}: left for a person",
                f"auto-queue {ids[1]}: queued",
            ]
        else:
            payload = json.loads(result.stdout)
            assert payload["outcome"] == "succeeded" and payload["written_task_ids"] == ids
            assert payload["triage"]["outcome"] == "succeeded"
            assert payload["auto_queue"] == (
                []
                if mode == "action-error"
                else [
                    {"task_id": ids[0], "queued": False, "reason": "left for a person"},
                    {"task_id": ids[1], "queued": True, "reason": "queued"},
                ]
            )
        assert publications == ([[]] if mode == "action-error" else [[], [ids[1]]])
        assert [call["session_id"].rsplit("-", 1)[1] for call in fake_pi.calls()] == [
            "scout",
            "intake",
            "intake",
            "triage",
        ]
        with Ledger(data_dir / "helmraiser.db") as ledger:
            (scout,) = ledger.list_scouts()
            assert scout["outcome"] == "succeeded"
            assert TRIAGE_REASON not in Path(scout["report_path"]).read_text()
            decisions = ledger.triage_decisions()
            assert {row["decision"] for row in decisions} == {"report", "queue"}
            assert all(row["reason"] == TRIAGE_REASON for row in decisions)
            assert ledger.get_triage_session(decisions[0]["session_id"])["outcome"] == "succeeded"
            assert ledger.get_task(ids[0])["status"] == "draft"
            assert ledger.get_task(ids[1])["status"] == (
                "draft" if mode == "action-error" else "queued"
            )

    @pytest.mark.parametrize("declared", [True, False])
    def test_body_path_notes_are_saved_in_scout_drafts(
        self,
        tmp_project: Path,
        tmp_path: Path,
        fake_pi: FakePi,
        scout_srt_log: Path,
        cli_config: dict,
        monkeypatch: pytest.MonkeyPatch,
        declared: bool,
    ):
        if not declared:

            def unscoped_draft(*args, **kwargs):
                parsed = parse_frontmatter(render_draft(*args, **kwargs))
                parsed["frontmatter"].pop("paths")
                return serialize_frontmatter(parsed["frontmatter"], parsed["body"])

            monkeypatch.setattr("helmraiser.loop.scout.render_draft", unscoped_draft)
        (tmp_project / "docs").mkdir()
        for name in ("context", "evidence", "notes"):
            (tmp_project / f"docs/{name}.md").write_text("Context\n")
        notes_path = tmp_project / ".helmraiser/notes.md"
        notes_path.parent.mkdir(exist_ok=True)
        notes_path.write_text("Read docs/notes.md.")
        subprocess.run(["git", "-C", str(tmp_project), "add", "docs"], check=True)
        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {
                        "text": json.dumps(
                            [
                                candidate(
                                    change="Update docs/context.md.",
                                    evidence=["docs/evidence.md:1"],
                                )
                            ]
                        )
                    },
                    "*-intake": {"text": intake_proposal()},
                }
            }
        )
        monkeypatch.setattr(
            "helmraiser.loop.intake.run_preflight_steps",
            lambda *args, **kwargs: {"commands": [], "error": None},
        )
        data_dir = tmp_path / "data"

        result = run_scout(tmp_project, data_dir, "--force")

        assert result.exit_code == 0, result.output
        note = (
            "body mentions files outside paths: docs/context.md"
            " — add them to paths if the task edits them"
        )
        ledger = Ledger(data_dir / "helmraiser.db")
        (row,) = ledger.list_tasks(status="draft")
        intake = ledger.get_scout_draft(row["task_id"])
        assert intake["intake_notes"].count(note) == int(declared)
        assert intake["acceptance_scope_sha256"] == draft_acceptance_scope_hash(row["snapshot"])
        for excluded in ("docs/evidence.md", "docs/notes.md"):
            assert excluded not in str(intake["intake_notes"])
        report = Path(json.loads(result.output)["report_path"]).read_text()
        assert (note in report) == declared
        drafts = runner.invoke(app, ["drafts", "--data-dir", str(data_dir), "--json"])
        assert drafts.exit_code == 0, drafts.output
        assert (note in json.loads(drafts.output)[0]["intake_notes"]) == declared
        path = tmp_project / ".helmraiser/tasks/tighten-parser.md"
        for text in (path.read_text(), row["snapshot"]):
            spec = parse_task(text, path, {})
            assert spec.status == "draft"
            assert spec.paths == (("src/parser.py", "tests/test_parser.py") if declared else None)

    def test_shell_syntax_notes_are_saved_before_preflight(
        self,
        tmp_project: Path,
        tmp_path: Path,
        fake_pi: FakePi,
        scout_srt_log: Path,
        cli_config: dict,
        monkeypatch: pytest.MonkeyPatch,
    ):
        proposal = intake_proposal().replace(
            "    run: pytest tests/new_test.py",
            "    run: |\n      cat <<'END'\n      ```json",
        )
        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {"text": json.dumps([candidate()])},
                    "*-intake": {"text": proposal},
                }
            }
        )
        data_dir = tmp_path / "data"
        seen = []

        def preflight(repo, steps, **kwargs):
            ledger = Ledger(data_dir / "helmraiser.db")
            (row,) = ledger.list_tasks(status="draft")
            intake = ledger.get_scout_draft(row["task_id"])
            assert intake["intake_status"] == "proposed"
            syntax_notes = [n for n in intake["intake_notes"] if "shell syntax" in n]
            assert len(syntax_notes) == 1
            note = syntax_notes[0]
            assert "verify step tests" in note and "here-document" in note
            assert steps[0].run == "cat <<'END'\n```json\n"
            assert intake["proposal"]["verify"][0]["run"] == steps[0].run
            seen.append(note)
            return {"commands": [], "error": None}

        monkeypatch.setattr("helmraiser.loop.intake.run_preflight_steps", preflight)

        result = run_scout(tmp_project, data_dir, "--force")

        assert result.exit_code == 0, result.output
        assert len(seen) == 1
        payload = json.loads(result.output)
        report = Path(payload["report_path"]).read_text()
        assert seen[0] in report
        drafts = runner.invoke(app, ["drafts", "--data-dir", str(data_dir), "--json"])
        assert drafts.exit_code == 0, drafts.output
        assert seen[0] in json.loads(drafts.output)[0]["intake_notes"]
        human = runner.invoke(app, ["drafts", "--data-dir", str(data_dir)])
        assert human.exit_code == 0 and seen[0] in human.output

    def test_project_notes_reach_fake_pi_prompt_and_generated_draft(
        self,
        tmp_project: Path,
        tmp_path: Path,
        fake_pi: FakePi,
        scout_srt_log: Path,
        cli_config: dict,
        monkeypatch: pytest.MonkeyPatch,
    ):
        notes = "Use node --import tsx; the tsx CLI cannot open sockets."
        notes_path = tmp_project / ".helmraiser" / "notes.md"
        notes_path.parent.mkdir(exist_ok=True)
        notes_path.write_text(notes, encoding="utf-8")
        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {"text": json.dumps([candidate(id="noted", title="Noted")])},
                    "*-intake": {"text": intake_proposal()},
                }
            }
        )
        monkeypatch.setattr(
            "helmraiser.loop.intake.run_preflight_steps",
            lambda *args, **kwargs: {"commands": [], "error": None},
        )

        result = run_scout(tmp_project, tmp_path / "data", "--force")

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        run_dir = Path(payload["report_path"]).parent
        assert notes in (run_dir / "prompt-scout-1.md").read_text(encoding="utf-8")
        draft = (tmp_project / ".helmraiser" / "tasks" / "noted.md").read_text(encoding="utf-8")
        assert draft.count("## Project notes (Helmraiser)") == 1
        assert draft.count(notes) == 1

    def test_happy_path_writes_two_drafts_and_reports_ruling(
        self,
        tmp_project: Path,
        tmp_path: Path,
        fake_pi: FakePi,
        scout_srt_log: Path,
        cli_config: dict,
        monkeypatch: pytest.MonkeyPatch,
    ):
        candidates = [
            candidate(id="bad-before", verify_hints=[{}]),
            candidate(
                id="one",
                title="One",
                files=["tests/new_test.py"],
                verify_hints=[{"run": "echo probe", "purpose": "Probe"}],
            ),
            candidate(id="bad-after", verify_hints=[{"command": "true", "timeout": False}]),
            candidate(
                id="ruling",
                title="Needs choice",
                needs_owner_ruling=True,
                ruling_question="A or B?",
            ),
            candidate(id="two", title="Two", size="M", files=["tests/second_test.py"]),
        ]
        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {
                        "text": json.dumps(candidates),
                        "cost": 0.12,
                        "tokens_in": 11,
                        "tokens_out": 22,
                    },
                    "*-intake": [
                        {"text": intake_proposal()},
                        {"text": intake_proposal().replace("new_test.py", "second_test.py")},
                    ],
                }
            }
        )
        data_dir = tmp_path / "data"
        monkeypatch.setattr(
            "helmraiser.loop.intake.run_preflight_steps",
            lambda repo, steps, **kwargs: {
                "commands": [
                    {
                        "name": "tests",
                        "exit_code": 1,
                        "passed": False,
                        "seconds": 0.2,
                        "output": f"ERROR: file or directory not found: {steps[0].run.split()[-1]}",
                        "tail": f"ERROR: file or directory not found: {steps[0].run.split()[-1]}",
                        "hints": [],
                    }
                ],
                "error": None,
            },
        )

        result = run_scout(tmp_project, data_dir, "--force")

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["outcome"] == "succeeded"
        assert len(payload["written_task_ids"]) == 2
        assert sorted(path.name for path in (tmp_project / ".helmraiser/tasks").glob("*.md")) == [
            "one.md",
            "two.md",
        ]
        ledger = Ledger(data_dir / "helmraiser.db")
        task_rows = ledger.list_tasks(status="draft")
        assert [row["id"] for row in task_rows] == ["one", "two"]
        for task_row in task_rows:
            spec = parse_task(task_row["snapshot"], Path(task_row["source_path"]), cli_config)
            assert spec.status == "draft" and "intake" not in spec.extra
            assert spec.verify[0].name == "tests" and spec.verify[0].timeout == 120
            assert Path(task_row["source_path"]).read_text() == task_row["snapshot"]
            prepared = ledger.get_scout_draft(task_row["task_id"])
            assert prepared is not None and prepared["proposal"]["verify"][0]["name"] == "tests"
            assert prepared["preflight"]["summary"] == "expected red"
        row = ledger.get_scout(payload["scout_id"])
        assert row is not None and row["outcome"] == "succeeded"
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=tmp_project,
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()
        assert row["head_commit"] == head
        assert (row["cost_usd"], row["tokens_in"], row["tokens_out"]) == (0.12, 11, 22)
        report = Path(payload["report_path"]).read_text()
        assert "Needs choice" in report and "A or B?" in report
        assert (
            "## Rejected candidates\n\n- bad-before: candidate verify_hints requires a non-empty command or run\n- bad-after: candidate verify_hints timeout must be a positive integer"
            in report
        )
        prepared = ledger.get_scout_draft(task_rows[0]["task_id"])
        assert prepared["candidate"]["verify_hints"] == [
            {"command": "echo probe", "purpose": "Probe"}
        ]
        listed = runner.invoke(app, ["drafts", "--data-dir", str(data_dir), "--json"])
        assert listed.exit_code == 0, listed.output
        json.loads(listed.output)
        assert '"verify"' in report and "Preflight: expected red" in report
        assert not (tmp_project / ".helmraiser/tasks/ruling.md").exists()
        calls = fake_pi.calls()
        scout_calls = [call for call in calls if call["session_id"].endswith("-scout")]
        intake_calls = [call for call in calls if call["session_id"].endswith("-intake")]
        assert len(scout_calls) == 1 and len(intake_calls) == 2
        call = scout_calls[0]
        assert (
            call["argv"][call["argv"].index("--model") + 1]
            == cli_config["routing"]["scout"]["model"]
        )
        assert call["argv"][call["argv"].index("--tools") + 1] == "read,grep,find,ls"
        assert call["argv"][-1].startswith("@")
        assert not Path(call["cwd"]).exists()
        sandbox_calls = srt_calls(scout_srt_log)
        assert len(sandbox_calls) == 3
        sandbox_call = sandbox_calls[0]
        writes = sandbox_call["settings"]["filesystem"]["allowWrite"]
        assert call["cwd"] not in writes and "/tmp" not in writes

    def test_scout_intake_failure_continues_to_next_draft(
        self,
        tmp_project: Path,
        tmp_path: Path,
        fake_pi: FakePi,
        scout_srt_log: Path,
        cli_config: dict,
        monkeypatch: pytest.MonkeyPatch,
    ):
        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {
                        "text": json.dumps(
                            [
                                candidate(id="bad", title="Bad"),
                                candidate(id="good", title="Good", files=["good.py"]),
                            ]
                        )
                    },
                    "*-intake": [{"text": "not yaml"}, {"text": intake_proposal()}],
                }
            }
        )
        calls: list[str] = []

        def preflight(repo, steps, **kwargs):
            calls.append(steps[0].name)
            return {"commands": [], "error": None}

        monkeypatch.setattr("helmraiser.loop.intake.run_preflight_steps", preflight)
        data_dir = tmp_path / "data"

        result = run_scout(tmp_project, data_dir, "--force")

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["outcome"] == "succeeded" and len(payload["written_task_ids"]) == 2
        ledger = Ledger(data_dir / "helmraiser.db")
        failed = ledger.get_scout_draft(payload["written_task_ids"][0])
        prepared = ledger.get_scout_draft(payload["written_task_ids"][1])
        assert failed is not None and failed["intake_status"] == "intake_failed"
        assert "fenced yaml" in failed["intake_error"] and failed["preflight"] is None
        assert prepared is not None and prepared["intake_status"] == "proposed"
        assert prepared["preflight"]["summary"] == "green"
        assert calls == ["tests"]

    @pytest.mark.parametrize(
        "command,marker,expected",
        [
            ("test ! -f README.md || { echo intended; exit 1; }", "intended", "expected red"),
            ("test -f README.md", "intended", "fail(1)"),
            ("echo ERR_MODULE_NOT_FOUND; exit 1", None, "fail(1)"),
            ("echo ERR_MODULE_NOT_FOUND; exit 1", "intended", "fail(1)"),
        ],
    )
    def test_scout_marked_existing_file_check(
        self, tmp_project, tmp_path, fake_pi, scout_srt_log, cli_config, command, marker, expected
    ):
        proposal = intake_proposal().replace(
            "run: pytest tests/new_test.py",
            f"red_on_base: true\n    red_output: {marker or 'null'}\n    run: {command}",
        )
        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {"text": json.dumps([candidate(files=["README.md"])])},
                    "*-intake": {"text": proposal},
                }
            }
        )
        data_dir = tmp_path / "data"
        result = run_scout(tmp_project, data_dir, "--force", "--max", "1")
        assert result.exit_code == 0, result.output
        task_id = json.loads(result.output)["written_task_ids"][0]
        draft = Ledger(data_dir / "helmraiser.db").get_scout_draft(task_id)
        assert draft["preflight"]["summary"] == expected
        if expected == "fail(1)":
            diagnostic = (
                "cannot detect the change"
                if command == "test -f README.md"
                else (
                    "has no red_output"
                    if marker is None
                    else "expected red_output text was not in the output"
                )
            )
            assert diagnostic in draft["preflight"]["steps"][0]["tail"]
            report = Path(json.loads(result.output)["report_path"]).read_text()
            assert diagnostic in report
        paths = list((tmp_project / ".helmraiser/tasks").glob("*.md"))
        assert len(paths) == 1
        fm = parse_frontmatter(paths[0].read_text())["frontmatter"]
        assert fm["verify"][0]["red_on_base"] is True
        assert fm["status"] == "draft"
        assert "intake" not in fm
        calls = [c for c in fake_pi.calls() if c["session_id"].endswith("-intake")]
        assert len(calls) == (2 if expected == "fail(1)" else 1)

    @pytest.mark.parametrize("second_fails", [False, True])
    def test_scout_reproposes_failed_check_and_keeps_second(
        self, tmp_project, tmp_path, fake_pi, scout_srt_log, cli_config, second_fails, monkeypatch
    ):
        from helmraiser.loop import intake as intake_logic

        prompts = []
        build_prompt = intake_logic.build_intake_prompt

        def capture(spec, config, feedback=None):
            prompt = build_prompt(spec, config, feedback)
            prompts.append(prompt)
            return prompt

        monkeypatch.setattr(intake_logic, "build_intake_prompt", capture)
        first_command = "printf 'base-check-failure\\n'; exit 1"
        second_command = "exit 1" if second_fails else "exit 0"
        first = intake_proposal(name="broken").replace("pytest tests/new_test.py", first_command)
        second = intake_proposal(name="replacement").replace(
            "pytest tests/new_test.py", second_command
        )
        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {"text": json.dumps([candidate(files=["README.md"])])},
                    "*-intake": [{"text": first}, {"text": second}],
                }
            }
        )
        data_dir = tmp_path / "data"
        result = run_scout(tmp_project, data_dir, "--force", "--max", "1")
        assert result.exit_code == 0, result.output
        out = json.loads(result.output)
        calls = [c for c in fake_pi.calls() if c["session_id"].endswith("-intake")]
        assert len(calls) == 2
        first_prompt, retry_prompt = prompts
        assert "## Failed acceptance check" not in first_prompt
        assert "## Failed acceptance check" in retry_prompt
        assert "Your previous proposal was run on the unchanged code." in retry_prompt
        blocks = [
            p.split("## Current acceptance block\n\n```yaml\n")[1].split("```")[0] for p in prompts
        ]
        assert blocks[0] == blocks[1]
        assert "verify:" not in blocks[0]
        assert "Step: broken" in retry_prompt
        assert first_command in retry_prompt and "base-check-failure" in retry_prompt
        ledger = Ledger(data_dir / "helmraiser.db")
        task_id = out["written_task_ids"][0]
        draft = ledger.get_scout_draft(task_id)
        assert draft["proposal"]["verify"][0]["name"] == "replacement"
        assert draft["preflight"]["summary"] == ("fail(1)" if second_fails else "green")
        fm = parse_frontmatter(Path(out["written_paths"][0]).read_text())["frontmatter"]
        assert fm["verify"][0]["run"] == second_command
        assert fm["status"] == "draft" and "intake" not in fm
        assert ledger.get_task(task_id)["snapshot"] == Path(out["written_paths"][0]).read_text()
        # Intake reads the scout's hints on both attempts; the written draft keeps only
        # the verify intake wrote, so the body cannot contradict it.
        assert all("## Verify hints" in prompt for prompt in prompts)
        written_body = parse_frontmatter(Path(out["written_paths"][0]).read_text())["body"]
        assert "## Verify hints" not in written_body
        assert "## Goal" in written_body and "## Change" in written_body
        note = "re-proposed after a failed acceptance check: broken"
        assert note in draft["intake_notes"]
        assert note in Path(out["report_path"]).read_text()
        listing = runner.invoke(
            app, ["drafts", "list", "--all", "--json", "--data-dir", str(data_dir)]
        )
        assert listing.exit_code == 0, listing.output
        assert note in listing.output

    @pytest.mark.parametrize("mode", ["mixed", "retry-error", "no-steps"])
    def test_retry_feedback_diagnostics_and_failure_fallback(
        self, tmp_project, tmp_path, fake_pi, scout_srt_log, cli_config, monkeypatch, mode
    ):
        from helmraiser.loop import intake as intake_logic

        feedbacks = []
        build_prompt = intake_logic.build_intake_prompt

        def capture(spec, config, feedback=None):
            feedbacks.append(feedback)
            return build_prompt(spec, config, feedback)

        monkeypatch.setattr(intake_logic, "build_intake_prompt", capture)
        proposal = intake_proposal(name="first").replace(
            "evidence: []",
            "  - name: blocked\n    run: echo blocked\n"
            "  - name: okay\n    run: true\n"
            "  - name: missing\n    run: pytest tests/new_test.py\nevidence: []",
        )
        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {
                        "text": json.dumps(
                            [
                                candidate(id="one", title="One", files=["tests/new_test.py"]),
                                candidate(id="two", title="Two", files=["tests/later_test.py"]),
                            ]
                        )
                    },
                    "*-intake": [
                        {"text": proposal},
                        {
                            "text": (
                                "not yaml"
                                if mode == "retry-error"
                                else intake_proposal(name="second")
                            )
                        },
                        {"text": intake_proposal(name="later")},
                    ],
                }
            }
        )
        seen = []

        def preflight(repo, steps, **kwargs):
            seen.append(steps[0].name)
            if mode == "no-steps":
                return {"commands": [], "error": "infrastructure unavailable"}
            return {
                "commands": [
                    {
                        "name": step.name,
                        "exit_code": 0 if step.name in {"okay", "second", "later"} else 1,
                        "seconds": 0.1,
                        "output": (
                            "Could not find 'tests/new_test.py'"
                            if step.name == "missing"
                            else "diagnostic"
                        ),
                        "tail": (
                            "PREFIX" + "x" * 2000
                            if step.name == "first"
                            else (
                                "Could not find 'tests/new_test.py'"
                                if step.name == "missing"
                                else "diagnostic"
                            )
                        ),
                        "hints": ["sandbox hint"] if step.name == "blocked" else [],
                    }
                    for step in steps
                ],
                "error": None,
            }

        monkeypatch.setattr("helmraiser.loop.intake.run_preflight_steps", preflight)
        data_dir = tmp_path / "data"
        result = run_scout(tmp_project, data_dir, "--force", "--max", "2")
        assert result.exit_code == 0, result.output
        out = json.loads(result.output)
        ledger = Ledger(data_dir / "helmraiser.db")
        first = ledger.get_scout_draft(out["written_task_ids"][0])
        if mode == "no-steps":
            assert len(feedbacks) == 2 and feedbacks == [None, None]
            assert seen == ["first", "second"]
            return
        assert len(feedbacks) == 3
        feedback = feedbacks[1]
        assert "Step: first" in feedback and "Step: blocked" in feedback
        assert "Step: okay" not in feedback and "Step: missing" not in feedback
        assert "Command: echo blocked" in feedback
        assert "PREFIX" not in feedback and "x" * 2000 in feedback
        note = "re-proposed after a failed acceptance check: first, blocked"
        assert note in first["intake_notes"]
        assert note in Path(out["report_path"]).read_text()
        later = ledger.get_scout_draft(out["written_task_ids"][1])
        assert later["intake_status"] == "proposed"
        if mode == "retry-error":
            assert seen == ["first", "later"]
            assert first["intake_status"] == "intake_failed"
            assert first["preflight"]["summary"] == "fail(1)"
            fm = parse_frontmatter(Path(out["written_paths"][0]).read_text())["frontmatter"]
            assert fm["verify"][0]["name"] == "first"
        else:
            assert seen == ["first", "second", "later"]
            assert first["preflight"]["summary"] == "green"

    def test_retry_prompt_hides_environment_values_and_url_passwords(
        self, tmp_project, tmp_path, fake_pi, scout_srt_log, cli_config, monkeypatch
    ):
        from helmraiser.loop import intake as intake_logic

        project_file(
            tmp_project,
            '[defaults.env]\nSERVICE_TOKEN = "tok-9f8e7d6c5b"\n\n'
            '[[services]]\nname = "postgres"\nimage = "postgres:16"\nport = 5432\n'
            'provides = { DATABASE_URL = "postgresql://app:pg-pass-4711@{host}:{port}/app" }\n',
        )
        prompts = []
        build_prompt = intake_logic.build_intake_prompt

        def capture(spec, config, feedback=None):
            prompt = build_prompt(spec, config, feedback)
            prompts.append(prompt)
            return prompt

        monkeypatch.setattr(intake_logic, "build_intake_prompt", capture)
        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {"text": json.dumps([candidate(files=["README.md"])])},
                    "*-intake": [
                        {"text": intake_proposal(name="env-dump").replace("pytest", "env #")},
                        {"text": intake_proposal(name="replacement")},
                    ],
                }
            }
        )
        leaked = (
            "SERVICE_TOKEN=tok-9f8e7d6c5b\n"
            "DATABASE_URL=postgresql://app:pg-pass-4711@127.0.0.1:54321/app\n"
            "retry against postgresql://admin:other-pw-99@db.internal:5432/app\n"
            "connection refused"
        )

        def preflight(repo, steps, **kwargs):
            failing = steps[0].name == "env-dump"
            return {
                "commands": [
                    {
                        "name": steps[0].name,
                        "exit_code": 1 if failing else 0,
                        "seconds": 0.1,
                        "output": leaked,
                        "tail": leaked if failing else "",
                        "hints": [],
                    }
                ],
                "services": [{"name": "postgres", "host_port": 54321}],
                "error": None,
            }

        monkeypatch.setattr("helmraiser.loop.intake.run_preflight_steps", preflight)

        result = run_scout(tmp_project, tmp_path / "data", "--force", "--max", "1")

        assert result.exit_code == 0, result.output
        assert len(prompts) == 2
        retry_prompt = prompts[1]
        assert "Step: env-dump" in retry_prompt and "connection refused" in retry_prompt
        for secret in ("tok-9f8e7d6c5b", "pg-pass-4711", "other-pw-99"):
            assert secret not in retry_prompt
        assert "SERVICE_TOKEN=<redacted:SERVICE_TOKEN>" in retry_prompt
        assert "DATABASE_URL=<redacted:DATABASE_URL>" in retry_prompt
        assert "postgresql://admin:<redacted>@db.internal:5432/app" in retry_prompt

    @pytest.mark.parametrize(
        "evidence_class,second_fails,verify_fails",
        [
            ("fail", False, False),
            ("fail", True, False),
            ("sandbox", False, False),
            ("sandbox", True, False),
            ("sandbox", True, True),
            ("green", False, False),
            ("expected red", False, False),
        ],
    )
    def test_scout_evidence_retry_feedback_and_reporting(
        self,
        tmp_project,
        tmp_path,
        fake_pi,
        scout_srt_log,
        cli_config,
        monkeypatch,
        evidence_class,
        second_fails,
        verify_fails,
    ):
        from helmraiser.loop import intake as intake_logic

        feedbacks = []
        build_prompt = intake_logic.build_intake_prompt

        def capture(spec, config, feedback=None):
            feedbacks.append(feedback)
            return build_prompt(spec, config, feedback)

        monkeypatch.setattr(intake_logic, "build_intake_prompt", capture)
        retry = evidence_class in {"fail", "sandbox"}

        def proposal(name):
            return (
                intake_proposal(name="verify")
                .replace("pytest tests/new_test.py", "echo verify")
                .replace(
                    "evidence: []",
                    f"""evidence:
  - name: {name}
    run: echo {name}
    timeout: 29
    red_on_base: {str(evidence_class == 'expected red').lower()}
    red_output: {('diagnostic-' + name) if evidence_class == 'expected red' else 'null'}
    artifacts: [result.txt]
    criteria: Results recorded""",
                )
            )

        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {"text": json.dumps([candidate(files=["README.md"])])},
                    "*-intake": [
                        {"text": proposal("browser-original")},
                        {"text": proposal("browser-replacement")},
                    ],
                }
            }
        )
        seen = []

        def preflight(repo, steps, **kwargs):
            seen.append(steps)
            commands = []
            for index, step in enumerate(steps):
                failed = (
                    verify_fails
                    if index == 0
                    else (evidence_class != "green" and (len(seen) == 1 or second_fails))
                )
                commands.append(
                    {
                        "name": step.name,
                        "exit_code": 1 if failed else 0,
                        "seconds": 0.1,
                        "output": f"diagnostic-{step.name}",
                        "tail": f"diagnostic-{step.name}",
                        "hints": (
                            ["sandbox hint"]
                            if index == 1 and failed and evidence_class == "sandbox"
                            else []
                        ),
                        "red_on_base": step.red_on_base,
                        "red_output": step.red_output,
                    }
                )
            return {"commands": commands, "error": None}

        monkeypatch.setattr("helmraiser.loop.intake.run_preflight_steps", preflight)
        data_dir = tmp_path / "data"
        result = run_scout(tmp_project, data_dir, "--force", "--max", "1")
        assert result.exit_code == 0, result.output
        count = 2 if retry else 1
        assert len(seen) == len(feedbacks) == count
        assert len([c for c in fake_pi.calls() if c["session_id"].endswith("-intake")]) == count
        assert [[step.name for step in steps] for steps in seen] == [
            ["verify", "browser-original"],
            *([["verify", "browser-replacement"]] if retry else []),
        ]
        assert feedbacks[0] is None
        note = "re-proposed after a failed acceptance check: " + (
            "verify, browser-original" if verify_fails else "browser-original"
        )
        if retry:
            feedback = feedbacks[1]
            assert "Step: browser-original" in feedback
            assert "Command: echo browser-original" in feedback
            assert "diagnostic-browser-original" in feedback
            if verify_fails:
                assert feedback.index("Step: verify") < feedback.index("Step: browser-original")
                assert "Command: echo verify" in feedback
            else:
                assert "Step: verify" not in feedback
                assert "echo verify" not in feedback
        out = json.loads(result.output)
        ledger = Ledger(data_dir / "helmraiser.db")
        task_id = out["written_task_ids"][0]
        draft = ledger.get_scout_draft(task_id)
        name = "browser-replacement" if retry else "browser-original"
        final_class = evidence_class if not retry or second_fails else "green"
        summary = (
            "fail(1)"
            if verify_fails
            else (f"{final_class}(1)" if final_class in {"fail", "sandbox"} else final_class)
        )
        assert draft["preflight"]["summary"] == summary
        classes = [("verify", "fail" if verify_fails else "green"), (name, final_class)]
        assert [(s["name"], s["class"]) for s in draft["preflight"]["steps"]] == classes
        text = Path(out["written_paths"][0]).read_text()
        fm = parse_frontmatter(text)["frontmatter"]
        assert fm["evidence"][0]["name"] == name
        assert fm["evidence"][0]["run"] == f"echo {name}"
        assert draft["proposal"]["evidence"][0]["name"] == name
        assert ledger.get_task(task_id)["snapshot"] == text
        assert (note in draft["intake_notes"]) == retry
        assert any("re-proposed" in n for n in draft["intake_notes"]) == retry
        report = Path(out["report_path"]).read_text()
        assert (note in report) == retry
        for step_name, step_class in classes:
            assert step_name in report and step_class in report
        listing = runner.invoke(
            app, ["drafts", "list", "--all", "--json", "--data-dir", str(data_dir)]
        )
        assert listing.exit_code == 0, listing.output
        row = json.loads(listing.output)[0]
        assert [(s["name"], s["class"]) for s in row["preflight"]["steps"]] == classes
        assert row["preflight"]["summary"] == summary
        assert (note in row["intake_notes"]) == retry

    def test_scout_preflights_verify_then_evidence(
        self, tmp_project, tmp_path, fake_pi, scout_srt_log, cli_config, monkeypatch
    ):
        proposal = intake_proposal(name="verify", timeout=11).replace(
            "evidence: []",
            """evidence:
  - name: evidence-green
    run: echo evidence
    timeout: 23
    artifacts: [result.txt]
    criteria: Results recorded
  - name: evidence-red
    run: echo red
    timeout: 37
    red_on_base: true
    red_output: diagnostic
    artifacts: [red.txt]
    criteria: Regression reproduced""",
        )
        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {"text": json.dumps([candidate(files=["README.md"])])},
                    "*-intake": {"text": proposal},
                }
            }
        )
        seen = []

        def preflight(repo, steps, **kwargs):
            seen.append(steps)
            return {
                "commands": [
                    {
                        "name": step.name,
                        "exit_code": 1 if step.red_on_base else 0,
                        "seconds": 0.1,
                        "output": "diagnostic",
                        "tail": "diagnostic",
                        "hints": [],
                        "red_on_base": step.red_on_base,
                        "red_output": step.red_output,
                    }
                    for step in steps
                ],
                "error": None,
            }

        monkeypatch.setattr("helmraiser.loop.intake.run_preflight_steps", preflight)
        data_dir = tmp_path / "data"
        result = run_scout(tmp_project, data_dir, "--force", "--max", "1")
        assert result.exit_code == 0, result.output
        assert len(seen) == 1
        assert all(isinstance(step, VerifyStep) for step in seen[0])
        assert [step.red_output for step in seen[0]] == [None, None, "diagnostic"]
        assert [(s.name, s.run, s.timeout, s.sandbox, s.red_on_base) for s in seen[0]] == [
            ("verify", "pytest tests/new_test.py", 11, None, False),
            ("evidence-green", "echo evidence", 23, None, False),
            ("evidence-red", "echo red", 37, None, True),
        ]
        assert len([c for c in fake_pi.calls() if c["session_id"].endswith("-intake")]) == 1
        out = json.loads(result.output)
        draft = Ledger(data_dir / "helmraiser.db").get_scout_draft(out["written_task_ids"][0])
        assert [(s["name"], s["class"]) for s in draft["preflight"]["steps"]] == [
            ("verify", "green"),
            ("evidence-green", "green"),
            ("evidence-red", "expected red"),
        ]
        assert draft["preflight"]["summary"] == "expected red"
        assert not any("re-proposed" in note for note in draft["intake_notes"])

    def test_scout_preflights_drafts_serially_with_step_timeouts(
        self,
        tmp_project: Path,
        tmp_path: Path,
        fake_pi: FakePi,
        scout_srt_log: Path,
        cli_config: dict,
        monkeypatch: pytest.MonkeyPatch,
    ):
        cli_config["routing"]["scout"]["max_drafts_per_run"] = 4
        candidates = [
            candidate(
                id=f"task-{n}",
                title=f"Task {n}",
                files=["tests/new_test.py" if n == 1 else f"tests/new_{n}.py"],
            )
            for n in range(4)
        ]
        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {"text": json.dumps(candidates)},
                    "*-intake": [
                        {"text": intake_proposal(name=f"step-{n}", timeout=10 + n)}
                        for n in (0, 1, 2, 2, 3, 3)
                    ],
                }
            }
        )
        seen: list[tuple[str, int]] = []
        active = False
        outputs = [
            "",
            "Could not find 'tests/new_test.py'",
            "listen EPERM /tmp/x.pipe",
            "assert 1 == 2",
        ]

        def preflight(repo, steps, **kwargs):
            nonlocal active
            assert not active
            active = True
            step = steps[0]
            seen.append((step.name, step.timeout))
            index = int(step.name.removeprefix("step-"))
            hints = ["sandbox hint"] if index == 2 else []
            payload = {
                "commands": [
                    {
                        "name": step.name,
                        "exit_code": 0 if index == 0 else 1,
                        "passed": index == 0,
                        "seconds": 0.1,
                        "output": outputs[index],
                        "tail": outputs[index],
                        "hints": hints,
                    }
                ],
                "error": None,
            }
            active = False
            return payload

        monkeypatch.setattr("helmraiser.loop.intake.run_preflight_steps", preflight)
        data_dir = tmp_path / "data"

        result = run_scout(tmp_project, data_dir, "--force", "--max", "4")

        assert result.exit_code == 0, result.output
        assert seen == [(f"step-{n}", 10 + n) for n in (0, 1, 2, 2, 3, 3)]
        ledger = Ledger(data_dir / "helmraiser.db")
        preflights = [
            ledger.get_scout_draft(task_id)["preflight"]
            for task_id in json.loads(result.output)["written_task_ids"]
        ]
        assert [preflight["summary"] for preflight in preflights] == [
            "green",
            "expected red",
            "sandbox(1)",
            "fail(1)",
        ]
        for n, task_id in enumerate(json.loads(result.output)["written_task_ids"]):
            notes = ledger.get_scout_draft(task_id)["intake_notes"]
            retry_note = f"re-proposed after a failed acceptance check: step-{n}"
            assert (retry_note in notes) == (n >= 2)
        for n, preflight in enumerate(preflights):
            assert preflight["steps"] == [
                {
                    "name": f"step-{n}",
                    "exit_code": 0 if n == 0 else 1,
                    "seconds": 0.1,
                    "class": ("green", "expected red", "sandbox", "fail")[n],
                    "hint": "sandbox hint" if n == 2 else None,
                    "tail": outputs[n],
                }
            ]

    @pytest.mark.parametrize("response", ["not json\nlast line", "{}"])
    def test_malformed_json_fails_without_drafts(
        self,
        response,
        tmp_project: Path,
        tmp_path: Path,
        fake_pi: FakePi,
        scout_srt_log: Path,
        cli_config: dict,
    ):
        fake_pi.write_script({"sessions": {"*-scout": {"text": response}}})
        data_dir = tmp_path / "data"

        result = run_scout(tmp_project, data_dir, "--force")

        assert result.exit_code == 1, result.output
        payload = json.loads(result.output)
        assert payload["outcome"] == "failed" and payload["written_task_ids"] == []
        report = Path(payload["report_path"]).read_text()
        assert response in report
        assert (
            "malformed scout JSON" if response.startswith("not") else "must be a JSON list"
        ) in report
        assert Ledger(data_dir / "helmraiser.db").list_tasks() == []

    def test_all_rejected_succeeds(self, tmp_project, tmp_path, fake_pi, scout_srt_log, cli_config):
        fake_pi.write_script(
            {"sessions": {"*-scout": {"text": json.dumps([candidate(verify_hints=[{}])])}}}
        )
        data_dir = tmp_path / "data"
        result = run_scout(tmp_project, data_dir, "--force")
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["outcome"] == "succeeded" and payload["written_task_ids"] == []
        ledger = Ledger(data_dir / "helmraiser.db")
        assert ledger.list_tasks() == []
        assert ledger.get_scout(payload["scout_id"])["outcome"] == "succeeded"
        assert (
            "## Rejected candidates\n\n- tighten-parser: candidate verify_hints requires"
            in Path(payload["report_path"]).read_text()
        )

    def test_task_validation_rejection_does_not_consume_draft_slot(
        self,
        tmp_project: Path,
        tmp_path: Path,
        fake_pi: FakePi,
        scout_srt_log: Path,
        cli_config: dict,
        monkeypatch: pytest.MonkeyPatch,
    ):
        settings = tmp_project / ".vscode/settings.json"
        settings.parent.mkdir()
        settings.write_text("{}", encoding="utf-8")
        subprocess.run(["git", "add", ".vscode/settings.json"], cwd=tmp_project, check=True)
        subprocess.run(
            ["git", "commit", "-m", "Track editor settings"], cwd=tmp_project, check=True
        )
        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {
                        "text": json.dumps(
                            [
                                candidate(id="z-first", title="First", files=["tests/new_test.py"]),
                                candidate(
                                    id="protected",
                                    title="Update editor settings",
                                    files=[".vscode/settings.json"],
                                    evidence=[".vscode/settings.json:1"],
                                ),
                                candidate(
                                    id="a-last", title="Last", files=["tests/second_test.py"]
                                ),
                            ]
                        )
                    },
                    "*-intake": [
                        {"text": intake_proposal()},
                        {"text": intake_proposal().replace("new_test.py", "second_test.py")},
                    ],
                }
            }
        )
        preflight_ids: list[str] = []

        def preflight(repo, steps, **kwargs):
            preflight_ids.append(kwargs["task"])
            return {"commands": [], "error": None}

        monkeypatch.setattr("helmraiser.loop.intake.run_preflight_steps", preflight)
        data_dir = tmp_path / "data"

        result = run_scout(tmp_project, data_dir, "--force", "--max", "2")

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["outcome"] == "succeeded"
        draft_ids = ["z-first", "a-last"]
        task_ids = [f"{project_slug(tmp_project.resolve())}:{draft_id}" for draft_id in draft_ids]
        task_dir = tmp_project.resolve() / ".helmraiser" / "tasks"
        paths = [task_dir / f"{draft_id}.md" for draft_id in draft_ids]
        assert payload["written_paths"] == [str(path) for path in paths]
        assert payload["written_task_ids"] == task_ids
        assert preflight_ids == draft_ids
        assert set(task_dir.iterdir()) == set(paths)

        ledger = Ledger(data_dir / "helmraiser.db")
        assert {row["task_id"]: row["status"] for row in ledger.list_tasks()} == dict.fromkeys(
            task_ids, "draft"
        )
        for path, task_id in zip(paths, task_ids, strict=True):
            assert parse_task(path.read_text(), path, {}).isolation == "process"
            draft = ledger.get_scout_draft(task_id)
            assert draft is not None and draft["intake_status"] == "proposed"
            assert draft["preflight"]["summary"] == "green"

        report = Path(payload["report_path"]).read_text()
        rejection = report.split("## Rejected candidates\n\n", 1)[1].splitlines()[0]
        assert rejection.startswith(
            "- protected: paths entry '.vscode/settings.json' names .vscode,"
        )
        assert "which the sandbox never lets a run write" in rejection
        assert "## Failure" not in report

    @pytest.mark.parametrize("symlink_kind", ["task-file", "tasks-directory"])
    def test_symlinked_draft_destinations_cannot_escape_repository(
        self,
        symlink_kind: str,
        tmp_project: Path,
        tmp_path: Path,
        fake_pi: FakePi,
        scout_srt_log: Path,
        cli_config: dict,
    ):
        outside = tmp_path / "outside"
        outside.mkdir()
        helmraiser_dir = tmp_project / ".helmraiser"
        helmraiser_dir.mkdir(exist_ok=True)
        task_dir = helmraiser_dir / "tasks"
        if symlink_kind == "tasks-directory":
            task_dir.symlink_to(outside, target_is_directory=True)
        else:
            task_dir.mkdir()
            (task_dir / "one.md").symlink_to(outside / "one.md")
        fake_pi.write_script(
            {"sessions": {"*-scout": {"text": json.dumps([candidate(id="one", title="One")])}}}
        )

        result = run_scout(tmp_project, tmp_path / "data", "--force")

        assert result.exit_code == 1, result.output
        payload = json.loads(result.output)
        assert payload["outcome"] == "failed" and payload["written_task_ids"] == []
        assert "symlink" in payload["error"]
        assert not (outside / "one.md").exists()
        assert Ledger(tmp_path / "data" / "helmraiser.db").list_tasks() == []

    def test_invalid_project_config_uses_json_error_response(
        self,
        tmp_project: Path,
        tmp_path: Path,
        fake_pi: FakePi,
        scout_srt_log: Path,
        cli_config: dict,
    ):
        project_file(tmp_project, '[scout]\nexclude = "not-a-list"\n')

        result = run_scout(tmp_project, tmp_path / "data", "--force")

        assert result.exit_code == 1
        assert "scout.exclude must be a list of strings" in json.loads(result.output)["error"]
        assert fake_pi.calls() == []

    def test_duplicate_candidates_are_skipped_and_later_candidate_fills_cap(
        self,
        tmp_project: Path,
        tmp_path: Path,
        fake_pi: FakePi,
        scout_srt_log: Path,
        cli_config: dict,
    ):
        data_dir = tmp_path / "data"
        ledger = Ledger(data_dir / "helmraiser.db")
        from tests.ledger.test_db import make_spec

        ledger.upsert_task(
            make_spec(tmp_project, "old", status="failed", title="Existing title"), ""
        )
        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {
                        "text": json.dumps(
                            [
                                candidate(id="old", title="Different"),
                                candidate(id="new-title", title="  EXISTING   TITLE "),
                                candidate(id="fresh", title="Fresh"),
                            ]
                        )
                    }
                }
            }
        )

        result = run_scout(tmp_project, data_dir, "--force", "--max", "1")

        payload = json.loads(result.output)
        assert result.exit_code == 0 and payload["written_task_ids"] == [
            f"{str(tmp_project).replace('/', '-')}:fresh"
        ]
        assert len(payload["skipped_duplicates"]) == 2

    @pytest.mark.parametrize(
        "pending", [None, "literal", "glob", "directory", "legacy", "done", "other"]
    )
    def test_overlap_skips_and_disjoint_candidate_fills_cap(
        self, tmp_project, tmp_path, fake_pi, scout_srt_log, cli_config, monkeypatch, pending
    ):
        data_dir = tmp_path / "data"
        ledger = Ledger(data_dir / "helmraiser.db")
        if pending is not None:
            repo = tmp_path / "other" if pending == "other" else tmp_project
            seed_draft(ledger, repo, id="existing", title="Existing", files=["a.py", "b.py"])
            row = ledger.list_tasks()[0]
            path = Path(row["source_path"])
            parsed = parse_frontmatter(row["snapshot"])
            fm = parsed["frontmatter"]
            fm["source"] = "manual"
            if pending == "glob":
                fm["paths"] = ["*.py"]
            elif pending == "directory":
                fm["paths"] = ["src/"]
            elif pending == "legacy":
                fm.pop("paths")
            elif pending == "done":
                fm["status"] = "failed"
            snapshot = serialize_frontmatter(fm, parsed["body"])
            ledger.upsert_task(parse_task(snapshot, path, {}), snapshot)
            path.write_text(row["snapshot"].replace("a.py", "unrelated.py"))
        files = ["src/a.py"] if pending == "directory" else ["b.py", "a.py", "b.py"]
        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {
                        "text": json.dumps(
                            [
                                candidate(id="one", title="One", files=files),
                                candidate(id="two", title="Two", files=files),
                                candidate(id="three", title="Three", files=["disjoint.txt"]),
                            ]
                        )
                    },
                    "*-intake": {"text": intake_proposal()},
                }
            }
        )
        calls = []
        monkeypatch.setattr(
            "helmraiser.loop.intake.run_preflight_steps",
            lambda *a, **kw: calls.append(True) or {"commands": [], "error": None},
        )
        result = run_scout(tmp_project, data_dir, "--force", "--max", "3")
        assert result.exit_code == 0, result.output
        out = json.loads(result.output)
        blocked = pending in ("literal", "glob", "directory")
        shared = "src/a.py" if pending == "directory" else "b.py, a.py"
        expected = (
            [f"one: overlaps existing on {shared}", f"two: overlaps existing on {shared}"]
            if blocked
            else [f"two: overlaps one on {shared}"]
        )
        assert out["skipped_duplicates"] == expected
        report = Path(out["report_path"]).read_text()
        assert all(message in report for message in expected)
        written = [Path(p).stem for p in out["written_paths"]]
        assert written == (["three"] if blocked else ["one", "three"])
        assert len(calls) == len(written)
        assert len([c for c in fake_pi.calls() if c["session_id"].endswith("-intake")]) == len(
            written
        )
        assert not (tmp_project / ".helmraiser/tasks/two.md").exists()
        assert "two" not in [row["id"] for row in ledger.list_tasks()]

    def test_focus_and_pause_gates_refuse_without_starting(
        self,
        tmp_project: Path,
        tmp_path: Path,
        fake_pi: FakePi,
        scout_srt_log: Path,
        cli_config: dict,
    ):
        data_dir = tmp_path / "data"
        result = run_scout(tmp_project, data_dir)
        assert result.exit_code == 1 and "not in routing.scout.focus_projects" in result.output
        assert Ledger(data_dir / "helmraiser.db").list_scouts() == []
        assert fake_pi.calls() == []

        cli_config["routing"]["scout"]["focus_projects"] = [str(tmp_project)]
        cli_config["routing"]["scout"]["paused_projects"] = [str(tmp_project)]
        result = run_scout(tmp_project, data_dir)
        assert result.exit_code == 1 and "paused" in result.output
        assert Ledger(data_dir / "helmraiser.db").list_scouts() == []
        assert fake_pi.calls() == []

    def test_request_respects_lens_draft_cap_but_force_bypasses_it(
        self,
        tmp_project: Path,
        tmp_path: Path,
        fake_pi: FakePi,
        scout_srt_log: Path,
        cli_config: dict,
    ):
        cli_config["routing"]["scout"].update(
            focus_projects=[str(tmp_project)], max_pending_per_lens=1
        )
        data_dir = tmp_path / "data"
        ledger = Ledger(data_dir / "helmraiser.db")
        seed_draft_owner(ledger, tmp_project, "docs-scout", "docs")
        task_id = seed_draft(ledger, tmp_project)
        ledger.create_scout_draft(task_id, "docs-scout", {})
        ledger.request_scouts([tmp_project], lens="docs")
        [request] = ledger.list_scout_requests()
        fake_pi.write_script({"sessions": {"*-scout": {"text": "[]"}}})

        result = run_scout(tmp_project, data_dir, "--request-id", str(request["id"]))
        assert result.exit_code == 1, result.output
        assert json.loads(result.output) == {
            "error": "lens 'docs' already has 1 pending scout drafts (maximum 1)",
            "scout_waiting": True,
            "lens": "docs",
        }
        assert fake_pi.calls() == []
        assert ledger.list_scout_requests() == [request]

        forced = run_scout(tmp_project, data_dir, "--force", "--lens", "docs")
        assert forced.exit_code == 0, forced.output
        assert json.loads(forced.output)["lens"] == "docs"
        [call] = fake_pi.calls()
        assert call["session_id"].endswith("-scout")
        assert ledger.list_scout_requests() == [request]

    def test_max_must_be_positive_and_is_capped(
        self,
        tmp_project: Path,
        tmp_path: Path,
        fake_pi: FakePi,
        scout_srt_log: Path,
        cli_config: dict,
    ):
        invalid = run_scout(tmp_project, tmp_path / "invalid", "--force", "--max", "0")
        assert invalid.exit_code == 1 and "positive" in invalid.output
        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {
                        "text": json.dumps(
                            [
                                candidate(id=str(n), title=f"Task {n}", files=[f"file{n}.py"])
                                for n in range(1, 6)
                            ]
                        )
                    }
                }
            }
        )
        capped = run_scout(tmp_project, tmp_path / "capped", "--force", "--max", "20")
        assert capped.exit_code == 0
        assert len(json.loads(capped.output)["written_task_ids"]) == 3


def run_draft_triage(scout: str, data_dir: Path, *args: str):
    return runner.invoke(app, ["drafts", "triage", scout, "--data-dir", str(data_dir), *args])


def run_close_reported(data_dir: Path, *args: str):
    return runner.invoke(app, ["drafts", "close-reported", "--data-dir", str(data_dir), *args])


def run_drafts_auto_queue(repo: Path, data_dir: Path, *args: str):
    return runner.invoke(
        app, ["drafts", "auto-queue", str(repo), "--data-dir", str(data_dir), *args]
    )


class TestDraftCommands:
    @pytest.mark.parametrize("mode", ["disabled", "busy", "empty"])
    def test_auto_queue_cli_backend_refusal_or_empty(
        self, tmp_path, tmp_project, monkeypatch, cli_config, mode
    ):
        from helmraiser.loop import scout_auto

        data_dir = tmp_path / "selected"
        data_dir.mkdir()
        repo = tmp_project.resolve()
        scouting = cli_config["routing"]["scout"]
        scouting.update(focus_projects=[str(repo)], triage=True)
        scouting["auto_queue"]["projects"] = [] if mode == "disabled" else [str(repo)]
        notes = repo / ".helmraiser" / "notes.md"
        notes.parent.mkdir(exist_ok=True)
        notes.write_text("## Direction\n\nUseful tests.\n")
        monkeypatch.setattr(scout_auto, "load_config", lambda: cli_config)
        publish = Mock()
        monkeypatch.setattr(scout_commands, "write_status", publish)
        reason = {
            "disabled": "project is not enabled for automatic queueing",
            "busy": "another automatic queueing pass is running",
            "empty": None,
        }[mode]
        if mode == "busy":
            with scout_auto._project_pass_lock(repo, data_dir) as acquired:
                assert acquired
                result = run_drafts_auto_queue(repo, data_dir, "--json")
                text = run_drafts_auto_queue(repo, data_dir)
        else:
            result = run_drafts_auto_queue(repo, data_dir, "--json")
            text = run_drafts_auto_queue(repo, data_dir)
        assert result.exit_code == text.exit_code == 0, (result.output, text.output)
        assert json.loads(result.stdout) == {"project": str(repo), "reason": reason, "results": []}
        assert text.stdout == (reason or "No scout draft is waiting for automatic queueing.") + "\n"
        assert (data_dir / "helmraiser.db").is_file()
        publish.assert_not_called()

    def test_auto_queue_cli_preserves_result_if_status_publication_fails(
        self, tmp_path, tmp_project, monkeypatch
    ):
        from helmraiser.loop import scout_auto

        data_dir = tmp_path / "selected"
        repo = tmp_project.resolve()
        subdir = repo / "subdir"
        subdir.mkdir()
        rows = [
            {"task_id": "refused", "queued": False, "reason": "acceptance check did not pass"},
            {"task_id": "proved", "queued": True, "reason": "queued"},
        ]
        writes = []

        def run(root, ledger, base):
            assert (root, ledger.db_path, base) == (repo, data_dir / "helmraiser.db", data_dir)
            assert ledger.list_tasks() == []
            return {"project": str(root), "reason": None, "results": rows}

        def publish(ledger, base):
            assert base == data_dir and ledger.db_path == base / "helmraiser.db"
            writes.append(base)
            raise OSError("status unavailable")

        monkeypatch.setattr(scout_auto, "auto_queue_waiting_drafts", run)
        monkeypatch.setattr(scout_commands, "write_status", publish)
        result = run_drafts_auto_queue(subdir, data_dir, "--json")
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {"project": str(repo), "reason": None, "results": rows}
        text = run_drafts_auto_queue(subdir, data_dir)
        assert text.exit_code == 0, text.output
        assert (
            text.stdout
            == "auto-queue refused: acceptance check did not pass\nauto-queue proved: queued\n"
        )
        assert writes == [data_dir, data_dir]

    def test_auto_queue_cli_sigterm_before_results(self, tmp_path, tmp_project, monkeypatch):
        from helmraiser.loop import scout_auto

        previous = signal.getsignal(signal.SIGTERM)

        def stop(*args):
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler) and handler is not previous
            handler(signal.SIGTERM, None)
            pytest.fail("signal did not interrupt the pass")

        monkeypatch.setattr(scout_auto, "auto_queue_waiting_drafts", stop)
        result = run_drafts_auto_queue(tmp_project, tmp_path / "data", "--json")
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {
            "project": str(tmp_project.resolve()),
            "reason": "automatic queueing interrupted",
            "results": [],
        }
        assert signal.getsignal(signal.SIGTERM) == previous

    def test_auto_queue_cli_rejects_parent_data_dir_before_opening_ledger(
        self, tmp_path, tmp_project, monkeypatch
    ):
        default = tmp_path / "default"
        alternate = tmp_path / "alternate"
        monkeypatch.setenv("HELMRAISER_DATA_DIR", str(default))
        with Ledger(default / "helmraiser.db") as ledger:
            task_id = seed_draft(ledger, tmp_project)
            before = ledger.get_task(task_id)
        open_ledger = Mock(wraps=Ledger)
        monkeypatch.setattr(scout_commands, "Ledger", open_ledger)

        result = runner.invoke(
            app, ["drafts", "--data-dir", str(alternate), "auto-queue", str(tmp_project), "--json"]
        )

        assert result.exit_code == 1, result.output
        assert json.loads(result.stdout) == {"error": "put --data-dir after drafts auto-queue"}
        open_ledger.assert_not_called()
        assert not alternate.exists()
        with Ledger(default / "helmraiser.db", read_only=True) as ledger:
            assert ledger.get_task(task_id) == before

    def test_auto_queue_cli_errors_exit_one(self, tmp_path, tmp_project):
        invalid = tmp_path / "missing"
        result = run_drafts_auto_queue(invalid, tmp_path / "data", "--json")
        assert result.exit_code == 1, result.output
        assert json.loads(result.stdout) == {"error": f"not a git repository: {invalid}"}
        assert not (tmp_path / "data").exists()

        bad_data_dir = tmp_path / "file"
        bad_data_dir.touch()
        result = run_drafts_auto_queue(tmp_project, bad_data_dir, "--json")
        assert result.exit_code == 1, result.output
        assert str(bad_data_dir) in json.loads(result.stdout)["error"]

    def test_close_reported_cli_project_preview_and_close(self, tmp_path, monkeypatch):
        data_dir = tmp_path / "data"
        project, other = tmp_path / "project", tmp_path / "other"
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(scout_loop, "time", SimpleNamespace(time=lambda: REPORTED_SWEEP_NOW))
        config_module.save_config({"routing": {"scout": {"reported_close_days": 5}}})
        with Ledger(data_dir / "helmraiser.db") as ledger:
            task_id = seed_draft(ledger, project, id="target", title="Target report")
            outside = seed_draft(ledger, other, id="outside", title="Outside report")
            for reported in (task_id, outside):
                report_draft(ledger, reported, "Later", now=REPORTED_SWEEP_NOW - 6 * 86_400)
            before = ledger.list_tasks()
            files = {
                Path(row["source_path"]): Path(row["source_path"]).read_bytes() for row in before
            }
            other_before = ledger.get_task(outside)
            before_config = config_module.CONFIG_FILE.read_bytes()
            status = data_dir / "status.json"
            writes = []
            write_status = scout_commands.write_status

            def publish(db, directory):
                writes.append(db.get_task(task_id)["status"])
                write_status(db, directory)

            monkeypatch.setattr(scout_commands, "write_status", publish)
            preview = run_close_reported(data_dir, "--project", "project", "--dry-run", "--json")
            assert preview.exit_code == 0, preview.output
            assert json.loads(preview.stdout) == [
                {
                    "task_id": task_id,
                    "title": "Target report",
                    "reported_at": "2026-01-04T00:00:00+00:00",
                    "action": "would_close",
                }
            ]
            assert ledger.list_tasks() == before
            assert all(path.read_bytes() == content for path, content in files.items())
            assert config_module.CONFIG_FILE.read_bytes() == before_config
            assert not status.exists() and writes == []

            live = run_close_reported(data_dir, "--project", "project")
            assert live.exit_code == 0, live.output
            assert (
                live.stdout
                == f"closed {task_id} Target report (reported at 2026-01-04T00:00:00+00:00)\n"
            )
            assert ledger.get_task(task_id)["status"] == "dropped"
            assert ledger.get_task(outside) == other_before
            other_path = Path(other_before["source_path"])
            assert other_path.read_bytes() == files[other_path]
            assert status.is_file() and writes == ["dropped"]

        listed = runner.invoke(
            app, ["drafts", "list", "--reported", "--data-dir", str(data_dir), "--json"]
        )
        assert listed.exit_code == 0, listed.output
        assert [row["task_id"] for row in json.loads(listed.stdout)] == [outside]

    def test_close_reported_cli_preserves_absolute_project_key(self, tmp_path, monkeypatch):
        data_dir = tmp_path / "data"
        project, alias = tmp_path / "project", tmp_path / "alias"
        project.mkdir()
        alias.symlink_to(project, target_is_directory=True)
        monkeypatch.setattr(scout_loop, "time", SimpleNamespace(time=lambda: REPORTED_SWEEP_NOW))
        with Ledger(data_dir / "helmraiser.db") as ledger:
            report = {"status": "reported", "metadata": "reported_at: 1970-01-01\n"}
            selected = seed_task_file(ledger, alias, None, "alias-report", **report)
            excluded = seed_task_file(ledger, project, None, "canonical-report", **report)
            assert ledger.get_task(selected)["project"] == str(alias)
            before = ledger.get_task(excluded)

            result = run_close_reported(data_dir, "--project", str(alias), "--json")

            assert result.exit_code == 0, result.output
            assert json.loads(result.stdout) == [
                {
                    "task_id": selected,
                    "title": "Task alias-report",
                    "reported_at": "1970-01-01",
                    "action": "closed",
                }
            ]
            assert ledger.get_task(selected)["status"] == "dropped"
            assert ledger.get_task(excluded) == before
            assert Path(before["source_path"]).read_text() == before["snapshot"]

    @pytest.mark.parametrize("flag", ["--project", "--data-dir"])
    def test_close_reported_cli_rejects_scope_before_subcommand(self, tmp_path, monkeypatch, flag):
        alternate = tmp_path / "alternate-data"
        selected = tmp_path / "selected-project"
        data_dir = default_data_dir()
        monkeypatch.setattr(scout_loop, "time", SimpleNamespace(time=lambda: REPORTED_SWEEP_NOW))
        with Ledger(data_dir / "helmraiser.db") as ledger:
            for project in (selected, tmp_path / "other-project"):
                task_id = seed_draft(ledger, project, id="old")
                report_draft(ledger, task_id, "Later", now=0)
            before = ledger.list_tasks()
            result = runner.invoke(
                app,
                [
                    "drafts",
                    flag,
                    str(selected if flag == "--project" else alternate),
                    "close-reported",
                    "--json",
                ],
            )
            assert result.exit_code == 2, result.output
            assert json.loads(result.stdout) == {"error": f"put {flag} after drafts close-reported"}
            assert ledger.list_tasks() == before
            assert all(
                Path(row["source_path"]).read_bytes() == row["snapshot"].encode() for row in before
            )
        assert not (data_dir / "status.json").exists()
        assert not alternate.exists()
        assert not config_module.CONFIG_FILE.exists()

    def test_close_reported_cli_rejects_empty_project(self, tmp_path, monkeypatch):
        data_dir = tmp_path / "data"
        monkeypatch.setattr(scout_loop, "time", SimpleNamespace(time=lambda: REPORTED_SWEEP_NOW))
        with Ledger(data_dir / "helmraiser.db") as ledger:
            for project in (tmp_path / "a", tmp_path / "b"):
                task_id = seed_draft(ledger, project, id="old")
                report_draft(ledger, task_id, "Later", now=0)
            before = ledger.list_tasks()

            result = run_close_reported(data_dir, "--project", "", "--json")

            assert result.exit_code == 2, result.output
            assert json.loads(result.stdout) == {"error": "--project must not be empty"}
            assert ledger.list_tasks() == before
            assert all(
                Path(row["source_path"]).read_bytes() == row["snapshot"].encode() for row in before
            )
        assert not (data_dir / "status.json").exists()
        assert not config_module.CONFIG_FILE.exists()

    def test_close_reported_cli_prints_mixed_results_and_exits_one(self, tmp_path, monkeypatch):
        data_dir = tmp_path / "data"
        monkeypatch.setattr(scout_loop, "time", SimpleNamespace(time=lambda: REPORTED_SWEEP_NOW))
        with Ledger(data_dir / "helmraiser.db") as ledger:
            missing = seed_draft(ledger, tmp_path, id="missing", title="Missing report")
            valid = seed_draft(ledger, tmp_path, id="valid", title="Valid report")
            for task_id in (missing, valid):
                report_draft(ledger, task_id, "Later", now=0)
            before = ledger.get_task(missing)
            path = Path(before["source_path"])
            path.unlink()
            writes = []
            monkeypatch.setattr(scout_commands, "write_status", lambda *args: writes.append(args))

            mixed = run_close_reported(data_dir, "--json")
            assert mixed.exit_code == 1, mixed.output
            assert json.loads(mixed.stdout) == [
                {
                    "task_id": missing,
                    "title": "Missing report",
                    "reported_at": "1970-01-01T00:00:00+00:00",
                    "action": "error",
                    "error": f"draft file not found: {path}",
                },
                {
                    "task_id": valid,
                    "title": "Valid report",
                    "reported_at": "1970-01-01T00:00:00+00:00",
                    "action": "closed",
                },
            ]
            assert ledger.get_task(missing) == before
            assert not path.exists()
            assert ledger.get_task(valid)["status"] == "dropped"
            assert len(writes) == 1

            error_only = run_close_reported(data_dir)
            assert error_only.exit_code == 1, error_only.output
            assert error_only.stdout == (
                f"error {missing} Missing report (reported at 1970-01-01T00:00:00+00:00): "
                f"draft file not found: {path}\n"
            )
            assert len(writes) == 1

    def test_close_reported_cli_fresh_preview_does_not_create_state(self, tmp_path):
        data_dir = tmp_path / "data"

        result = run_close_reported(data_dir, "--dry-run", "--json")

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == []
        assert not config_module.CONFIG_DIR.exists()
        assert not data_dir.exists()

    def test_close_reported_cli_invalid_config_exits_two(self, tmp_path):
        data_dir = tmp_path / "data"
        config_module.save_config({"routing": {"scout": {"reported_close_days": False}}})

        result = run_close_reported(data_dir, "--dry-run", "--json")

        assert result.exit_code == 2, result.output
        assert json.loads(result.stdout) == {
            "error": "routing.scout.reported_close_days must be a positive integer"
        }
        assert not data_dir.exists()

    def test_manual_triage_replaces_pending_decisions_and_only_shows_totals(
        self,
        tmp_project,
        tmp_path,
        fake_pi,
        scout_srt_log,
        cli_config,
    ):
        data_dir = tmp_path / "data"
        assert cli_config["routing"]["scout"]["triage"] is False
        cli_config["routing"]["scout"]["enabled"] = False
        with Ledger(data_dir / "helmraiser.db") as ledger:
            one = seed_scouted_draft(ledger, tmp_project, head_commit(tmp_project), id="one")
            scout = ledger.get_scout_draft(one)["scout_id"]
            two = seed_draft(ledger, tmp_project, id="two")
            reported = seed_draft(ledger, tmp_project, id="reported")
            for task_id in (two, reported):
                ledger.create_scout_draft(task_id, scout, candidate())
            ledger.set_task_status(reported, "reported")
            manual = seed_draft(ledger, tmp_project, id="manual")
            other = seed_draft(ledger, tmp_project, id="other")
            other_scout = ledger.create_scout(
                {
                    "id": "other-scout",
                    "project": str(tmp_project),
                    "model": "p/m",
                    "report_path": "/report",
                    "outcome": "succeeded",
                }
            )
            ledger.create_scout_draft(other, other_scout, candidate())
            ledger.create_triage_session(
                {"id": "prior", "scout_id": scout, "project": str(tmp_project), "model": "p/prior"}
            )
            ledger.record_triage_decisions(
                "prior",
                [
                    {
                        "task_id": task_id,
                        "decision": "drop",
                        "reason": "Earlier verdict",
                        "stale_files": None,
                        "decided_at": 1,
                    }
                    for task_id in (one, reported)
                ],
            )
            tasks_before = ledger.list_tasks()
            scout_before = ledger.get_scout(scout)

        fake_pi.write_script(
            {
                "sessions": {
                    "*-triage": [
                        {"text": triage_reply(two, one), "cost": 0.42},
                        {"text": triage_reply(one, two, decision="queue"), "cost": 0.19},
                    ]
                }
            }
        )
        result = run_draft_triage(scout, data_dir, "--json")
        assert result.exit_code == 0 and result.stderr == "", result.output
        summary = json.loads(result.stdout)
        assert summary == {
            "session_id": summary["session_id"],
            "outcome": "succeeded",
            "cost_usd": 0.42,
            "counts": {"queue": 0, "report": 2, "drop": 0},
        }
        with Ledger(data_dir / "helmraiser.db") as ledger:
            decisions = {row["task_id"]: row for row in ledger.triage_decisions()}
            for task_id in (one, two):
                assert decisions[task_id]["session_id"] == summary["session_id"]
                assert decisions[task_id]["reason"] == TRIAGE_REASON
                assert decisions[task_id]["decision"] == "report"
            assert decisions[reported]["session_id"] == "prior"

        human = run_draft_triage(scout, data_dir)
        assert human.exit_code == 0 and human.stderr == "", human.output
        calls = fake_pi.calls()
        assert len(calls) == 2
        for call in calls:
            assert {row["id"] for row in triage_prompt_drafts(call)} == {one, two}
        second_session = calls[1]["session_id"].removesuffix("-triage")
        assert (
            human.stdout
            == f"triage {second_session}: succeeded; cost=$0.19; queue=2 report=0 drop=0\n"
        )
        for hidden in (one, two, reported, other, manual, TRIAGE_REASON, "Earlier verdict"):
            assert hidden not in result.output and hidden not in human.output
        with Ledger(data_dir / "helmraiser.db") as ledger:
            assert ledger.list_tasks() == tasks_before
            assert ledger.get_scout(scout) == scout_before
            decisions = {row["task_id"]: row for row in ledger.triage_decisions()}
            assert decisions.keys() == {one, two, reported}
            for task_id in (one, two):
                assert decisions[task_id]["session_id"] == second_session
                assert decisions[task_id]["decision"] == "queue"
            assert decisions[reported]["session_id"] == "prior"
        assert not (data_dir / "status.json").exists()
        listing = runner.invoke(app, ["drafts", "list", "--data-dir", str(data_dir), "--json"])
        assert listing.exit_code == 0, listing.output
        rows = json.loads(listing.stdout)
        assert {row["task_id"] for row in rows} == {one, two, other, manual}
        assert all(not ({"decision", "reason", "triage"} & row.keys()) for row in rows)
        assert TRIAGE_REASON not in listing.output

    @pytest.mark.parametrize(
        "mode, message",
        [
            ("unknown", "unknown scout ID"),
            ("empty", "scout has no pending drafts"),
            ("upgrade", "ledger upgrade to version 14 pending: 1 run still running"),
            ("missing-review", "models not configured: review"),
            ("held", "review provider openai-codex is held"),
        ],
    )
    def test_manual_triage_refusal_or_skip_does_not_call_pi(
        self,
        tmp_project,
        tmp_path,
        fake_pi,
        cli_config,
        mode,
        message,
    ):
        data_dir = tmp_path / "data"
        if mode == "upgrade":
            from tests.ledger.test_db import make_v13_ledger

            data_dir.mkdir()
            make_v13_ledger(data_dir / "helmraiser.db", run_status="running")
        with Ledger(data_dir / "helmraiser.db") as ledger:
            task_id = seed_scouted_draft(ledger, tmp_project, head_commit(tmp_project))
            scout = ledger.get_scout_draft(task_id)["scout_id"]
            if mode == "unknown":
                scout = scout[:8]
            elif mode == "empty":
                ledger.set_task_status(task_id, "dropped")
            elif mode == "missing-review":
                del cli_config["profiles"]["review"]
            elif mode == "held":
                ledger.hold_provider("openai-codex", time.time() + 3600, TRIAGE_REASON)
            elif mode == "upgrade":
                assert not ledger.triage_available
        result = run_draft_triage(scout, data_dir, "--json")
        output = json.loads(result.stdout)
        if mode == "held":
            assert result.exit_code == 0, result.output
            assert result.stderr == f"triage skipped: {message}\n"
            assert output == {
                "session_id": None,
                "outcome": "skipped",
                "cost_usd": 0,
                "counts": {"queue": 0, "report": 0, "drop": 0},
            }
        else:
            assert result.exit_code == 2, result.output
            assert result.stderr == ""
            assert output["error"].startswith(message)
        assert fake_pi.calls() == []
        with Ledger(data_dir / "helmraiser.db") as ledger:
            if ledger.triage_available:
                assert triage_session_count(ledger) == 0
            assert ledger.triage_decisions() == []
        assert not (data_dir / "status.json").exists()

    def test_manual_triage_failure_shows_no_model_error(
        self,
        tmp_project,
        tmp_path,
        fake_pi,
        scout_srt_log,
        cli_config,
    ):
        data_dir = tmp_path / "data"
        with Ledger(data_dir / "helmraiser.db") as ledger:
            task_id = seed_scouted_draft(ledger, tmp_project, head_commit(tmp_project))
            scout = ledger.get_scout_draft(task_id)["scout_id"]
        fake_pi.write_script(
            {
                "sessions": {
                    "*-triage": {
                        "text": "Private model reply",
                        "stop_reason": "error",
                        "error_message": TRIAGE_REASON,
                        "cost": 0.42,
                    }
                }
            }
        )
        result = run_draft_triage(scout, data_dir, "--json")
        assert result.exit_code == 1, result.output
        summary = json.loads(result.stdout)
        assert summary == {
            "session_id": summary["session_id"],
            "outcome": "failed",
            "cost_usd": 0.42,
            "counts": {"queue": 0, "report": 0, "drop": 0},
        }
        assert all(
            hidden not in result.output
            for hidden in (task_id, TRIAGE_REASON, "Private model reply")
        )
        with Ledger(data_dir / "helmraiser.db") as ledger:
            assert ledger.get_triage_session(summary["session_id"])["error"] == TRIAGE_REASON
            assert ledger.get_task(task_id)["status"] == "draft"
            assert ledger.triage_decisions() == []

    def test_lists_human_and_json_with_project_filter(self, tmp_path: Path):
        data_dir = tmp_path / "data"
        ledger = Ledger(data_dir / "helmraiser.db")
        first, second = tmp_path / "p1", tmp_path / "p2"
        first.mkdir()
        second.mkdir()
        seed_draft(ledger, first, id="one", title="First", size="S")
        seed_draft(ledger, second, id="two", title="Second", size="L")

        result = runner.invoke(app, ["drafts", "--data-dir", str(data_dir), "--json"])
        rows = json.loads(result.output)
        assert result.exit_code == 0 and [row["id"] for row in rows] == ["one", "two"]
        assert all(isinstance(row["age"], int) and row["age"] >= 0 for row in rows)
        assert set(rows[0]) == {
            "lens",
            "task_id",
            "project",
            "path",
            "origin",
            "id",
            "title",
            "size",
            "source",
            "kind",
            "age",
            "intake_status",
            "intake_error",
            "intake_notes",
            "proposal",
            "preflight",
            "stale_files",
        }
        assert rows[0]["intake_status"] == "not_run" and rows[0]["preflight"] is None
        assert all(row["stale_files"] is None for row in rows)
        assert Path(rows[0]["path"]).is_absolute()
        assert rows[0]["origin"] is None
        assert rows[0]["task_id"] == f"{project_slug(first)}:one"

        human = runner.invoke(
            app,
            ["drafts", "--data-dir", str(data_dir), "--project", str(second)],
        )
        assert human.exit_code == 0 and "Second" in human.output and "First" not in human.output
        assert (
            "size=L" in human.output and "source=scout" in human.output and "age=" in human.output
        )
        assert "preflight: not run" in human.output
        assert "Changed since scout:" not in human.output

    def test_lists_reported_scout_and_manual_tasks_separately(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        data_dir = tmp_path / "data"
        ledger = Ledger(data_dir / "helmraiser.db")
        first, second = tmp_path / "p1", tmp_path / "p2"
        pending = seed_draft(ledger, first, id="pending")
        scout = seed_draft(ledger, first, id="scouted", title="Scouted issue")
        manual = seed_draft(ledger, second, id="manual", title="Manual issue")
        row = ledger.get_task(manual)
        path = Path(row["source_path"])
        text = row["snapshot"].replace("source: scout ", "source: owner ")
        path.write_text(text)
        ledger.upsert_task(parse_task(text, path, {}), text)

        def drafts(*args: str):
            result = runner.invoke(app, ["drafts", *args, "--data-dir", str(data_dir)])
            assert result.exit_code == 0, result.output
            return result.output

        scout_report = json.loads(drafts("report", scout, "--reason", "Low priority", "--json"))
        manual_report = json.loads(drafts("report", manual, "--reason", "Deferred", "--json"))
        for args in ((), ("list",), ("list", "--all")):
            assert [r["task_id"] for r in json.loads(drafts(*args, "--json"))] == [pending]
        # Compare filtered and unfiltered rows at the same draft age.
        now = time.time()
        monkeypatch.setattr("helmraiser.loop.scout_state.time", SimpleNamespace(time=lambda: now))
        reports = json.loads(drafts("list", "--reported", "--json"))
        assert [(r["task_id"], r["kind"], r["reason"], r["reported_at"]) for r in reports] == [
            (scout, "scout", "Low priority", scout_report["reported_at"]),
            (manual, "manual", "Deferred", manual_report["reported_at"]),
        ]
        assert (
            json.loads(drafts("list", "--reported", "--project", str(second), "--json"))
            == reports[1:]
        )
        human = drafts("list", "--reported", "--project", str(first))
        assert scout in human and "Scouted issue" in human and "Low priority" in human
        assert scout_report["reported_at"] in human
        assert "Manual issue" not in human
        assert all(row["stale_files"] is None for row in reports)
        assert "Changed since scout:" not in human

    def test_lists_changed_scout_files_before_and_after_report(
        self, tmp_project: Path, tmp_path: Path
    ):
        data_dir = tmp_path / "data"
        with Ledger(data_dir / "helmraiser.db") as ledger:
            task_id = seed_scouted_draft(
                ledger,
                tmp_project,
                head_commit(tmp_project),
                evidence=["README.md:1"],
                files=["README.md"],
            )

        def drafts(*args: str) -> str:
            result = runner.invoke(app, ["drafts", *args, "--data-dir", str(data_dir)])
            assert result.exit_code == 0, result.output
            return result.output

        (row,) = json.loads(drafts("list", "--json"))
        assert row["task_id"] == task_id and row["stale_files"] == []
        assert "Changed since scout:" not in drafts("list")

        (tmp_project / "README.md").write_text("# Changed\n")
        _commit_paths(tmp_project, "README.md")
        for args in (("list",), ("list", "--reported")):
            if "--reported" in args:
                drafts("report", task_id, "--reason", "Later")
            (row,) = json.loads(drafts(*args, "--json"))
            assert row["task_id"] == task_id and row["stale_files"] == ["README.md"]
            heading, changed = drafts(*args).splitlines()
            assert "Tighten parser validation" in heading
            assert changed == "  Changed since scout: README.md"

    def test_lists_draft_with_unavailable_scout_commit(self, tmp_project: Path, tmp_path: Path):
        data_dir = tmp_path / "data"
        with Ledger(data_dir / "helmraiser.db") as ledger:
            task_id = seed_scouted_draft(ledger, tmp_project, "1" * 40)

        args = ["drafts", "list", "--data-dir", str(data_dir)]
        result = runner.invoke(app, [*args, "--json"])
        assert result.exit_code == 0, result.output
        (row,) = json.loads(result.output)
        assert row["task_id"] == task_id and row["stale_files"] is None
        human = runner.invoke(app, args)
        assert human.exit_code == 0, human.output
        assert "Tighten parser validation" in human.output
        assert "Changed since scout:" not in human.output

    def test_lists_proposals_preflight_summaries_and_intake_failures(self, tmp_path: Path):
        data_dir = tmp_path / "data"
        repo = tmp_path / "repo"
        repo.mkdir()
        ledger = Ledger(data_dir / "helmraiser.db")
        ledger.create_scout(
            {"id": "scout", "project": str(repo), "model": "p/m", "report_path": "/r"}
        )
        summaries = ["green", "expected red", "sandbox(2)", "fail(1)"]
        task_ids = []
        for n, summary in enumerate(summaries):
            task_id = seed_draft(ledger, repo, id=f"draft-{n}", title=f"Draft {n}")
            task_ids.append(task_id)
            ledger.create_scout_draft(task_id, "scout", candidate(id=f"draft-{n}"))
            proposal = {"verify": [{"name": "tests", "run": "pytest", "timeout": 30}]}
            ledger.set_scout_draft_intake(task_id, status="proposed", proposal=proposal, error=None)
            ledger.set_scout_draft_preflight(
                task_id,
                {
                    "summary": summary,
                    "error": None,
                    "steps": [
                        {
                            "name": "tests",
                            "exit_code": 0,
                            "seconds": 0.1,
                            "class": "green",
                            "hint": None,
                            "tail": "ok",
                        }
                    ],
                },
            )
        failed_id = seed_draft(ledger, repo, id="failed", title="Failed intake")
        ledger.create_scout_draft(failed_id, "scout", candidate(id="failed"))
        ledger.set_scout_draft_intake(
            failed_id, status="intake_failed", proposal=None, error="invalid acceptance"
        )

        json_result = runner.invoke(app, ["drafts", "--data-dir", str(data_dir), "--json"])
        rows = {row["id"]: row for row in json.loads(json_result.output)}
        assert rows["draft-0"]["proposal"]["verify"][0]["timeout"] == 30
        assert rows["draft-0"]["preflight"]["steps"][0]["tail"] == "ok"
        assert "output" not in rows["draft-0"]["preflight"]["steps"][0]
        assert rows["failed"]["intake_error"] == "invalid acceptance"

        human = runner.invoke(app, ["drafts", "--data-dir", str(data_dir)])
        for summary in summaries:
            assert f"preflight: {summary}" in human.output
        assert "intake: intake_failed (invalid acceptance) preflight: not run" in human.output

    def test_drop_by_full_and_bare_id_preserves_file_and_body(self, tmp_path: Path):
        data_dir = tmp_path / "data"
        repo = tmp_path / "repo"
        repo.mkdir()
        ledger = Ledger(data_dir / "helmraiser.db")
        task_id = seed_draft(ledger, repo, id="drop-me", title="Drop me", size="M")
        path = repo / ".helmraiser/tasks/drop-me.md"
        before_body = parse_task(path.read_text(), path, {}).body

        result = runner.invoke(
            app,
            [
                "drafts",
                "drop",
                task_id,
                "--reason",
                "Already handled elsewhere",
                "--json",
                "--data-dir",
                str(data_dir),
            ],
        )

        assert result.exit_code == 0, result.output
        assert path.exists()
        assert json.loads(result.output)["class"] is None
        assert "drop_class" not in parse_frontmatter(path.read_text())["frontmatter"]
        updated = parse_task(path.read_text(), path, {})
        assert updated.status == "dropped" and updated.body == before_body
        assert updated.extra["source"].startswith("scout ") and updated.extra["size"] == "M"
        row = ledger.get_task(task_id)
        assert row is not None and row["status"] == "dropped"
        assert "Already handled elsewhere" in row["snapshot"]
        assert "drop_class" not in parse_frontmatter(row["snapshot"])["frontmatter"]

        other = seed_draft(ledger, repo, id="bare", title="Bare")
        bare = runner.invoke(
            app,
            [
                "drafts",
                "drop",
                "bare",
                "--reason",
                "Not useful",
                "--data-dir",
                str(data_dir),
            ],
        )
        assert bare.exit_code == 0 and ledger.get_task(other)["status"] == "dropped"
        assert "[class=unclassified]" in bare.output

    @pytest.mark.parametrize("drop_class", ["wrong", None])
    def test_manual_drop_replaces_auto_closure_decision(self, tmp_path, monkeypatch, drop_class):
        data_dir = tmp_path / "data"
        now = REPORTED_SWEEP_NOW
        monkeypatch.setattr(scout_loop, "time", SimpleNamespace(time=lambda: now + 1))
        with Ledger(data_dir / "helmraiser.db") as ledger:
            task_id = seed_draft(ledger, tmp_path / "repo", id="old")
            report_draft(ledger, task_id, "Later", now=0)
            (result,) = close_stale_reported(ledger, {}, now=now)
            assert result["action"] == "closed"
            closed = ledger.get_task(task_id)
            assert owner_decision(closed) == {
                "decision": "report",
                "drop_class": None,
                "reason": "Later",
                "decided_at": 0.0,
            }

            # Reopen the draft as intake --propose can, retaining the closure metadata.
            path = Path(closed["source_path"])
            reopened = closed["snapshot"].replace("\nstatus: dropped\n", "\nstatus: draft\n", 1)
            path.write_text(reopened)
            ledger.upsert_task(parse_task(reopened, path, {}), reopened)
            inherited = parse_frontmatter(reopened)["frontmatter"]
            assert inherited["closed_by"] == "helmraiser"
            assert inherited["drop_class"] == "unwanted"

            args = [
                "drafts",
                "drop",
                task_id,
                "--reason",
                "Wrong premise",
                "--data-dir",
                str(data_dir),
                "--json",
            ]
            if drop_class is not None:
                args.extend(["--class", drop_class])
            dropped = runner.invoke(app, args)
            assert dropped.exit_code == 0, dropped.output
            assert json.loads(dropped.stdout)["class"] == drop_class
            row = ledger.get_task(task_id)
            assert owner_decision(row) == {
                "decision": "drop",
                "drop_class": drop_class,
                "reason": "Wrong premise",
                "decided_at": now + 1,
            }
            assert row["status"] == "dropped" and row["snapshot"] == path.read_text()
            meta = parse_frontmatter(row["snapshot"])["frontmatter"]
            assert "closed_by" not in meta
            assert meta["report_reason"] == "Later"
            if drop_class is None:
                assert "drop_class" not in meta
            else:
                assert meta["drop_class"] == drop_class

    @pytest.mark.parametrize("classification", ["wrong", "unwanted", "duplicate", "unusable"])
    @pytest.mark.parametrize("as_json", [True, False])
    def test_drop_class(self, tmp_path: Path, classification: str, as_json: bool):
        repo = tmp_path / "repo"
        repo.mkdir()
        data = tmp_path / "data"
        ledger = Ledger(data / "helmraiser.db")
        task_id = seed_draft(ledger, repo, id="classified")
        path = repo / ".helmraiser/tasks/classified.md"
        body = parse_frontmatter(path.read_text())["body"]
        result = runner.invoke(
            app,
            [
                "drafts",
                "drop",
                task_id,
                "--reason",
                "Owner reason",
                "--class",
                classification,
                "--data-dir",
                str(data),
                *(["--json"] if as_json else []),
            ],
        )
        assert result.exit_code == 0, result.output
        for text in (path.read_text(), ledger.get_task(task_id)["snapshot"]):
            parsed = parse_frontmatter(text)
            assert parsed["frontmatter"]["drop_class"] == classification
            assert parsed["frontmatter"]["drop_reason"] == "Owner reason"
            assert parsed["frontmatter"]["status"] == "dropped"
            assert parsed["body"] == body
        if as_json:
            assert json.loads(result.output)["class"] == classification
        else:
            assert f"[class={classification}]" in result.output

    @pytest.mark.parametrize("classification", ["invalid", ""])
    def test_invalid_class_leaves_draft_unchanged(self, tmp_path: Path, classification: str):
        repo = tmp_path / "repo"
        repo.mkdir()
        data = tmp_path / "data"
        ledger = Ledger(data / "helmraiser.db")
        task_id = seed_draft(ledger, repo, id="invalid")
        path = repo / ".helmraiser/tasks/invalid.md"
        before = path.read_bytes()
        row = ledger.get_task(task_id)
        result = runner.invoke(
            app,
            [
                "drafts",
                "drop",
                task_id,
                "--reason",
                "reason",
                "--class",
                classification,
                "--data-dir",
                str(data),
            ],
        )
        assert result.exit_code == 2
        for value in ("wrong", "unwanted", "duplicate", "unusable"):
            assert value in result.output
        with pytest.raises(ScoutError, match="drop class"):
            drop_draft(ledger, row, "reason", drop_class=classification)
        missing = runner.invoke(
            app,
            [
                "drafts",
                "drop",
                task_id,
                "--class",
                "wrong",
                "--data-dir",
                str(data),
            ],
        )
        assert missing.exit_code == 2
        assert path.read_bytes() == before
        assert ledger.get_task(task_id) == row

    def test_drop_rejects_blank_unknown_ambiguous_and_non_draft(self, tmp_path: Path):
        data_dir = tmp_path / "data"
        ledger = Ledger(data_dir / "helmraiser.db")
        p1, p2 = tmp_path / "p1", tmp_path / "p2"
        p1.mkdir()
        p2.mkdir()
        full = seed_draft(ledger, p1, id="same", title="One")
        seed_draft(ledger, p2, id="same", title="Two")
        seed_draft(ledger, p1, id="landed", title="Landed")
        ledger.set_task_status(f"{str(p1).replace('/', '-')}:landed", "landed")

        def drop(task: str, reason: str = "reason"):
            return runner.invoke(
                app,
                [
                    "drafts",
                    "drop",
                    task,
                    "--reason",
                    reason,
                    "--data-dir",
                    str(data_dir),
                ],
            )

        assert "ambiguous" in drop("same").output
        assert "unknown" in drop("missing").output
        assert "not a draft" in drop("landed").output
        assert "must not be blank" in drop(full, "   ").output

    @pytest.mark.parametrize("full_id", [True, False])
    def test_report_preserves_draft(self, tmp_path: Path, full_id: bool):
        data_dir = tmp_path / "data"
        ledger = Ledger(data_dir / "helmraiser.db")
        task_id = seed_draft(ledger, tmp_path, id="keep", size="M")
        path = tmp_path / ".helmraiser/tasks/keep.md"
        before = parse_frontmatter(path.read_text())
        body = "\n\n" + before["body"] + "\n\r\n"
        path.write_bytes((serialize_frontmatter(before["frontmatter"], "") + body).encode())
        _, _, original_body = path.read_bytes().split(b"---\n", 2)
        result = runner.invoke(
            app,
            [
                "drafts",
                "report",
                task_id if full_id else "keep",
                "--reason",
                "  Not now  ",
                "--data-dir",
                str(data_dir),
                *(["--json"] if full_id else []),
            ],
        )
        assert result.exit_code == 0, result.output
        row = ledger.get_task(task_id)
        assert row["status"] == "reported"
        assert row["snapshot"].encode() == path.read_bytes()
        assert path.read_bytes().split(b"---\n", 2)[2] == original_body
        after = parse_frontmatter(row["snapshot"])["frontmatter"]
        assert datetime.fromisoformat(after["reported_at"]).tzinfo == UTC
        assert after == {
            **before["frontmatter"],
            "status": "reported",
            "report_reason": "Not now",
            "reported_at": after["reported_at"],
        }
        if full_id:
            assert json.loads(result.output) == {
                "task_id": task_id,
                "status": "reported",
                "reason": "Not now",
                "reported_at": after["reported_at"],
            }
        else:
            assert f"reported {task_id}: Not now" in result.output

    def test_close_stale_reported_uses_strict_cutoff_and_preserves_report(self, tmp_path: Path):
        ledger = Ledger(tmp_path / "data" / "helmraiser.db")
        project = tmp_path / "project"
        now = REPORTED_SWEEP_NOW
        config = {"routing": {"scout": {"reported_close_days": 7}}}
        cutoff = now - 7 * 86_400
        stale = seed_draft(ledger, project, id="stale", title="Report to keep")
        path = Path(ledger.get_task(stale)["source_path"])
        path.write_bytes(path.read_bytes() + b"\n\r\n")
        report = report_draft(ledger, stale, "Not now", now=cutoff - 1)
        for slug, reported_at in (
            ("boundary", cutoff),
            ("recent", cutoff + 1),
            ("future", now + 1),
            ("promoted", cutoff - 1),
        ):
            task_id = seed_draft(ledger, project, id=slug)
            report_draft(ledger, task_id, "Not now", now=reported_at)
            if slug == "promoted":
                promote_draft(ledger, task_id, now=now)
        seed_task_file(ledger, project, None, "no-timestamp", status="reported")
        seed_task_file(
            ledger,
            project,
            None,
            "bad-timestamp",
            status="reported",
            metadata="reported_at: soon\n",
        )
        seed_task_file(
            ledger,
            project,
            None,
            "numeric-timestamp",
            status="reported",
            metadata="reported_at: 1\n",
        )
        before = ledger.list_tasks()
        files = {Path(row["source_path"]): Path(row["source_path"]).read_bytes() for row in before}
        entry = {"task_id": stale, "title": "Report to keep", "reported_at": report["reported_at"]}

        assert close_stale_reported(ledger, config, project=project, now=now, dry_run=True) == [
            {**entry, "action": "would_close"}
        ]
        assert ledger.list_tasks() == before
        assert all(file.read_bytes() == text for file, text in files.items())

        assert close_stale_reported(ledger, config, project=str(project), now=now) == [
            {**entry, "action": "closed"}
        ]
        closed = ledger.get_task(stale)
        assert closed["status"] == "dropped"
        assert path.read_bytes() == closed["snapshot"].encode()
        assert path.read_bytes().split(b"---\n", 2)[2] == files[path].split(b"---\n", 2)[2]
        assert parse_frontmatter(closed["snapshot"])["frontmatter"] == {
            **parse_frontmatter(files[path].decode())["frontmatter"],
            "status": "dropped",
            "report_reason": "Not now",
            "reported_at": report["reported_at"],
            "drop_class": "unwanted",
            "drop_reason": "reported 2026-01-02 and not promoted within 7 days",
            "dropped_at": "2026-01-10T00:00:00+00:00",
            "closed_by": "helmraiser",
        }
        assert all(
            ledger.get_task(row["task_id"]) == row for row in before if row["task_id"] != stale
        )
        assert all(file.read_bytes() == text for file, text in files.items() if file != path)
        assert close_stale_reported(ledger, config, now=now) == []

    @pytest.mark.parametrize(
        "stored, expected",
        [
            ("2025-12-01", "2025-12-01"),
            ("2025-12-01 23:50:00 -05:00", "2025-12-01T23:50:00-05:00"),
            ("'2025-12-01T23:50'", "2025-12-01T23:50"),
        ],
    )
    def test_close_stale_reported_accepts_iso_and_yaml_timestamps(self, tmp_path, stored, expected):
        ledger = Ledger(tmp_path / "data" / "helmraiser.db")
        task_id = seed_task_file(
            ledger, tmp_path, None, status="reported", metadata=f"reported_at: {stored}\n"
        )
        assert close_stale_reported(ledger, {}, now=REPORTED_SWEEP_NOW) == [
            {
                "task_id": task_id,
                "title": "Task draft-id",
                "reported_at": expected,
                "action": "closed",
            }
        ]
        meta = parse_frontmatter(ledger.get_task(task_id)["snapshot"])["frontmatter"]
        assert meta["drop_reason"] == "reported 2025-12-01 and not promoted within 30 days"

    @pytest.mark.parametrize("edit", ["body", "unknown-project-user"])
    def test_close_stale_reported_continues_after_file_mismatch(self, tmp_path: Path, edit: str):
        ledger = Ledger(tmp_path / "data" / "helmraiser.db")
        mismatch = seed_draft(ledger, tmp_path, id="edited", title="Edited report")
        valid = seed_draft(ledger, tmp_path, id="untouched", title="Untouched report")
        for task_id in (mismatch, valid):
            report_draft(ledger, task_id, "Later", now=0)
        before = ledger.get_task(mismatch)
        path = Path(before["source_path"])
        original = path.read_bytes()
        if edit == "body":
            edited = original + b"\nEdited after reporting.\n"
        else:
            edited = re.sub(
                rb"(?m)^project:.*$", b"project: ~helmraiser-no-such-user-6cb/repo", original
            )
        assert edited != original
        path.write_bytes(edited)

        assert close_stale_reported(ledger, {}, now=REPORTED_SWEEP_NOW) == [
            {
                "task_id": mismatch,
                "title": "Edited report",
                "reported_at": "1970-01-01T00:00:00+00:00",
                "action": "error",
                "error": f"draft file does not match ledger snapshot for {mismatch}",
            },
            {
                "task_id": valid,
                "title": "Untouched report",
                "reported_at": "1970-01-01T00:00:00+00:00",
                "action": "closed",
            },
        ]
        assert path.read_bytes() == edited
        assert ledger.get_task(mismatch) == before
        assert ledger.get_task(valid)["status"] == "dropped"

    def test_close_stale_reported_preserves_promotion_during_preparation(
        self, tmp_path, monkeypatch
    ):
        db_path = tmp_path / "data" / "helmraiser.db"
        with Ledger(db_path) as sweeper, Ledger(db_path) as owner:
            task_id = seed_draft(owner, tmp_path, id="old")
            report_draft(owner, task_id, "Later", now=0)
            validate_task = scout_loop.validate_task
            promotions = []

            def promote_while_validating(spec):
                if spec.status == "dropped":
                    promote_draft(owner, task_id, now=REPORTED_SWEEP_NOW)
                    promotions.append(owner.get_task(task_id))
                return validate_task(spec)

            monkeypatch.setattr(scout_loop, "validate_task", promote_while_validating)
            (result,) = close_stale_reported(sweeper, {}, now=REPORTED_SWEEP_NOW)
            assert result["task_id"] == task_id
            assert result["action"] == "error"
            assert result["error"] == f"reported task changed since selection: {task_id}"
            (promoted,) = promotions
            assert owner.get_task(task_id) == promoted
            assert promoted["status"] == "draft"
            assert Path(promoted["source_path"]).read_bytes() == promoted["snapshot"].encode()

    def test_close_stale_reported_does_not_write_while_promotion_commits(
        self, tmp_path, monkeypatch
    ):
        db_path = tmp_path / "data" / "helmraiser.db"
        with Ledger(db_path) as sweeper, Ledger(db_path) as owner:
            task_id = seed_draft(owner, tmp_path, id="old")
            report_draft(owner, task_id, "Later", now=0)
            write_bytes = Path.write_bytes
            sweeps = []

            def sweep_before_writing_promotion(path, data):
                if b"status: draft\n" in data:
                    sweeps.extend(close_stale_reported(sweeper, {}, now=REPORTED_SWEEP_NOW))
                return write_bytes(path, data)

            monkeypatch.setattr(Path, "write_bytes", sweep_before_writing_promotion)
            promote_draft(owner, task_id, now=REPORTED_SWEEP_NOW)
            (result,) = sweeps
            assert result["task_id"] == task_id
            assert result["action"] == "error"
            assert result["error"] == f"draft transition is already in progress for {task_id}"
            promoted = owner.get_task(task_id)
            assert promoted["status"] == "draft"
            assert Path(promoted["source_path"]).read_bytes() == promoted["snapshot"].encode()

    def test_report_rejects_wrong_task_and_blank_reason(self, tmp_path: Path):
        data_dir = tmp_path / "data"
        ledger = Ledger(data_dir / "helmraiser.db")
        full = seed_draft(ledger, tmp_path / "p1", id="same")
        other = seed_draft(ledger, tmp_path / "p2", id="same")
        ledger.set_task_status(other, "dropped")
        rows = ledger.list_tasks()
        files = {Path(row["source_path"]): Path(row["source_path"]).read_bytes() for row in rows}

        for task, reason, error in (
            ("same", "because", "ambiguous task id"),
            ("missing", "because", "unknown task"),
            (other, "because", "not a draft"),
            (full, "   ", "report reason must not be blank"),
        ):
            result = runner.invoke(
                app, ["drafts", "report", task, "--reason", reason, "--data-dir", str(data_dir)]
            )
            assert result.exit_code == 2 and error in result.output
        assert ledger.list_tasks() == rows
        assert all(path.read_bytes() == text for path, text in files.items())
        assert not (data_dir / "status.json").exists()

    @pytest.mark.parametrize(
        ("change", "error"),
        [
            (None, "draft file not found"),
            ("---\n[invalid: yaml\n---\n", "invalid YAML"),
            ("status: dropped", "status does not match"),
            ("id: another", "identity does not match"),
            ("title: ''", "title is required"),
        ],
    )
    def test_report_refuses_missing_invalid_or_stale_file(self, tmp_path: Path, change, error):
        data_dir = tmp_path / "data"
        ledger = Ledger(data_dir / "helmraiser.db")
        task_id = seed_draft(ledger, tmp_path, id="keep")
        row = ledger.get_task(task_id)
        path = Path(row["source_path"])
        if change is None:
            path.unlink()
            text = None
        else:
            key = change.split(":")[0]
            text = (
                re.sub(rf"^{key}:.*$", change, row["snapshot"], flags=re.M)
                if not change.startswith("---")
                else change
            )
            path.write_text(text)
        result = runner.invoke(
            app, ["drafts", "report", task_id, "--reason", "Later", "--data-dir", str(data_dir)]
        )
        assert result.exit_code == 2 and error in result.output
        assert ledger.get_task(task_id) == row
        assert (path.read_text() if path.exists() else None) == text

    @pytest.mark.parametrize("edited", [False, True])
    def test_report_after_queue_remove_requires_unchanged_snapshot(
        self, tmp_project: Path, tmp_path: Path, edited: bool
    ):
        data_dir = tmp_path / "data"
        ledger = Ledger(data_dir / "helmraiser.db")
        task_id = seed_draft(ledger, tmp_project, id="keep")
        row = ledger.get_task(task_id)
        path = Path(row["source_path"])
        parsed = parse_frontmatter(row["snapshot"])
        parsed["frontmatter"].update(status="queued", policy="review", verify=["pytest"])
        snapshot = serialize_frontmatter(parsed["frontmatter"], parsed["body"]) + "\n"
        path.write_text(snapshot)
        ledger.upsert_task(parse_task(snapshot, path, {}), snapshot)

        removed = runner.invoke(app, ["queue", "remove", task_id, "--data-dir", str(data_dir)])
        assert removed.exit_code == 0, removed.output
        row = ledger.get_task(task_id)
        assert row["status"] == "draft" and row["snapshot"] == path.read_text() == snapshot
        if edited:
            path.write_text(snapshot + "Edited after queue remove.\n")
        before = path.read_text()
        result = runner.invoke(
            app, ["drafts", "report", task_id, "--reason", "Later", "--data-dir", str(data_dir)]
        )
        if edited:
            assert result.exit_code == 2 and "status does not match" in result.output
            assert ledger.get_task(task_id) == row and path.read_text() == before
        else:
            assert result.exit_code == 0, result.output
            updated = ledger.get_task(task_id)
            assert updated["status"] == "reported" and updated["snapshot"] == path.read_text()
            report = parse_frontmatter(updated["snapshot"])
            assert report["frontmatter"]["status"] == "reported"
            assert (
                report["frontmatter"]["verify"] == ["pytest"] and report["body"] == parsed["body"]
            )

    @pytest.mark.parametrize("edited", [False, True])
    def test_report_restores_only_its_own_write_on_ledger_refusal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edited: bool
    ):
        data_dir = tmp_path / "data"
        ledger = Ledger(data_dir / "helmraiser.db")
        task_id = seed_draft(ledger, tmp_path, id="keep")
        row = ledger.get_task(task_id)
        path = Path(row["source_path"])

        def refuse(_ledger, _spec, snapshot):
            assert path.read_text() == snapshot
            if edited:
                path.write_text("Edited while reporting")
            raise TaskActive("Task has an active run")

        monkeypatch.setattr(Ledger, "upsert_task", refuse)
        result = runner.invoke(
            app, ["drafts", "report", task_id, "--reason", "Later", "--data-dir", str(data_dir)]
        )
        assert result.exit_code == 2 and "Task has an active run" in result.output
        assert path.read_text() == ("Edited while reporting" if edited else row["snapshot"])
        assert ledger.get_task(task_id) == row

    def test_report_then_promote_preserves_acceptance_and_report_metadata(self, tmp_path: Path):
        data_dir = tmp_path / "data"
        ledger = Ledger(data_dir / "helmraiser.db")
        task_id = seed_draft(ledger, tmp_path, id="keep")
        row = ledger.get_task(task_id)
        path = Path(row["source_path"])
        parsed = parse_frontmatter(row["snapshot"])
        frontmatter = parsed["frontmatter"]
        frontmatter["verify"] = [{"name": "tests", "run": "pytest", "timeout": 30}]
        frontmatter["evidence"] = [{"name": "notes", "run": "echo ok", "criteria": "says ok"}]
        text = serialize_frontmatter(frontmatter, parsed["body"]) + "\n"
        path.write_text(text)
        ledger.upsert_task(parse_task(text, path, {}), text)

        def drafts(*args: str):
            return runner.invoke(app, ["drafts", *args, "--data-dir", str(data_dir), "--json"])

        def refuses_promotion():
            before = ledger.get_task(task_id)
            result = drafts("promote", task_id)
            assert result.exit_code == 2 and "task is not reported" in result.output
            assert ledger.get_task(task_id) == before
            assert path.read_text() == before["snapshot"]

        refuses_promotion()
        report = drafts("report", task_id, "--reason", "Already tracked")
        assert report.exit_code == 0, report.output
        reported = json.loads(report.output)
        assert json.loads(drafts("list").output) == []
        promote = drafts("promote", "keep")
        assert promote.exit_code == 0, promote.output
        promoted = json.loads(promote.output)
        assert promoted == {
            "task_id": task_id,
            "status": "draft",
            "promoted_at": promoted["promoted_at"],
            "stale_files": None,
        }
        assert datetime.fromisoformat(promoted["promoted_at"]).tzinfo == UTC
        row = ledger.get_task(task_id)
        assert row["status"] == "draft" and row["queued_at"] is None
        assert row["snapshot"] == path.read_text()
        after = parse_frontmatter(row["snapshot"])
        assert after["body"] == parsed["body"]
        assert after["frontmatter"] == {
            **frontmatter,
            "report_reason": "Already tracked",
            "reported_at": reported["reported_at"],
            "promoted_at": promoted["promoted_at"],
        }
        assert [row["task_id"] for row in json.loads(drafts("list").output)] == [task_id]
        refuses_promotion()

    @pytest.mark.parametrize("as_json", [False, True])
    def test_promote_shows_changed_scout_files(
        self, tmp_project: Path, tmp_path: Path, as_json: bool
    ):
        data_dir = tmp_path / "data"
        with Ledger(data_dir / "helmraiser.db") as ledger:
            task_id = seed_scouted_draft(
                ledger,
                tmp_project,
                head_commit(tmp_project),
                id="keep",
                evidence=["README.md:1"],
                files=["README.md"],
            )
            args = ["--data-dir", str(data_dir)]
            report = runner.invoke(app, ["drafts", "report", task_id, "--reason", "Later", *args])
            assert report.exit_code == 0, report.output

            (tmp_project / "README.md").write_text("# Changed\n")
            _commit_paths(tmp_project, "README.md")
            flags = ["--json"] if as_json else []
            result = runner.invoke(app, ["drafts", "promote", "keep", *args, *flags])
            assert result.exit_code == 0, result.output
            if as_json:
                payload = json.loads(result.output)
                assert payload["task_id"] == task_id and payload["stale_files"] == ["README.md"]
            else:
                assert result.output.splitlines() == [
                    f"promoted {task_id}",
                    "  Changed since scout: README.md",
                ]
            row = ledger.get_task(task_id)
            assert row["status"] == "draft" and row["queued_at"] is None

    def test_drop_reason_is_in_next_prompt_and_duplicate_cannot_return(
        self,
        tmp_project: Path,
        tmp_path: Path,
        fake_pi: FakePi,
        scout_srt_log: Path,
        cli_config: dict,
    ):
        data_dir = tmp_path / "data"
        original = candidate(id="remember", title="Remember this")
        fake_pi.write_script({"sessions": {"*-scout": {"text": json.dumps([original])}}})
        first = run_scout(tmp_project, data_dir, "--force")
        first_payload = json.loads(first.output)
        task_id = first_payload["written_task_ids"][0]
        dropped = runner.invoke(
            app,
            [
                "drafts",
                "drop",
                task_id,
                "--reason",
                "Already handled elsewhere",
                "--class",
                "duplicate",
                "--data-dir",
                str(data_dir),
            ],
        )
        assert dropped.exit_code == 0
        fake_pi.write_script(
            {
                "sessions": {
                    "*-scout": {
                        "text": json.dumps(
                            [
                                original,
                                candidate(id="renamed", title="  REMEMBER   THIS "),
                                candidate(id="fresh", title="Fresh task"),
                            ]
                        )
                    }
                }
            }
        )

        second = run_scout(tmp_project, data_dir, "--force")

        second_payload = json.loads(second.output)
        assert second_payload["written_task_ids"] == [f"{str(tmp_project).replace('/', '-')}:fresh"]
        scout_call = [call for call in fake_pi.calls() if call["session_id"].endswith("-scout")][-1]
        prompt_path = Path(scout_call["argv"][-1].removeprefix("@"))
        prompt = prompt_path.read_text()
        assert "Remember this" in prompt and "Already handled elsewhere" in prompt
        assert (
            json.loads(prompt.split("Scout inputs:\n", 1)[1])["dropped_drafts"][0]["class"]
            == "duplicate"
        )

    def test_report_and_promote_update_pending_status(self, tmp_path: Path):
        data_dir = tmp_path / "data"
        ledger = Ledger(data_dir / "helmraiser.db")
        task_id = seed_draft(ledger, tmp_path, id="keep")
        status_path = data_dir / "status.json"

        def run(*args: str):
            result = runner.invoke(app, [*args, "--data-dir", str(data_dir)])
            assert result.exit_code == 0, result.output
            return result.output

        assert json.loads(run("status", "--json"))["drafts"] == {str(tmp_path): 1}
        run("drafts", "report", task_id, "--reason", "Not now")
        assert json.loads(status_path.read_text())["drafts"] == {}
        status = json.loads(run("status", "--json"))
        assert status["drafts"] == {}
        assert "reported" not in status["queue"]
        assert f"promoted {task_id}" in run("drafts", "promote", task_id)
        assert json.loads(status_path.read_text())["drafts"] == {str(tmp_path): 1}

    @pytest.mark.parametrize("auto_closed", [False, True])
    def test_reported_draft_still_blocks_duplicate_scout_candidates(
        self,
        auto_closed: bool,
        tmp_project: Path,
        tmp_path: Path,
        fake_pi: FakePi,
        scout_srt_log: Path,
        cli_config: dict,
    ):
        data_dir = tmp_path / "data"
        ledger = Ledger(data_dir / "helmraiser.db")
        task_id = seed_draft(ledger, tmp_project, id="remember", title="Remember this")
        report = runner.invoke(
            app, ["drafts", "report", task_id, "--reason", "Later", "--data-dir", str(data_dir)]
        )
        assert report.exit_code == 0, report.output
        if auto_closed:
            reported_at = parse_frontmatter(ledger.get_task(task_id)["snapshot"])["frontmatter"][
                "reported_at"
            ]
            after_cutoff = datetime.fromisoformat(reported_at).timestamp() + 31 * 86_400
            assert [
                entry["action"] for entry in close_stale_reported(ledger, {}, now=after_cutoff)
            ] == ["closed"]
        before = ledger.get_task(task_id)
        items = [
            candidate(id="remember", title="Reworded issue"),
            candidate(id="renamed", title="  REMEMBER   THIS "),
            candidate(id="fresh", title="Fresh task"),
        ]
        fake_pi.write_script({"sessions": {"*-scout": {"text": json.dumps(items)}}})
        scout = run_scout(tmp_project, data_dir, "--force")
        assert scout.exit_code == 0, scout.output
        payload = json.loads(scout.output)
        assert payload["skipped_duplicates"] == [
            "remember: duplicate id or title",
            "renamed: duplicate id or title",
        ]
        assert payload["written_task_ids"] == [f"{project_slug(tmp_project)}:fresh"]
        assert (tmp_project / ".helmraiser/tasks/fresh.md").is_file()
        assert ledger.get_task(task_id) == before
        assert before["status"] == ("dropped" if auto_closed else "reported")
        assert Path(before["source_path"]).read_text() == before["snapshot"]


class _FakeLedger:
    def scout_lens_override(self, lens):
        return {}

    def __init__(
        self,
        drafts: int,
        *,
        queued: int = 0,
        paused: bool = False,
        runs: list[dict[str, object]] | None = None,
        scouts: list[dict[str, object]] | None = None,
    ) -> None:
        self.drafts = drafts
        self.queued = queued
        self.paused = paused
        self.runs = runs or []
        self.scouts = scouts or []

    def is_paused(self) -> dict[str, object] | None:
        return {"reason": "maintenance"} if self.paused else None

    def list_tasks(
        self, status: str | None = None, project: str | None = None
    ) -> list[dict[str, str]]:
        count = self.drafts if status == "draft" else self.queued if status == "queued" else 0
        return [{"task_id": str(index)} for index in range(count)]

    def get_scout_draft(self, task_id: str) -> None:
        return None

    def list_runs(self, project: str | None = None) -> list[dict[str, object]]:
        return self.runs

    def list_scouts(self, project: str | None = None) -> list[dict[str, object]]:
        return self.scouts

    def provider_holds(self, now: float, *, prune_expired: bool = True) -> dict:
        return {}


def _gate_config(repo: Path) -> dict[str, object]:
    return {
        "routing": {
            "scout": {
                "enabled": True,
                "focus_projects": [str(repo)],
                "paused_projects": [],
                "model": "openai-codex/gpt-6.1-sol:high",
                "max_pending_drafts": 3,
            }
        },
        "subscriptions": {"openai-codex": {}},
    }


class TestScoutSupervisorGateHeadroomAndDrafts:
    @pytest.fixture(autouse=True)
    def _no_live_usage(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from helmraiser.loop import spend

        monkeypatch.setattr(spend, "live_for", lambda *a, **k: {})
        monkeypatch.setattr(spend, "usage", lambda *a, **k: {})

    def _headroom(self, monkeypatch: pytest.MonkeyPatch, has: bool) -> None:
        from helmraiser.loop import scout_state

        monkeypatch.setattr(
            scout_state,
            "calculate_headroom",
            lambda usage, config, now: {"openai-codex": {"has_headroom": has}},
        )

    def test_disabled_paused_nonfocus_and_queue_pause_refuse(
        self, tmp_project: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from helmraiser.loop.scout import ScoutError, scout_gate

        self._headroom(monkeypatch, True)
        config = _gate_config(tmp_project)
        config["routing"]["scout"]["enabled"] = False
        with pytest.raises(ScoutError, match="enabled is false"):
            scout_gate(tmp_project, _FakeLedger(0), config, 0.0)
        config["routing"]["scout"]["enabled"] = True
        config["routing"]["scout"]["paused_projects"] = [str(tmp_project)]
        with pytest.raises(ScoutError, match="paused for scouting"):
            scout_gate(tmp_project, _FakeLedger(0), config, 0.0)
        config["routing"]["scout"]["paused_projects"] = []
        config["routing"]["scout"]["focus_projects"] = []
        with pytest.raises(ScoutError, match="not in routing.scout.focus_projects"):
            scout_gate(tmp_project, _FakeLedger(0), config, 0.0)
        config["routing"]["scout"]["focus_projects"] = [str(tmp_project)]
        with pytest.raises(ScoutError, match="queue is paused"):
            scout_gate(tmp_project, _FakeLedger(0, paused=True), config, 0.0)

    def test_queued_and_every_nonterminal_run_refuse(
        self, tmp_project: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from helmraiser.loop.scout import ScoutError, scout_gate

        self._headroom(monkeypatch, True)
        config = _gate_config(tmp_project)
        with pytest.raises(ScoutError, match="queued work"):
            scout_gate(tmp_project, _FakeLedger(0, queued=1), config, 0.0)
        for status in ("running", "verifying", "reviewing", "resuming", "awaiting_approval"):
            with pytest.raises(ScoutError, match=f"non-terminal run: {status}"):
                scout_gate(
                    tmp_project,
                    _FakeLedger(0, runs=[{"status": status}]),
                    config,
                    0.0,
                )

    def test_no_headroom_refuses(self, tmp_project: Path, monkeypatch: pytest.MonkeyPatch):
        from helmraiser.loop.scout import ScoutError, scout_gate

        self._headroom(monkeypatch, False)
        with pytest.raises(ScoutError, match="no headroom: openai-codex"):
            scout_gate(tmp_project, _FakeLedger(0), _gate_config(tmp_project), 0.0)

    @pytest.mark.parametrize("fallback_reason", [None, "no headroom", "not configured"])
    def test_scout_fallback_gate_reports_unusable_models(
        self, tmp_project, tmp_path, monkeypatch, fallback_reason
    ):
        from helmraiser.loop import scout_state

        now = 10_000.0
        ledger = Ledger(tmp_path / "data" / "helmraiser.db")
        ledger.hold_provider("openai-codex", now + 60, "quota")
        config = _gate_config(tmp_project)
        scout = config["routing"]["scout"]
        fallback = "opencode-go/scout-backup:medium"
        if fallback_reason is not None:
            scout["fallback"] = fallback
        if fallback_reason == "no headroom":
            config["subscriptions"]["opencode-go"] = {}
        monkeypatch.setattr(
            scout_state,
            "calculate_headroom",
            lambda *args: {
                "openai-codex": {"has_headroom": True},
                "opencode-go": {"has_headroom": fallback_reason != "no headroom"},
            },
        )

        with pytest.raises(scout_state.ScoutError) as error:
            scout_state.scout_gate(tmp_project, ledger, config, now)

        assert error.value.wait_reason == "no headroom"
        reasons = [f"scout subscription is held: {scout['model']}"]
        if fallback_reason == "no headroom":
            reasons.append(f"scout subscription has no headroom: {fallback}")
        elif fallback_reason == "not configured":
            reasons.append(f"scout subscription is not configured: {fallback}")
        assert str(error.value) == "; ".join(reasons)

    def test_pending_drafts_at_the_cap_refuse(
        self, tmp_project: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from helmraiser.loop.scout import ScoutError, scout_gate

        self._headroom(monkeypatch, True)
        with pytest.raises(ScoutError, match="3 pending drafts"):
            scout_gate(tmp_project, _FakeLedger(3), _gate_config(tmp_project), 0.0)

    def test_pending_scout_drafts_count_by_project_and_lens(
        self, tmp_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from helmraiser.loop.scout import promote_draft, report_draft, scout_gate
        from tests.ledger.test_db import make_spec

        self._headroom(monkeypatch, True)
        config = _gate_config(tmp_project)
        scout = config["routing"]["scout"]
        scout["max_pending_drafts"] = 4
        ledger = Ledger(tmp_path / "data" / "helmraiser.db")
        other = tmp_path / "other"
        seed_draft_owner(ledger, tmp_project, "docs-here", "docs")
        seed_draft_owner(ledger, other, "docs-elsewhere", "docs")
        first = seed_draft(ledger, tmp_project, id="first")
        second = seed_draft(ledger, tmp_project, id="second")
        elsewhere = seed_draft(ledger, other, id="elsewhere")
        ledger.create_scout_draft(first, "docs-here", {})
        ledger.create_scout_draft(second, "docs-here", {})
        ledger.create_scout_draft(elsewhere, "docs-elsewhere", {})
        ledger.upsert_task(make_spec(tmp_project, "manual", status="draft"), "")

        message = r"^lens 'docs' already has 2 pending scout drafts \(maximum 2\)$"
        with pytest.raises(ScoutError, match=message) as error:
            scout_gate(tmp_project, ledger, config, 0.0, lens="docs")
        assert error.value.wait_reason == "draft cap"
        scout_gate(tmp_project, ledger, config, 0.0, lens="tests")
        report_draft(ledger, first, "Not now")
        scout_gate(tmp_project, ledger, config, 0.0, lens="docs")
        promote_draft(ledger, first)
        with pytest.raises(ScoutError, match=message):
            scout_gate(tmp_project, ledger, config, 0.0, lens="docs")
        drop_draft(ledger, ledger.get_task(second), "No longer needed")
        scout_gate(tmp_project, ledger, config, 0.0, lens="docs")

        scout["max_pending_per_lens"] = 1
        scout_gate(tmp_project, ledger, config, 0.0, lens="state")
        scout["max_pending_drafts"] = 2
        with pytest.raises(
            ScoutError, match=r"^project already has 2 pending drafts \(maximum 2\)$"
        ):
            scout_gate(tmp_project, ledger, config, 0.0, lens="docs")

    @pytest.mark.parametrize("limit", [0, -1, True, 2.0, "2", None])
    def test_invalid_pending_per_lens_limit(self, tmp_project, monkeypatch, limit):
        from helmraiser.loop.scout import scout_gate

        self._headroom(monkeypatch, True)
        config = _gate_config(tmp_project)
        config["routing"]["scout"]["max_pending_per_lens"] = limit
        with pytest.raises(
            ScoutError, match=r"^routing\.scout\.max_pending_per_lens must be a positive integer$"
        ):
            scout_gate(tmp_project, _FakeLedger(0), config, 0.0)

    def test_reporting_frees_a_scout_slot_until_promotion(
        self, tmp_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from helmraiser.loop.scout import promote_draft, report_draft, scout_gate

        self._headroom(monkeypatch, True)
        config = _gate_config(tmp_project)
        config["routing"]["scout"]["max_pending_drafts"] = 1
        ledger = Ledger(tmp_path / "data" / "helmraiser.db")
        task_id = seed_draft(ledger, tmp_project, id="keep")
        with pytest.raises(ScoutError, match="1 pending drafts"):
            scout_gate(tmp_project, ledger, config, 0.0)
        report_draft(ledger, task_id, "Not now")
        scout_gate(tmp_project, ledger, config, 0.0)
        promote_draft(ledger, task_id)
        with pytest.raises(ScoutError, match="1 pending drafts"):
            scout_gate(tmp_project, ledger, config, 0.0)

    def test_headroom_and_room_for_drafts_pass(
        self, tmp_project: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from helmraiser.loop.scout import scout_gate

        self._headroom(monkeypatch, True)
        scout_gate(tmp_project, _FakeLedger(2), _gate_config(tmp_project), 0.0)

    def test_successful_scout_head_or_cooldown_gate(
        self, tmp_project: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from helmraiser.loop.scout import ScoutError, scout_gate

        self._headroom(monkeypatch, True)
        config = _gate_config(tmp_project)
        config["routing"]["scout"]["cooldown_hours"] = 1
        now = 10_000.0
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=tmp_project,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        recent = {
            "outcome": "succeeded",
            "lens": "state",
            "head_commit": head,
            "started_at": now - 20,
            "ended_at": now - 10,
        }
        with pytest.raises(ScoutError, match="HEAD is unchanged"):
            scout_gate(tmp_project, _FakeLedger(0, scouts=[recent]), config, now)
        moved = _FakeLedger(0, scouts=[{**recent, "head_commit": "different"}])
        with pytest.raises(ScoutError, match="scout minimum gap has not elapsed"):
            scout_gate(tmp_project, moved, config, now)
        scout_gate(tmp_project, moved, config, now, ignore_enabled_and_cooldown=True)
        scout_gate(tmp_project, moved, config, recent["ended_at"] + 3600)
        scout_gate(
            tmp_project,
            _FakeLedger(0, scouts=[{**recent, "ended_at": now - 3600}]),
            config,
            now,
        )
        scout_gate(
            tmp_project,
            _FakeLedger(0, scouts=[{**recent, "outcome": "failed"}]),
            config,
            now,
        )
        # Out of order: the newest completion is the one compared, whatever its start.
        older_start_newer_end = {**recent, "started_at": now - 7200, "ended_at": now - 5}
        newer_start_older_end = {
            **recent,
            "head_commit": "different",
            "started_at": now - 30,
            "ended_at": now - 7000,
        }
        with pytest.raises(ScoutError, match="HEAD is unchanged"):
            scout_gate(
                tmp_project,
                _FakeLedger(0, scouts=[newer_start_older_end, older_start_newer_end]),
                config,
                now,
            )


@pytest.mark.parametrize("current_head", ["new", "old"])
def test_scout_due_at_applies_configured_gap(current_head):
    from helmraiser.loop.scout_state import scout_due_at

    success = {
        "project": "/r",
        "lens": "state",
        "outcome": "succeeded",
        "head_commit": "old",
        "started_at": 900.0,
        "ended_at": 1000.0,
    }
    docs = {**success, "lens": "docs", "started_at": 1400.0, "ended_at": 1500.0}
    failed = {**success, "outcome": "failed", "started_at": 1900.0, "ended_at": 2000.0}
    other = {**success, "project": "/other", "started_at": 2400.0, "ended_at": 2500.0}
    assert (
        scout_due_at(
            Path("/r"),
            None,
            {"routing": {"scout": {"min_gap_hours": 1.5}}},
            scouts=[success, docs, failed, other],
            settings={"state": {"cooldown_hours": 0.5}},
            current_head=current_head,
        )
        == 6900.0
    )


def test_per_lens_due_and_automatic_gates(tmp_project, monkeypatch):
    from helmraiser.loop import scout_state as module

    config = _gate_config(tmp_project)
    config["routing"]["scout"]["lenses"] = {"docs": {"auto": False}}
    config["routing"]["scout"]["enabled"] = False
    ledger = _FakeLedger(
        0,
        scouts=[
            {
                "outcome": "succeeded",
                "lens": "docs",
                "started_at": 1,
                "ended_at": 100,
                "head_commit": "same",
            }
        ],
    )
    monkeypatch.setattr(
        ledger, "scout_lens_override", lambda lens: {"auto": True} if lens == "tests" else {}
    )
    monkeypatch.setattr(module, "head_commit", lambda repo: "same")
    monkeypatch.setattr(module.spend, "live_for", lambda *a, **k: {})
    monkeypatch.setattr(module.spend, "usage", lambda *a, **k: {})
    monkeypatch.setattr(
        module, "calculate_headroom", lambda *a: {"openai-codex": {"has_headroom": True}}
    )
    assert module.scout_due_at(tmp_project, ledger, config, lens="tests") == 3700
    assert module.scout_due_at(tmp_project, ledger, config, lens="docs") == 86500
    with pytest.raises(module.ScoutError, match="scout minimum gap has not elapsed"):
        module.scout_gate(tmp_project, ledger, config, 3699, lens="tests", automatic=True)
    module.scout_gate(
        tmp_project, ledger, config, 3699, lens="tests", ignore_enabled_and_cooldown=True
    )
    module.scout_gate(tmp_project, ledger, config, 3700, lens="tests", automatic=True)
    with pytest.raises(module.ScoutError, match=r"^routing\.scout\.enabled is false$"):
        module.scout_gate(tmp_project, ledger, config, 86500, lens="docs", automatic=True)
    config["routing"]["scout"]["enabled"] = True
    with pytest.raises(module.ScoutError, match=r"^routing\.scout\.enabled is false$"):
        module.scout_gate(tmp_project, ledger, config, 86500, lens="docs", automatic=True)
    module.scout_gate(tmp_project, ledger, config, 86500, lens="docs")
    with pytest.raises(module.ScoutError, match="cooldown"):
        module.scout_gate(tmp_project, ledger, config, 86499, lens="docs")


def test_manual_drafts_are_only_listed_with_all(tmp_path):
    base = tmp_path / "data"
    ledger = Ledger(base / "helmraiser.db")
    repo = tmp_path / "repo"
    seed_draft(ledger, repo, id="scouted")
    key = seed_draft(ledger, repo, id="manual")
    row = ledger.get_task(key)
    text = row["snapshot"].replace("source: scout ", "source: owner ")
    path = Path(row["source_path"])
    path.write_text(text)
    ledger.upsert_task(parse_task(text, path, {}), text)
    for command in (["drafts"], ["drafts", "list"]):
        result = runner.invoke(app, [*command, "--json", "--data-dir", str(base)])
        assert result.exit_code == 0, result.output
        assert [(r["id"], r["kind"]) for r in json.loads(result.output)] == [("scouted", "scout")]
        result = runner.invoke(app, [*command, "--all", "--json", "--data-dir", str(base)])
        assert {r["kind"] for r in json.loads(result.output)} == {"scout", "manual"}
