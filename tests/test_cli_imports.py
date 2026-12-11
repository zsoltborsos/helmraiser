import re

from typer.testing import CliRunner

from helmraiser.cli.app import app


def test_root_help_lists_base_commands(monkeypatch):
    monkeypatch.setenv("COLUMNS", "120")
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0, result.output
    output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    commands_panel = output.split("╭─ Commands ", 1)[1].split("╰", 1)[0]
    commands = set(re.findall(r"^│ (\S+)", commands_panel, re.MULTILINE))
    assert commands == set(
        """
        abort add approve attach batch caps clean compare diff doctor drafts eval
        experiment intake land log pick pick-packet preflight queue record-landed
        reject report retry rework scout show stats status version wait work worker
        """.split()
    )
