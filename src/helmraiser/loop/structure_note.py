"""Checked explanations and before/after pictures for landed structure changes."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from string import Template
from typing import TYPE_CHECKING, TypedDict, cast
from unicodedata import category

if TYPE_CHECKING:
    from helmraiser.ledger.db import Ledger
    from helmraiser.loop.structure_change import StructureChange


class StructureNoteError(ValueError):
    """A refused note request or an invalid reply, safe to show to the owner."""


class Box(TypedDict):
    id: str
    name: str
    detail: str
    at: list[int]
    new: bool


Arrow = TypedDict("Arrow", {"from": str, "to": str, "label": str, "new": bool})


class Picture(TypedDict):
    boxes: list[Box]
    arrows: list[Arrow]


class StructureNote(TypedDict):
    title: str
    text: str
    before: Picture
    after: Picture


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj: dict[str, object] = {}
    for key, value in pairs:
        if key in obj:
            raise StructureNoteError("reply: duplicate JSON key")
        obj[key] = value
    return obj


def _reject_constant(_: str) -> None:
    raise StructureNoteError("reply: non-JSON constant")


def parse_structure_note(text: str) -> StructureNote:
    """Read one JSON object, optionally inside one JSON fence."""
    text = text.strip(" \t\r\n")
    if text.startswith("```"):
        opening, newline, body = text.partition("\n")
        body, closing_newline, closing = body.rpartition("\n")
        if (
            not newline
            or not closing_newline
            or opening.rstrip("\r") != "```json"
            or closing != "```"
        ):
            raise StructureNoteError("reply: expected one surrounding JSON fence")
        text = body
    try:
        value = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except StructureNoteError:
        raise
    except (ValueError, RecursionError):
        raise StructureNoteError("reply: invalid JSON") from None
    return validate_structure_note(value)


def _fields(value: object, path: str, *keys: str) -> dict[str, object]:
    if type(value) is not dict or value.keys() != set(keys):
        raise StructureNoteError(f"{path}: expected an object with exactly {', '.join(keys)}")
    return value


def _string(value: object, path: str, limit: int | None = None) -> str:
    if not isinstance(value, str):
        raise StructureNoteError(f"{path}: expected a string")
    if any(category(char) in {"Cc", "Cf", "Cs"} for char in value):
        raise StructureNoteError(f"{path}: control character or unpaired surrogate")
    if limit is not None and len(value) > limit:
        raise StructureNoteError(f"{path}: at most {limit} characters")
    return value


def _new(value: object, path: str, picture: str) -> None:
    if type(value) is not bool:
        raise StructureNoteError(f"{path}: expected a Boolean")
    if value and picture == "before":
        raise StructureNoteError(f"{path}: new is only allowed in after")


def _cell(value: object, path: str) -> tuple[int, int]:
    if (
        not isinstance(value, list)
        or len(value) != 2
        or any(type(n) is not int or not 0 <= n <= 2 for n in value)
    ):
        raise StructureNoteError(f"{path}: expected two integers in 0–2")
    return value[0], value[1]


def _passes_through(start: tuple[int, int], end: tuple[int, int], cell: tuple[int, int]) -> bool:
    dx, dy = end[0] - start[0], end[1] - start[1]
    x, y = cell[0] - start[0], cell[1] - start[1]
    return dx * y == dy * x and 0 < dx * x + dy * y < dx * dx + dy * dy


def _check_picture(value: object, path: str) -> dict[str, tuple[int, int]]:
    picture = _fields(value, path, "boxes", "arrows")
    boxes, arrows = picture["boxes"], picture["arrows"]
    if not isinstance(boxes, list) or not 2 <= len(boxes) <= 6:
        raise StructureNoteError(f"{path}.boxes: expected 2 to 6 boxes")
    cells: dict[str, tuple[int, int]] = {}
    occupied: set[tuple[int, int]] = set()
    for index, value in enumerate(boxes):
        field = f"{path}.boxes[{index}]"
        box = _fields(value, field, "id", "name", "detail", "at", "new")
        box_id = _string(box["id"], f"{field}.id")
        if box_id in cells:
            raise StructureNoteError(f"{field}.id: duplicate box ID")
        _string(box["name"], f"{field}.name", 22)
        _string(box["detail"], f"{field}.detail", 28)
        cell = _cell(box["at"], f"{field}.at")
        if cell in occupied:
            raise StructureNoteError(f"{field}.at: duplicate cell")
        _new(box["new"], f"{field}.new", path)
        cells[box_id] = cell
        occupied.add(cell)
    if not isinstance(arrows, list) or len(arrows) > 7:
        raise StructureNoteError(f"{path}.arrows: expected at most 7 arrows")
    directions: set[tuple[str, str]] = set()
    for index, value in enumerate(arrows):
        field = f"{path}.arrows[{index}]"
        arrow = _fields(value, field, "from", "to", "label", "new")
        source = _string(arrow["from"], f"{field}.from")
        target = _string(arrow["to"], f"{field}.to")
        if source not in cells:
            raise StructureNoteError(f"{field}.from: unknown box")
        if target not in cells:
            raise StructureNoteError(f"{field}.to: unknown box")
        if source == target:
            raise StructureNoteError(f"{field}: endpoints must differ")
        if (source, target) in directions:
            raise StructureNoteError(f"{field}: repeated direction")
        _string(arrow["label"], f"{field}.label", 18)
        _new(arrow["new"], f"{field}.new", path)
        if any(_passes_through(cells[source], cells[target], cell) for cell in occupied):
            raise StructureNoteError(f"{field}: arrow passes through a third box")
        directions.add((source, target))
    return cells


def validate_structure_note(value: object) -> StructureNote:
    """Check every field without changing the note or echoing any of its contents."""
    obj = _fields(value, "note", "title", "text", "before", "after")
    _string(obj["title"], "title", 60)
    _string(obj["text"], "text", 450)
    before = _check_picture(obj["before"], "before")
    after = _check_picture(obj["after"], "after")
    for index, (box_id, cell) in enumerate(after.items()):
        if box_id in before and before[box_id] != cell:
            raise StructureNoteError(f"after.boxes[{index}].at: shared box moved")
    return cast(StructureNote, value)


@dataclass(frozen=True)
class _EligibleChange:
    checkout: Path
    endpoints: tuple[str, str]
    structure: StructureChange
    task_snapshot: str


def _eligible_change(ledger: Ledger, run_id: str) -> _EligibleChange | None:
    from helmraiser.loop.blinding import blinded
    from helmraiser.loop.progress import _own_commit_range, _primary_checkout, _recorded_run_commits
    from helmraiser.loop.structure_change import compare_structure

    with ledger.read_snapshot():
        run = ledger.get_run(run_id)
        if run is None:
            raise StructureNoteError("unknown run ID")
        if blinded(ledger, run_id):
            raise StructureNoteError("cannot write a structure note for an unpicked pair")
        if run["status"] != "landed":
            raise StructureNoteError("structure notes require a landed run")
        task = ledger.get_task(run["task_id"])
        if task is None:
            raise StructureNoteError("the run's task snapshot is missing")
        task_snapshot = task["snapshot"]
        project = Path(run["project"])
        commits = _recorded_run_commits(ledger, run)

    checkout = _primary_checkout(project)
    endpoints = _own_commit_range(checkout, commits)
    if endpoints is None:
        raise StructureNoteError("run commit range is missing")
    structure = compare_structure(checkout, *endpoints)
    if structure is None:
        return None
    if "unavailable" in structure:
        raise StructureNoteError(f"structure unavailable: {structure['unavailable']}")
    if not (
        structure["links_added"] or structure["links_removed"] or structure["dependencies_added"]
    ):
        return None
    return _EligibleChange(checkout, endpoints, structure, task_snapshot)


_DIFF_LIMIT = 60_000


def _build_prompt(eligible: _EligibleChange) -> str:
    from helmraiser.loop.redact import redact_output
    from helmraiser.loop.structure_change import structure_note_material
    from helmraiser.task.project import expand_env
    from helmraiser.utils.markdown import parse_frontmatter

    task = parse_frontmatter(eligible.task_snapshot)
    if task["error"]:
        raise StructureNoteError("invalid task snapshot frontmatter")
    env = task["frontmatter"].get("env", {})
    if not isinstance(env, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in env.items()
    ):
        raise StructureNoteError("invalid task snapshot environment")
    referenced = {
        name: os.environ[name]
        for value in env.values()
        for name in Template(value).get_identifiers()
        if name in os.environ
    }
    expanded = expand_env(env, referenced)
    expanded_values = set(expanded.values())
    secrets = {
        **{
            f"{name} (environment)": value
            for name, value in referenced.items()
            if value not in expanded_values
        },
        **{f"{name} (literal)": value for name, value in env.items() if value != expanded[name]},
        **expanded,
    }
    parts, patch = structure_note_material(eligible.checkout, *eligible.endpoints)
    diff = redact_output(patch.decode("utf-8", errors="replace"), secrets)
    return json.dumps(
        {
            "parts": parts,
            "structure": eligible.structure,
            "task_body": redact_output(task["body"], secrets),
            "diff": diff[:_DIFF_LIMIT],
            "diff_truncated": "Diff cut at 60,000 characters." if len(diff) > _DIFF_LIMIT else None,
        }
    )
