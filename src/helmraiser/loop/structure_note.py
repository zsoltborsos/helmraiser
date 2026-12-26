"""Checked explanations and before/after pictures for landed structure changes."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from string import Template
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict, cast
from unicodedata import category

if TYPE_CHECKING:
    from helmraiser.ledger.db import Ledger, ProjectScope
    from helmraiser.loop.structure_change import StructureChange, StructureUnavailable
    from helmraiser.pi.protocol import PiAdapter, PiEvent, PiSessionResult
    from helmraiser.task.model import ModelSpec


class StructureNoteError(ValueError):
    """A refused note request or an invalid reply, safe to show to the owner."""


class _NoteNotReady(StructureNoteError):
    """The run is not yet a merged, unblinded landing."""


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


def _string(value: object, path: str, requested_limit: int | None = None) -> str:
    if not isinstance(value, str):
        raise StructureNoteError(f"{path}: expected a string")
    if any(category(char) in {"Cc", "Cf", "Cs"} for char in value):
        raise StructureNoteError(f"{path}: control character or unpaired surrogate")
    if requested_limit is not None:
        accepted_limit = requested_limit * 3 // 2
        length = len(value)
        if length > accepted_limit:
            raise StructureNoteError(f"{path}: at most {accepted_limit} characters, got {length}")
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


def _require_unblinded(ledger: Ledger, run_id: str) -> None:
    from helmraiser.loop.blinding import blinded

    if blinded(ledger, run_id):
        raise _NoteNotReady("cannot write a structure note for an unpicked pair")


def _eligible_change(ledger: Ledger, run_id: str) -> _EligibleChange | None:
    from helmraiser.loop.progress import (
        _LANDING_EVENTS,
        _landed_at,
        _own_commit_range,
        _primary_checkout,
        _recorded_run_commits,
    )
    from helmraiser.loop.structure_change import compare_structure

    with ledger.read_snapshot():
        run = ledger.get_run(run_id)
        if run is None:
            raise StructureNoteError("unknown run ID")
        _require_unblinded(ledger, run_id)
        if _landed_at(run, ledger.events(run_id, types=_LANDING_EVENTS)) is None:
            if run["status"] == "landed" and run["delivery"] == "pr":
                raise _NoteNotReady("the run's pull request is not merged yet")
            raise _NoteNotReady("structure notes require a landed run")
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
        reason = cast("StructureUnavailable", structure)["unavailable"]
        raise StructureNoteError(f"structure unavailable: {reason}")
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
    env_raw = task["frontmatter"].get("env") or {}
    if not isinstance(env_raw, dict):
        raise StructureNoteError("invalid task snapshot environment")
    # Match the task loader's coercion without loading checkout defaults.
    env = {str(name): str(value) for name, value in env_raw.items()}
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


class _AttemptUsage(TypedDict):
    model: str
    cost_usd: float
    tokens_in: int
    tokens_out: int


class _Succeeded(_AttemptUsage):
    outcome: Literal["succeeded"]
    note: StructureNote


_FailureKind = Literal["quota", "interrupted"]


class _Failed(TypedDict):
    outcome: Literal["failed"]
    error: str
    failure_kind: NotRequired[_FailureKind]


class _FailedAttempt(_Failed, _AttemptUsage):
    pass


class _Skipped(TypedDict):
    outcome: Literal["skipped"]
    reason: str


class _NoteWriteInterrupted(KeyboardInterrupt):
    """Stop the pass while retaining the outcome of the interrupted write."""

    def __init__(self, payload: _Succeeded | _Failed):
        self.payload = payload


def _interrupted_failure() -> _Failed:
    return {"outcome": "failed", "error": "interrupted", "failure_kind": "interrupted"}


def _validate_note_config(config: dict[str, Any]) -> None:
    for key in ("profiles", "subscriptions", "isolation"):
        if not isinstance(config.get(key, {}), dict):
            raise StructureNoteError(f"{key} must be a mapping in Helmraiser configuration")


def generate_structure_note(
    ledger: Ledger,
    run_id: str,
    *,
    config: dict[str, Any] | None = None,
    adapter: PiAdapter | None = None,
) -> _Succeeded | _FailedAttempt | _Skipped:
    """Make at most one guarded Pi attempt and save its outcome on the landed run."""
    from helmraiser.config import load_config
    from helmraiser.loop.preflight import interrupt_on_sigterm

    with interrupt_on_sigterm():
        eligible = _eligible_change(ledger, run_id)
        if eligible is None:
            return {"outcome": "skipped", "reason": "no structure change"}
        config = load_config() if config is None else config
        _validate_note_config(config)
        return _generate_eligible_note(ledger, run_id, eligible, config, adapter)


def _generate_eligible_note(
    ledger: Ledger,
    run_id: str,
    eligible: _EligibleChange,
    config: dict[str, Any],
    adapter: PiAdapter | None,
    *,
    on_attempt: Callable[[], None] | None = None,
) -> _Succeeded | _FailedAttempt | _Skipped:
    from helmraiser.config import models_not_configured_message
    from helmraiser.loop import spend
    from helmraiser.task.loader import profile_models

    model = profile_models(eligible.checkout, config).get("review")
    if model is None:
        raise StructureNoteError(models_not_configured_message(("review",)))
    provider = spend.provider(model.render())
    now = time.time()
    if provider in ledger.provider_holds(now, prune_expired=False):
        return _provider_held(provider)
    usage = spend.usage(ledger, config, now, live=spend.live_for(ledger, config, now))
    if block := spend.batch_stop_block(usage, config, provider):
        window = block["reason"].rsplit(":", 1)[1]
        return {
            "outcome": "skipped",
            "reason": f"review provider {provider} is at or above stop_at ({window})",
        }
    prompt = _build_prompt(eligible)
    if adapter is None:
        from helmraiser.loop.intake import intake_wrapper
        from helmraiser.pi.adapter import PiJsonAdapter

        adapter = PiJsonAdapter(
            pi_bin=str(config.get("pi_bin", "pi")), argv_wrapper=intake_wrapper(config)
        )
    return _run_note_session(
        ledger, run_id, model, provider, prompt, adapter, on_attempt=on_attempt
    )


def _provider_held(provider: str) -> _Skipped:
    return {"outcome": "skipped", "reason": f"review provider {provider} is held"}


def _session_error(result: PiSessionResult) -> str:
    # Provider and protocol diagnostics can contain model output. Do not copy
    # them into note events (or print them via the command's error response).
    if result.timed_out:
        return "pi structure note timed out"
    return {
        "aborted": "interrupted",
        "contract": "pi_contract: pi returned unreadable assistant usage",
        "protocol": "pi structure note protocol error",
        "quota": "pi structure note provider quota reached",
        "sandbox": "pi structure note sandbox failed",
        "timeout": "pi structure note timed out",
    }.get(result.error_kind or "", "pi structure note session failed")


def _run_note_session(
    ledger: Ledger,
    run_id: str,
    model: ModelSpec,
    provider: str,
    prompt: str,
    adapter: PiAdapter,
    *,
    on_attempt: Callable[[], None] | None = None,
) -> _Succeeded | _FailedAttempt | _Skipped:
    from helmraiser.loop.budget import PAUSE_SECONDS
    from helmraiser.loop.intake import IntakeSandboxError
    from helmraiser.pi.directives import STRUCTURE_NOTE_DIRECTIVE
    from helmraiser.pi.events import is_assistant_message_end, usage_of, usage_readable
    from helmraiser.pi.protocol import PiRequest, Usage

    attempt_id = str(uuid.uuid4())
    usage = Usage()
    attempted = False
    result: PiSessionResult | None = None
    checked: StructureNote | None = None
    error = "pi structure note session failed"
    failure_kind: _FailureKind | None = None

    async def on_event(event: PiEvent) -> None:
        nonlocal usage
        if is_assistant_message_end(event):
            raw = event.raw["message"].get("usage")
            if usage_readable(raw):
                part = usage_of(raw)
                usage = Usage(
                    usage.tokens_in + part.tokens_in,
                    usage.tokens_out + part.tokens_out,
                    usage.cost_usd + part.cost_usd,
                )

    async def call(request: PiRequest) -> PiSessionResult:
        nonlocal attempted
        if on_attempt is not None:
            on_attempt()
        attempted = True
        return await adapter.run(request, on_event, attempt_id)

    try:
        with TemporaryDirectory(prefix="helmraiser-structure-note-") as temporary:
            root = Path(temporary)
            cwd, sessions = root / "cwd", root / "run" / "sessions"
            cwd.mkdir()
            sessions.mkdir(parents=True)
            directive = sessions.parent / "system.md"
            directive.write_text(STRUCTURE_NOTE_DIRECTIVE, encoding="utf-8")
            request = PiRequest(
                prompt=prompt,
                session_id=attempt_id,
                model=model,
                cwd=cwd,
                session_dir=sessions,
                system_prompt_replace=directive,
                tools=(),
                no_session=True,
                context_files=False,
                extra_args=("--no-skills",),
                timeout_s=300,
                stage="structure_note",
            )
            _require_unblinded(ledger, run_id)
            if provider in ledger.provider_holds(time.time(), prune_expired=False):
                return _provider_held(provider)
            result = asyncio.run(call(request))
            usage = result.usage
        if result.ok:
            try:
                checked = parse_structure_note(result.final_text)
            except StructureNoteError as exc:
                error = str(exc)
        else:
            error = _session_error(result)
            if not result.timed_out:
                if result.error_kind == "quota":
                    failure_kind = "quota"
                elif result.error_kind == "aborted":
                    failure_kind = "interrupted"
    except (KeyboardInterrupt, asyncio.CancelledError):
        if not attempted:
            raise
        checked = None
        error = "interrupted"
        failure_kind = "interrupted"
    except IntakeSandboxError as exc:
        if not attempted:
            raise
        error = str(exc)
    except Exception:
        if not attempted:
            raise
        # A raised adapter error may include prompt or reply text.

    totals: _AttemptUsage = {
        "model": model.render(),
        "cost_usd": usage.cost_usd,
        "tokens_in": usage.tokens_in,
        "tokens_out": usage.tokens_out,
    }
    payload: _Succeeded | _FailedAttempt
    if checked is None:
        payload = {**totals, "outcome": "failed", "error": error}
        if failure_kind is not None:
            payload["failure_kind"] = failure_kind
    else:
        payload = {**totals, "outcome": "succeeded", "note": checked}
    interrupted: _FailedAttempt = {**totals, **_interrupted_failure()}
    try:
        if result is not None and not result.ok:
            if result.error_kind == "quota":
                ledger.hold_provider(provider, time.time() + PAUSE_SECONDS, result.error_message)
            elif result.error_kind == "contract":
                ledger.pause_queue(
                    "pi broke the JSON usage contract (structure note); "
                    "fix Helmraiser, then run helmraiser queue resume"
                )
    except (KeyboardInterrupt, asyncio.CancelledError):
        ledger._get_conn().rollback()
        payload = interrupted
    finally:
        _save_note_attempt(ledger, run_id, attempt_id, payload, interrupted)
    return payload


def _save_note_attempt(
    ledger: Ledger,
    run_id: str,
    attempt_id: str,
    payload: _Succeeded | _Failed,
    interrupted: _Failed,
) -> None:
    def append(event: _Succeeded | _Failed) -> None:
        ledger.append_event(
            run_id, "helmraiser", "structure_note", dict(event), session_id=attempt_id
        )

    try:
        append(payload)
    except (KeyboardInterrupt, asyncio.CancelledError):
        # An interrupted SQLite call can leave a transaction open, or have
        # committed before Python received the signal. Keep exactly one event.
        conn = ledger._get_conn()
        recovered: _Succeeded | _Failed = interrupted
        try:
            conn.rollback()
            saved = conn.execute(
                "SELECT 1 FROM run_events "
                "WHERE run_id = ? AND type = 'structure_note' AND session_id = ?",
                (run_id, attempt_id),
            ).fetchone()
            if saved is None:
                append(interrupted)
            else:
                recovered = payload
        except (Exception, KeyboardInterrupt, asyncio.CancelledError):
            conn.rollback()
            interrupted["error"] = "interrupted; could not confirm the structure note was recorded"
        raise _NoteWriteInterrupted(recovered) from None
    except Exception:
        if payload["outcome"] != "failed" or payload.get("failure_kind") != "interrupted":
            raise
        # Even if the event could not be saved, a pending pass must stop.
        payload["error"] = "interrupted; could not record the structure note failure"


def _current_note_events(events: Sequence[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for event in reversed(events):
        if event.get("type") == "rework_requested":
            break
        if event.get("type") == "structure_note":
            yield event


def latest_structure_note(events: Sequence[dict[str, Any]]) -> StructureNote | None:
    """Return the latest checked success since rework, given ascending-ID ledger events."""
    for event in _current_note_events(events):
        payload = event.get("payload")
        if not isinstance(payload, dict) or payload.get("outcome") != "succeeded":
            continue
        try:
            return validate_structure_note(payload.get("note"))
        except StructureNoteError:
            continue
    return None


def _counted_note_failures(events: Sequence[dict[str, Any]]) -> int:
    count = 0
    for event in _current_note_events(events):
        payload = event.get("payload")
        if (
            isinstance(payload, dict)
            and payload.get("outcome") == "failed"
            and payload.get("failure_kind") not in ("quota", "interrupted")
        ):
            count += 1
    return count


def _require_pending_note(ledger: Ledger, run_id: str) -> None:
    # Decode only notes from the current landing. A broken row must not hide a
    # checked success or prevent later preparation failures from counting.
    events = []
    unreadable = False
    with closing(
        ledger._get_conn().execute(
            "SELECT type, payload FROM run_events WHERE run_id = ? "
            "AND type IN ('structure_note', 'rework_requested') ORDER BY id DESC",
            (run_id,),
        )
    ) as rows:
        for kind, raw in rows:
            if kind == "rework_requested":
                break
            try:
                events.append({"type": kind, "payload": json.loads(raw)})
            except (ValueError, TypeError, RecursionError):
                unreadable = True
    events.reverse()
    if latest_structure_note(events) is not None or _counted_note_failures(events) >= 2:
        raise _NoteNotReady("the run no longer needs a pending structure note")
    if unreadable:
        raise StructureNoteError("cannot read the run's structure note history")


@dataclass(frozen=True)
class _PendingCandidate:
    run_id: str
    project: str
    landed_at: float


def _pending_candidates(
    ledger: Ledger, scope: ProjectScope, *, now: float
) -> list[_PendingCandidate]:
    from helmraiser.loop.blinding import blinded
    from helmraiser.loop.progress import _LANDING_EVENTS, _landed_at

    candidates = []
    with ledger.read_snapshot():
        projects = {
            project
            for (project,) in ledger._get_conn().execute("SELECT DISTINCT project FROM tasks")
            if scope.matches(project)
        }
        for run in ledger.list_runs(status="landed"):
            project = run["project"]
            if project not in projects:
                continue
            run_id = run["run_id"]
            try:
                landed_at = _landed_at(run, ledger.events(run_id, types=_LANDING_EVENTS))
            except (ValueError, TypeError, AttributeError, RecursionError):
                continue  # An unreadable landing history cannot establish a landing time.
            if landed_at is None or not now - 8 * 86400 <= landed_at <= now:
                continue
            if blinded(ledger, run_id):
                continue
            try:
                _require_pending_note(ledger, run_id)
            except _NoteNotReady:
                continue
            except StructureNoteError:
                pass  # The per-run check reports an unreadable note history.
            candidates.append(_PendingCandidate(run_id, project, landed_at))
    return sorted(
        (candidate for candidate in candidates if Path(candidate.project).is_dir()),
        key=lambda candidate: (-candidate.landed_at, candidate.run_id),
    )


_PENDING_LOCK_TIMEOUT = 600
_PENDING_CALL_LIMIT = 10


@contextmanager
def _pending_lock(ledger: Ledger) -> Iterator[None]:
    path = ledger.db_path.parent / "structure-note-pending.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + _PENDING_LOCK_TIMEOUT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(0.25, remaining))
                if time.monotonic() >= deadline:
                    raise StructureNoteError(
                        "timed out waiting for the pending structure note lock"
                    ) from None
        yield
    finally:
        os.close(fd)  # Keep the file so that every waiter locks the same inode.


def _pending_failure(ledger: Ledger, run_id: str, error: str | None) -> tuple[dict[str, Any], bool]:
    """Record a preparation error or interruption and return the row and stop flag."""
    interrupted = _interrupted_failure()
    payload: _Failed = interrupted if error is None else {"outcome": "failed", "error": error}
    stop = error is None
    try:
        _save_note_attempt(ledger, run_id, str(uuid.uuid4()), payload, interrupted)
        saved = dict(payload)
    except _NoteWriteInterrupted as exc:
        saved = dict(exc.payload)
        stop = True
    except Exception:
        return {"error": "could not record the structure note failure"}, stop
    # A preparation error committed before the signal is still a single-run refusal.
    if saved.get("failure_kind") != "interrupted":
        return {"error": saved["error"]}, stop
    return saved, stop


def generate_pending_structure_notes(
    ledger: Ledger,
    *,
    config: dict[str, Any],
    scope: ProjectScope,
    adapter: PiAdapter | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Fill in missing notes in landing order. Return the rows and whether interrupted."""
    from helmraiser.loop.preflight import interrupt_on_sigterm
    from helmraiser.loop.progress import ProgressProjectError

    notes: list[dict[str, Any]] = []
    attempts = 0

    def on_attempt(run_id: str) -> None:
        nonlocal attempts
        # A manual note can finish while this pass is preparing a prompt.
        _require_pending_note(ledger, run_id)
        attempts += 1

    try:
        with interrupt_on_sigterm(), _pending_lock(ledger):
            _validate_note_config(config)
            for candidate in _pending_candidates(ledger, scope, now=time.time()):
                if attempts >= _PENDING_CALL_LIMIT:
                    break
                run_id = candidate.run_id
                before = attempts
                interrupted = False
                payload: dict[str, Any]
                try:
                    _require_pending_note(ledger, run_id)
                    eligible = _eligible_change(ledger, run_id)
                    if eligible is None:
                        continue
                    result = _generate_eligible_note(
                        ledger,
                        run_id,
                        eligible,
                        config,
                        adapter,
                        on_attempt=partial(on_attempt, run_id),
                    )
                    payload = dict(result)
                    interrupted = payload.get("failure_kind") == "interrupted"
                except _NoteWriteInterrupted as exc:
                    payload = dict(exc.payload)
                    interrupted = True
                except _NoteNotReady:
                    continue
                except (KeyboardInterrupt, asyncio.CancelledError):
                    if attempts == before:
                        payload, interrupted = _pending_failure(ledger, run_id, None)
                    else:
                        payload, interrupted = {"error": "interrupted"}, True
                except Exception as exc:
                    if attempts != before:
                        payload = {"error": "could not finish the structure note attempt"}
                    else:
                        error = (
                            str(exc)
                            if isinstance(exc, (StructureNoteError, ProgressProjectError))
                            else "could not prepare the structure note"
                        )
                        payload, interrupted = _pending_failure(ledger, run_id, error)
                notes.append({"run_id": run_id, "project": candidate.project, **payload})
                if interrupted:
                    return notes, True
    except (KeyboardInterrupt, asyncio.CancelledError):
        return notes, True
    return notes, False
