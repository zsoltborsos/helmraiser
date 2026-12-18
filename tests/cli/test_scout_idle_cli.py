"""Idle scout child CLI contracts without starting a model."""

import sys
from pathlib import Path

import pytest

from helmraiser.cli.commands import _scout_child_argv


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
