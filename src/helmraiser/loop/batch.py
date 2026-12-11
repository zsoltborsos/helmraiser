"""Input snapshots, estimates and ledger-backed status for batch jobs."""

from __future__ import annotations

import json
import re
import shutil
import uuid
from collections.abc import Iterator
from itertools import islice
from pathlib import Path
from typing import Any, NoReturn

JOB_ID_PATTERN = re.compile(r"^batch-[0-9a-f]{8}$")
DEFAULT_CONCURRENCY = 2
DEFAULT_OUTPUT_TOKENS = 500
_MAX_INPUT_ERRORS = 20
_ITEM_KEYS = {"id", "prompt", "system", "metadata"}


class BatchInputError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("\n".join(errors))


class _ValidatedItems(list[dict[str, Any]]):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[bytes] = []


def new_job_id() -> str:
    return f"batch-{uuid.uuid4().hex[:8]}"


def batch_dir(data_dir: Path, job_id: str) -> Path:
    if not JOB_ID_PATTERN.fullmatch(job_id):
        raise ValueError(f"invalid batch job ID: {job_id!r}")
    return data_dir / "batches" / job_id


def _invalid_constant(value: str) -> NoReturn:
    raise ValueError(f"non-JSON constant {value}")


def _item_errors(item: dict[str, Any], seen: set[str]) -> Iterator[str]:
    item_id = item.get("id")
    if not isinstance(item_id, str) or not item_id.strip():
        yield "id must be a non-blank string"
    elif item_id in seen:
        yield f"duplicate id {item_id!r}"
    else:
        seen.add(item_id)
    prompt = item.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        yield "prompt must be a non-blank string"
    if "system" in item and not isinstance(item["system"], str):
        yield "system must be a string"
    for key in item:
        if key not in _ITEM_KEYS:
            yield f"unknown key {key!r}"


def read_items(path: Path) -> list[dict[str, Any]]:
    """Validate physical JSONL lines and retain the bytes that passed validation."""
    items = _ValidatedItems()
    seen: set[str] = set()
    errors: list[str] = []
    with path.open("rb") as source:
        for number, raw in enumerate(source, 1):
            if not raw.strip():
                continue
            try:
                item = json.loads(raw.decode("utf-8"), parse_constant=_invalid_constant)
            except (ValueError, RecursionError) as exc:
                problems = [f"invalid JSON: {exc}"]
            else:
                problems = (
                    list(islice(_item_errors(item, seen), _MAX_INPUT_ERRORS - len(errors)))
                    if isinstance(item, dict)
                    else ["expected an object"]
                )
                if not problems:
                    items.append(item)
                    items.lines.append(raw)
            errors.extend(f"line {number}: {problem}" for problem in problems)
            if len(errors) == _MAX_INPUT_ERRORS:
                break
    if errors:
        raise BatchInputError(errors)
    if not items:
        raise BatchInputError(["line 1: no items"])
    return items


def snapshot_items(
    data_dir: Path, job_id: str, items: list[dict[str, Any]], system_text: str | None
) -> Path:
    """Create the job directory exclusively and freeze the validated input."""
    directory = batch_dir(data_dir, job_id)
    directory.mkdir(parents=True)
    items_path = directory / "items.jsonl"
    try:
        with items_path.open("wb") as output:
            if isinstance(items, _ValidatedItems):
                output.writelines(items.lines)
            else:
                for item in items:
                    output.write((json.dumps(item, allow_nan=False) + "\n").encode("utf-8"))
        if system_text is not None:
            (directory / "system.txt").write_bytes(system_text.encode("utf-8"))
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return items_path
