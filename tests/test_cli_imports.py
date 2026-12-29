import os
import re
import subprocess
import sys
from textwrap import dedent

import pytest
from typer.testing import CliRunner

from helmraiser.cli.app import app


def test_root_help_lists_base_commands(monkeypatch):
    monkeypatch.setenv("COLUMNS", "120")
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0, result.output
    output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    commands_panel = output.split("╭─ Commands ", 1)[1].split("╰", 1)[0]
    commands = set(re.findall(r"^│ (\S+)", commands_panel, re.MULTILINE))
    assert commands == set("""
        abort add approve architecture attach batch caps clean compare diff doctor drafts eval
        experiment host host-exec intake land ledger log pick pick-packet preflight probe progress queue record-landed
        reject report retry rework scout show stats status structure-note version wait work worker
        """.split())


@pytest.mark.import_weight
def test_light_commands_do_not_load_heavy_modules(tmp_path, tmp_project):
    config_dir, data_dir, runtime_dir = (tmp_path / name for name in ("config", "data", "runtime"))
    for directory in (config_dir, data_dir, runtime_dir):
        directory.mkdir()

    script = dedent("""
        import json
        import os
        import sys
        from pathlib import Path

        from typer.testing import CliRunner

        from helmraiser.cli.app import app

        def assert_light(stage):
            heavy = (
                "helmraiser.loop.runner",
                "helmraiser.loop.probe",
                "helmraiser.cli.supervisor",
                "helmraiser.loop.scout",
                "helmraiser.loop.scout_triage",
                "helmraiser.loop.architecture",
                "helmraiser.loop.architecture_html",
                "helmraiser.loop.progress",
                "helmraiser.loop.progress_html",
                "helmraiser.loop.progress_overview",
                "helmraiser.loop.progress_style",
                "helmraiser.loop.progress_write",
                "helmraiser.loop.structure_note",
                "helmraiser.loop.structure_note_html",
                "helmraiser.loop.eval_review",
                "helmraiser.loop.experiments",
            )
            loaded = [name for name in heavy if name in sys.modules]
            assert not loaded, f"{stage} loaded heavy modules: {loaded}"

        assert_light("app import")

        from helmraiser.config import save_config
        from helmraiser.ledger.db import Ledger
        from helmraiser.task.loader import parse_task
        from helmraiser.utils.markdown import serialize_frontmatter

        queued_project = Path(sys.argv[1])
        scout_project = queued_project.parent / "scout-project"
        scout_project.mkdir()
        config = {
            "profiles": {
                role: f"test/{role}" for role in ("plan", "implement", "fallback", "review")
            },
            "subscriptions": {},
            "routing": {"scout": {"focus_projects": [str(scout_project)], "model": "test/scout"}},
        }
        save_config(config)
        data = Path(os.environ["HELMRAISER_DATA_DIR"])

        def seed_task(ledger, project, task_id, **fields):
            snapshot = serialize_frontmatter(
                {"id": task_id, "title": task_id, "project": str(project), **fields},
                "A test task.",
            )
            path = project / f"{task_id}.md"
            path.write_text(snapshot, encoding="utf-8")
            return ledger.upsert_task(parse_task(snapshot, path, config), snapshot)

        with Ledger(data / "helmraiser.db") as ledger:
            queued = seed_task(
                ledger, queued_project, "queued-task", status="queued", policy="review",
                verify=[{"name": "pass", "run": "true"}],
            )
            draft = seed_task(ledger, scout_project, "scout-draft", status="draft", source="scout")
            ledger.request_scouts([str(scout_project)])

        runner = CliRunner()
        options = ["--json", "--data-dir", str(data)]
        status = runner.invoke(app, ["status", *options], catch_exceptions=False)
        assert status.exit_code == 0, status.output
        status_payload = json.loads(status.output)
        assert [item["task_id"] for item in status_payload["queue_next"]] == [queued], status.output
        pending = status_payload["scouts"]["pending"]
        assert len(pending) == 1 and pending[0]["project"] == str(scout_project), status.output
        assert pending[0]["wait_reason"] == "no headroom", status.output
        assert_light("status --json")

        drafts = runner.invoke(app, ["drafts", "list", *options], catch_exceptions=False)
        assert drafts.exit_code == 0, drafts.output
        drafts_payload = json.loads(drafts.output)
        assert [(item["task_id"], item["kind"]) for item in drafts_payload] == [
            (draft, "scout")
        ], drafts.output
        assert_light("drafts list --json")

        help_result = runner.invoke(app, ["drafts", "triage", "--help"], catch_exceptions=False)
        assert help_result.exit_code == 0, help_result.output
        assert_light("drafts triage --help")

        help_result = runner.invoke(app, ["progress", "--help"], catch_exceptions=False)
        assert help_result.exit_code == 0, help_result.output
        assert_light("progress --help")

        help_result = runner.invoke(app, ["architecture", "--help"], catch_exceptions=False)
        assert help_result.exit_code == 0, help_result.output
        assert_light("architecture --help")

        help_result = runner.invoke(app, ["structure-note", "--help"], catch_exceptions=False)
        assert help_result.exit_code == 0, help_result.output
        assert_light("structure-note --help")

        help_result = runner.invoke(app, ["probe", "--help"], catch_exceptions=False)
        assert help_result.exit_code == 0, help_result.output
        assert_light("probe --help")

        for flags in ([], ["--json"]):
            result = runner.invoke(
                app, ["progress", str(queued_project), "--data-dir", str(data), *flags],
                catch_exceptions=False,
            )
            assert result.exit_code == 0, result.output
            assert "helmraiser.loop.progress_html" not in sys.modules, flags
            assert "helmraiser.loop.progress_overview" not in sys.modules, flags
            assert "helmraiser.loop.progress_style" not in sys.modules, flags
            assert "helmraiser.loop.progress_write" not in sys.modules, flags
            assert "helmraiser.loop.structure_note_html" not in sys.modules, flags
        """)
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_project.resolve())],
        env={
            **os.environ,
            "HELMRAISER_CONFIG_DIR": str(config_dir),
            "HELMRAISER_DATA_DIR": str(data_dir),
            "XDG_RUNTIME_DIR": str(runtime_dir),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
