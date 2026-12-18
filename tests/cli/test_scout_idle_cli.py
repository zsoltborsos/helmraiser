"""Idle scout child CLI contracts without starting a model."""

import json
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from helmraiser.cli import app, scout_commands
from helmraiser.cli.commands import _scout_child_argv
from helmraiser.loop.scout_state import ScoutError
from tests.cli.test_scout_requests import config_for


@pytest.mark.parametrize(
    ("options", "suffix"),
    [
        (
            {"request_id": None, "lens": "docs", "idle": True},
            ["--idle", "--max", "3", "--lens", "docs"],
        ),
        ({"request_id": None, "lens": "state", "idle": True}, ["--idle", "--max", "3"]),
        ({"request_id": None, "lens": "docs"}, ["--automatic", "--lens", "docs"]),
        ({"request_id": 7, "lens": "docs"}, ["--request-id", "7"]),
    ],
)
def test_scout_idle_gate_child_argv(tmp_path: Path, options: dict, suffix: list[str]) -> None:
    assert _scout_child_argv("/project", data_dir=tmp_path, scout_id="child-id", **options) == [
        sys.executable,
        "-m",
        "helmraiser",
        "scout",
        "/project",
        "--json",
        "--data-dir",
        str(tmp_path),
        "--scout-id",
        "child-id",
        *suffix,
    ]


def test_scout_idle_gate_child_recheck(
    tmp_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    def stop_at_gate(*args: object, **kwargs: object) -> str:
        captured.update(kwargs)
        raise ScoutError("idle test stop")

    def forbid_adapter(*args: object) -> None:
        pytest.fail("idle child reached the adapter after a gate refusal")

    monkeypatch.setattr(scout_commands, "load_config", lambda: config_for(tmp_project))
    monkeypatch.setattr(scout_commands, "scout_gate", stop_at_gate)
    monkeypatch.setattr(scout_commands, "get_scout_adapter", forbid_adapter)
    result = CliRunner().invoke(
        app,
        [
            "scout",
            str(tmp_project),
            "--json",
            "--data-dir",
            str(tmp_path / "data"),
            "--scout-id",
            "child-id",
            "--idle",
            "--lens",
            "docs",
            "--max",
            "3",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 1
    assert json.loads(result.output) == {"error": "idle test stop", "lens": "docs"}
    assert captured["idle"] is True
    assert captured["own_scout_id"] == "child-id"
    assert captured["lens"] == "docs"
    assert "current_head" not in captured
