import itertools
import json
import re
import sqlite3
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from helmraiser.cli import architecture_commands, commands
from helmraiser.cli.app import app
from helmraiser.ledger.db import Ledger
from helmraiser.loop import architecture, spend
from helmraiser.loop.intake import IntakeSandboxError
from helmraiser.pi import adapter as pi_adapter
from tests.loop.test_architecture import FLOW, PART, SECOND, _commit_map, _put
from tests.loop.test_progress import NOW, _git, _seed_run, _seed_task
from tests.loop.test_structure_note import SAMPLE, _note_run
from tests.mocks.scripted_pi_adapter import PiScript, ScriptedPiAdapter

runner = CliRunner()


def test_architecture_modes(tmp_project: Path, tmp_path: Path, monkeypatch) -> None:
    rev = _commit_map(
        tmp_project,
        PART.replace('"First"', '"First [bold]"') + SECOND + FLOW,
        {"src/pkg/a.py": "from .sub import worker\n", "src/pkg/sub/worker.py": "pass\n"},
    )
    data_dir = tmp_path / "absent"
    monkeypatch.setenv("HELMRAISER_DATA_DIR", str(data_dir))
    args = ["architecture", str(tmp_project / "src")]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert f"Architecture at {rev}" in result.stdout
    assert "First [bold] (first)" in result.stdout
    assert "first → second — runs" in result.stdout
    assert "first → second: 1" in result.stdout
    assert "Landed-run activity is unavailable." in result.stdout
    result = runner.invoke(app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["revision"] == rev
    assert data["activity"] is None
    assert data["parts"]["first"]["files"] == ["src/pkg/a.py"]
    assert data["imports"] == [{"from": "first", "to": "second", "count": 1}]
    result = runner.invoke(app, [*args, "--html"])
    assert result.exit_code == 0, result.output
    assert result.stdout.startswith("<!doctype html>")
    assert f"How {tmp_project.name} fits together" in result.stdout
    assert "Landed-run activity is unavailable." in result.stdout
    assert not data_dir.exists()


def test_architecture_cli_reads_scripts(tmp_project: Path, tmp_path: Path) -> None:
    _commit_map(
        tmp_project,
        PART.replace("a.py", "a.js") + SECOND,
        {
            "src/pkg/a.js": 'import "./sub/worker.js";',
            "src/pkg/sub/worker.ts": "export {};",
            "src/pkg/sub/worker.test.ts": "// not placed",
        },
    )
    args = ["architecture", str(tmp_project), "--data-dir", str(tmp_path / "absent")]
    result = runner.invoke(app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["imports"] == [{"from": "first", "to": "second", "count": 1}]
    result = runner.invoke(app, [*args, "--check"])
    assert result.exit_code == 0, result.output
    result = runner.invoke(app, [*args, "--html"])
    assert result.exit_code == 0, result.output
    assert "Files and import counts come from committed source code." in result.stdout


def test_architecture_check(tmp_project: Path, tmp_path: Path, monkeypatch) -> None:
    def no_ledger(*args, **kwargs):
        pytest.fail("--check must not open the ledger")

    monkeypatch.setattr(commands, "_ledger", no_ledger)
    directory = tmp_path / "ledger"
    with Ledger(directory / "helmraiser.db"):
        pass
    args = ["architecture", str(tmp_project), "--check", "--data-dir", str(directory)]
    # Parse diagnostics are useful but do not invalidate otherwise complete placement.
    _commit_map(tmp_project, PART, {"src/pkg/a.py": "def (\n"})
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert (
        "Architecture map is valid: 1 part, no unplaced files or stale patterns." in result.stdout
    )
    _commit_map(tmp_project, PART + SECOND)
    result = runner.invoke(app, args)
    assert result.exit_code == 1, result.output
    assert result.stdout == "Stale patterns:\n  src/pkg/sub/**\n"
    _commit_map(tmp_project, PART + SECOND, {"src/pkg/orphan.py": "pass\n"})
    result = runner.invoke(app, args)
    assert result.exit_code == 1, result.output
    assert (
        result.stdout == "Unplaced files:\n  src/pkg/orphan.py\nStale patterns:\n  src/pkg/sub/**\n"
    )
    _commit_map(tmp_project, PART.replace("[0, 0, 2]", "[3, 0, 2]"))
    result = runner.invoke(app, args)
    assert result.exit_code == 1, result.output
    error = "docs/architecture/map.toml: parts.first.at: position is outside the four-column grid"
    assert result.stdout == f"Error: {error}\n"
    result = runner.invoke(app, ["architecture", str(tmp_project), "--json"])
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout) == {"error": error}


@pytest.mark.parametrize("flags", [[], ["--json"], ["--check"], ["--html"]])
def test_architecture_missing_map(tmp_project: Path, flags: list[str]) -> None:
    _put(tmp_project, architecture.MAP_PATH, PART)
    _git(tmp_project, "add", architecture.MAP_PATH)
    result = runner.invoke(app, ["architecture", str(tmp_project), *flags])
    assert result.exit_code == 2, result.output
    assert result.stdout.splitlines() == [
        f"No committed {architecture.MAP_PATH} in {tmp_project} at {_git(tmp_project, 'rev-parse', '--short=12', 'HEAD')}."
    ]


@pytest.mark.parametrize("flags", list(itertools.combinations(("--json", "--html", "--check"), 2)))
def test_architecture_flags_are_exclusive(
    tmp_project: Path, flags: tuple[str, str], monkeypatch
) -> None:
    def no_read(*args, **kwargs):
        pytest.fail("Conflicting flags must fail before reading anything")

    monkeypatch.setattr(architecture, "read_architecture", no_read)
    result = runner.invoke(app, ["architecture", str(tmp_project), *flags])
    assert result.exit_code == 2, result.output
    assert "Use at most one" in result.output


def test_architecture_uses_checkout_head_and_primary_ledger_key(
    tmp_project: Path, tmp_path: Path, monkeypatch
) -> None:
    repo = tmp_project.resolve()
    base = _commit_map(repo, PART, {"src/pkg/a.py": "value = 1\n"})
    checkout = tmp_path / "checkout"
    _git(repo, "worktree", "add", "--detach", str(checkout), base)
    tip = _commit_map(checkout, PART.replace("First", "Checkout"), {"src/pkg/a.py": "value = 2\n"})
    directory = tmp_path / "ledger"
    with Ledger(directory / "helmraiser.db") as ledger:
        _seed_run(
            ledger,
            repo,
            "run",
            _seed_task(ledger, repo, "work"),
            base_commit=base,
            head_commit=tip,
            ended_at=NOW,
        )
    real_ledger = commands._ledger
    flags = []

    def open_ledger(data_dir=None, *, read_only=False):
        flags.append((data_dir, read_only))
        return real_ledger(data_dir, read_only=read_only)

    monkeypatch.setattr(commands, "_ledger", open_ledger)
    monkeypatch.setattr(architecture_commands.time, "time", lambda: NOW)
    result = runner.invoke(
        app, ["architecture", str(checkout / "src"), "--json", "--data-dir", str(directory)]
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["revision"] == tip != base
    assert data["parts"]["first"]["name"] == "Checkout"
    assert data["parts"]["first"]["busy"] == 1
    assert data["activity"]["landed_runs"] == 1
    assert flags == [(directory, True)]

    result = runner.invoke(
        app,
        ["architecture", str(checkout / "src"), "--html", "--data-dir", str(tmp_path / "absent")],
    )
    assert result.exit_code == 0, result.output
    assert f"<title>{repo.name} architecture</title>" in result.stdout
    assert f"How {repo.name} fits together" in result.stdout
    assert f'<code title="{tip}">{tip[:12]}</code>' in result.stdout
    assert "Checkout part" in result.stdout
    assert flags == [(directory, True)]


def test_architecture_inaccessible_default_ledger(
    tmp_project: Path, tmp_path: Path, monkeypatch
) -> None:
    _commit_map(tmp_project, PART, {"src/pkg/a.py": "pass\n"})
    directory = tmp_path / "ledger"
    with Ledger(directory / "helmraiser.db"):
        pass
    monkeypatch.setenv("HELMRAISER_DATA_DIR", str(directory))

    def cannot_open(*args, **kwargs):
        error = sqlite3.OperationalError("unable to open database file")
        error.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN
        raise error

    monkeypatch.setattr(commands, "_ledger", cannot_open)
    args = ["architecture", str(tmp_project), "--json"]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["activity"] is None
    result = runner.invoke(app, [*args, "--data-dir", str(directory)])
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout) == {"error": "unable to open database file"}


def test_architecture_does_not_hide_ledger_corruption(
    tmp_project: Path, tmp_path: Path, monkeypatch
) -> None:
    _commit_map(tmp_project, PART, {"src/pkg/a.py": "pass\n"})
    (tmp_path / "helmraiser.db").write_text("not a database")
    monkeypatch.setenv("HELMRAISER_DATA_DIR", str(tmp_path))
    result = runner.invoke(app, ["architecture", str(tmp_project), "--json"])
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout) == {"error": "file is not a database"}


def test_architecture_help(monkeypatch) -> None:
    monkeypatch.setenv("COLUMNS", "120")
    result = runner.invoke(app, ["architecture", "--help"])
    assert result.exit_code == 0, result.output
    output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    for value in ("REPO", "--json", "--html", "--check", "--data-dir"):
        assert value in output


def test_helmraiser_own_committed_map_passes_check() -> None:
    root = Path(__file__).resolve().parents[2]
    result = runner.invoke(app, ["architecture", str(root), "--check"])
    assert result.exit_code == 0, result.output


def test_structure_note_help(monkeypatch) -> None:
    monkeypatch.setenv("COLUMNS", "120")
    result = runner.invoke(app, ["structure-note", "--help"])
    assert result.exit_code == 0, result.output
    output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    for value in ("RUN", "--pending", "--project", "--json", "--data-dir"):
        assert value in output


def test_structure_note_attempts(tmp_project, tmp_path, monkeypatch) -> None:
    from helmraiser import config

    directory = tmp_path / "ledger"
    with Ledger(directory / "helmraiser.db") as ledger:
        run = _note_run(ledger, tmp_project, "dependency")
    monkeypatch.setattr(
        config,
        "load_config",
        lambda: {"profiles": {"review": "test/reviewer"}, "subscriptions": {}},
    )
    monkeypatch.setattr(spend, "live_for", lambda *_: {})
    note = {**SAMPLE, "title": "[bold] The note stays plain"}
    adapter = ScriptedPiAdapter(
        {
            "structure_note": [
                PiScript(final_text=json.dumps(note)),
                PiScript(final_text="private model reply"),
                PiScript(final_text=json.dumps(note)),
            ]
        }
    )
    monkeypatch.setattr(pi_adapter, "PiJsonAdapter", lambda **_: adapter)
    args = ["structure-note", run[:5], "--data-dir", str(directory)]
    result = runner.invoke(app, [*args, "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload == {
        "run_id": run,
        "outcome": "succeeded",
        "model": "test/reviewer",
        "cost_usd": 0.0,
        "tokens_in": 0,
        "tokens_out": 0,
        "note": note,
    }
    failed = runner.invoke(app, [*args, "--json"])
    assert failed.exit_code != 0 and "private model reply" not in failed.output
    failure_payload = json.loads(failed.stdout)
    assert failure_payload == {
        "run_id": run,
        "outcome": "failed",
        "model": "test/reviewer",
        "cost_usd": 0.0,
        "tokens_in": 0,
        "tokens_out": 0,
        "error": "reply: invalid JSON",
    }
    text = runner.invoke(app, args)
    assert text.exit_code == 0, text.output
    assert text.stdout == f'{note["title"]}\n{note["text"]}\n'
    with Ledger(directory / "helmraiser.db") as ledger:
        events = ledger.events(run, types=("structure_note",))
        assert [event["payload"] for event in events] == [
            {key: value for key, value in item.items() if key != "run_id"}
            for item in (payload, failure_payload, payload)
        ]


@pytest.mark.parametrize("mode", ["single", "pending"])
@pytest.mark.parametrize(
    "key,value", [("profiles", None), ("subscriptions", []), ("isolation", "none")]
)
def test_structure_note_reports_invalid_config(
    tmp_project, tmp_path, monkeypatch, mode, key, value
):
    from helmraiser import config

    with Ledger(tmp_path / "helmraiser.db") as ledger:
        run = _note_run(ledger, tmp_project, "dependency", run_fields={"ended_at": time.time()})
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({key: value}))
    monkeypatch.setattr(config, "CONFIG_FILE", config_file)
    monkeypatch.setattr(pi_adapter, "PiJsonAdapter", lambda **_: pytest.fail("unexpected adapter"))
    monkeypatch.setattr(spend, "live_for", lambda *_: pytest.fail("unexpected usage lookup"))
    target = run if mode == "single" else "--pending"
    result = runner.invoke(app, ["structure-note", target, "--json", "--data-dir", str(tmp_path)])
    assert result.exit_code == 1 and not result.stderr
    assert json.loads(result.stdout) == {
        "error": f"{key} must be a mapping in Helmraiser configuration"
    }
    with Ledger(tmp_path / "helmraiser.db") as ledger:
        assert ledger.events(run, types=("structure_note",)) == []


def test_structure_note_skips_and_refusals(tmp_project, tmp_path, monkeypatch) -> None:
    directory = tmp_path / "ledger"
    with Ledger(directory / "helmraiser.db") as ledger:
        run = _note_run(ledger, tmp_project, "no-map")
        task = ledger.get_run(run)["task_id"]
        other = _seed_run(ledger, tmp_project, "open", task, status="awaiting_approval")
        pr = _seed_run(ledger, tmp_project, "opened-pr", task, delivery="pr")
        ledger.append_event(pr, "helmraiser", "delivered", {})
    monkeypatch.setattr(
        pi_adapter, "PiJsonAdapter", lambda **_: pytest.fail("unexpected Pi adapter")
    )
    options = ["--data-dir", str(directory)]
    skipped = runner.invoke(app, ["structure-note", run, *options])
    assert skipped.exit_code == 0, skipped.output
    assert skipped.stdout == "Skipped: no structure change.\n"
    for ref, message in [
        (other, "structure notes require a landed run"),
        (pr, "the run's pull request is not merged yet"),
        ("typo", "unknown run: typo"),
    ]:
        result = runner.invoke(app, ["structure-note", ref, "--json", *options])
        assert result.exit_code != 0
        assert json.loads(result.stdout) == {"error": message}
    with Ledger(directory / "helmraiser.db") as ledger:
        assert ledger.events(run, types=("structure_note",)) == []
        assert ledger.events(other, types=("structure_note",)) == []
        assert ledger.events(pr, types=("structure_note",)) == []


@pytest.mark.parametrize(
    "options,message",
    [
        ([], "Give RUN or --pending."),
        (["run", "--pending"], "Give RUN or --pending, not both."),
        (["--project", "."], "--project requires --pending."),
        (["run", "--project", "."], "--project requires --pending."),
    ],
)
@pytest.mark.parametrize("as_json", [False, True])
def test_structure_note_argument_rules(monkeypatch, options, message, as_json):
    monkeypatch.setattr(commands, "_ledger", lambda *_: pytest.fail("unexpected ledger open"))
    result = runner.invoke(app, ["structure-note", *options, *(["--json"] if as_json else [])])
    assert result.exit_code == 2 and not result.stderr
    if as_json:
        assert json.loads(result.stdout) == {"error": message}
    else:
        assert result.stdout == f"Error: {message}\n"


@pytest.fixture
def structure_cli_config(monkeypatch):
    from helmraiser import config

    settings = {"profiles": {"review": "test/reviewer"}, "subscriptions": {}}
    monkeypatch.setattr(config, "load_config", lambda: settings)
    monkeypatch.setattr(spend, "live_for", lambda *_: {})
    return settings


_CLI_NOTE_USAGE = {"model": "test/reviewer", "cost_usd": 0.0, "tokens_in": 0, "tokens_out": 0}


def test_structure_note_report_sandbox_error(
    tmp_project, tmp_path, monkeypatch, structure_cli_config
):
    message = "intake sandbox unavailable: install srt, or opt out in isolation.intake_unsandboxed"
    adapter = ScriptedPiAdapter(
        {"structure_note": PiScript(side_effect=IntakeSandboxError(message))}
    )
    monkeypatch.setattr(pi_adapter, "PiJsonAdapter", lambda **_: adapter)
    with Ledger(tmp_path / "helmraiser.db") as ledger:
        run = _note_run(ledger, tmp_project, "removed-file")
    result = runner.invoke(app, ["structure-note", run, "--json", "--data-dir", str(tmp_path)])
    assert result.exit_code == 1 and not result.stderr
    payload = {**_CLI_NOTE_USAGE, "outcome": "failed", "error": message}
    assert json.loads(result.stdout) == {"run_id": run, **payload}
    assert len(adapter.calls) == 1
    with Ledger(tmp_path / "helmraiser.db") as ledger:
        assert [e["payload"] for e in ledger.events(run, types=("structure_note",))] == [payload]


@pytest.mark.parametrize("as_json", [False, True])
def test_structure_note_pending_reports_success_and_failure(
    tmp_project, tmp_path, monkeypatch, structure_cli_config, as_json
):
    now = time.time()
    error = "The sandbox is unavailable.\nInstall srt."
    adapter = ScriptedPiAdapter(
        {
            "structure_note": [
                PiScript(side_effect=IntakeSandboxError(error)),
                PiScript(final_text=json.dumps(SAMPLE)),
            ]
        }
    )
    monkeypatch.setattr(pi_adapter, "PiJsonAdapter", lambda **_: adapter)
    with Ledger(tmp_path / "helmraiser.db") as ledger:
        good = _note_run(ledger, tmp_project, "file", run_fields={"ended_at": now - 1})
        row = ledger.get_run(good)
        bad = _seed_run(
            ledger,
            tmp_project,
            "bad",
            row["task_id"],
            ended_at=now,
            base_commit=row["base_commit"],
            head_commit=row["head_commit"],
        )
    args = ["structure-note", "--pending", "--data-dir", str(tmp_path)]
    result = runner.invoke(app, [*args, *(["--json"] if as_json else [])])
    assert result.exit_code == 0 and not result.stderr
    if as_json:
        assert json.loads(result.stdout) == {
            "notes": [
                {
                    "run_id": bad,
                    "project": str(tmp_project),
                    **_CLI_NOTE_USAGE,
                    "outcome": "failed",
                    "error": error,
                },
                {
                    "run_id": good,
                    "project": str(tmp_project),
                    **_CLI_NOTE_USAGE,
                    "outcome": "succeeded",
                    "note": SAMPLE,
                },
            ]
        }
    else:
        assert result.stdout == (
            f"{bad} ({tmp_project}): Error: The sandbox is unavailable. Install srt.\n"
            f"{good} ({tmp_project}): {SAMPLE['title']}\n"
        )
    assert len(adapter.calls) == 2


def test_structure_note_pending_reworked_pr_and_explicit_scope(
    tmp_project, tmp_path, monkeypatch, structure_cli_config
):
    structure_cli_config["worker_exclude_projects"] = [str(tmp_project)]
    note = {**SAMPLE, "title": "The note for this landing"}
    adapter = ScriptedPiAdapter({"structure_note": PiScript(final_text=json.dumps(note))})
    monkeypatch.setattr(pi_adapter, "PiJsonAdapter", lambda **_: adapter)
    with Ledger(tmp_path / "helmraiser.db") as ledger:
        run = _note_run(ledger, tmp_project, "removed-link", run_fields={"delivery": "pr"})
        ledger.append_event(
            run, "helmraiser", "structure_note", {"outcome": "succeeded", "note": SAMPLE}
        )
        ledger.append_event(run, "helmraiser", "rework_requested", {})
        ledger.append_event(run, "helmraiser", "land", {"result": "merged"})
    args = ["structure-note", "--pending", "--json", "--data-dir", str(tmp_path)]
    empty = runner.invoke(app, args)
    assert empty.exit_code == 0 and json.loads(empty.stdout) == {"notes": []}
    assert adapter.calls == []
    explicit = [*args, "--project", str(tmp_project), "--project", str(tmp_path / "unknown")]
    result = runner.invoke(app, explicit)
    assert result.exit_code == 0, result.output
    payload = {**_CLI_NOTE_USAGE, "outcome": "succeeded", "note": note}
    assert json.loads(result.stdout) == {
        "notes": [{"run_id": run, "project": str(tmp_project), **payload}]
    }
    empty = runner.invoke(app, explicit)
    assert empty.exit_code == 0 and json.loads(empty.stdout) == {"notes": []}
    assert len(adapter.calls) == 1
    with Ledger(tmp_path / "helmraiser.db") as ledger:
        assert [e["payload"] for e in ledger.events(run, types=("structure_note",))] == [
            {"outcome": "succeeded", "note": SAMPLE},
            payload,
        ]


def test_structure_note_pending_interrupted_exit(
    tmp_project, tmp_path, monkeypatch, structure_cli_config
):
    with Ledger(tmp_path / "helmraiser.db") as ledger:
        run = _note_run(ledger, tmp_project, "dependency", run_fields={"ended_at": time.time()})
    adapter = ScriptedPiAdapter({"structure_note": PiScript(ok=False, error_kind="aborted")})
    monkeypatch.setattr(pi_adapter, "PiJsonAdapter", lambda **_: adapter)
    result = runner.invoke(
        app, ["structure-note", "--pending", "--json", "--data-dir", str(tmp_path)]
    )
    assert result.exit_code == 130 and not result.stderr
    assert json.loads(result.stdout) == {
        "notes": [
            {
                "run_id": run,
                "project": str(tmp_project),
                **_CLI_NOTE_USAGE,
                "outcome": "failed",
                "error": "interrupted",
                "failure_kind": "interrupted",
            }
        ]
    }
    assert len(adapter.calls) == 1
