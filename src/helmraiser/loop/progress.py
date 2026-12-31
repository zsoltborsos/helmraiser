"""Read-only project progress from the ledger and the primary checkout."""

from __future__ import annotations

import math
import os
import re
import shlex
import stat
import subprocess
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, date, datetime
from hashlib import sha256
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from helmraiser.ledger.db import TERMINAL_RUN_STATUSES, Ledger
from helmraiser.ledger.rundir import RunDir
from helmraiser.loop.budget import recorded_run_estimate
from helmraiser.loop.report import parse_since
from helmraiser.pipeline.run_identity import resolve_run_id
from helmraiser.utils.markdown import parse_frontmatter

if TYPE_CHECKING:
    from helmraiser.loop.structure_change import (
        StructureCache,
        StructureResult,
        StructureUnavailable,
        _FileChange,
    )

_SCOUT_SOURCES = ("scout", "auto")
_LANDING_EVENTS = ("land", "rework_requested", "landed_outside")
_OID = re.compile(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?")
_SHORTSTAT = re.compile(
    rb"(\d+) files? changed(?:, (\d+) insertions?\(\+\))?(?:, (\d+) deletions?\(-\))?"
)
_TASK_HEADING = re.compile(r"^#{2,4}[ \t]+(T-[0-9]+)(?=[ \t:])(.+)$")
_TASK_FIELD = re.compile(r"(?m)^-[ \t]+(?:(Status|Summary):|\*\*(Status|Summary):\*\*)([^\n]*)$")
_ISSUE_HEADING = re.compile(r"^#{2,4}[ \t]+(KI-[0-9]+)(?=[ \t:]|$)(.*)$")
_ISSUE_STATUS = re.compile(r"(?m)^-[ \t]+(?:Status:|\*\*Status:\*\*)[ \t]*(\S[^\n]*)$")


class _Commit(NamedTuple):
    sha: str
    timestamp: int
    subject: str
    is_merge: bool


class _RunCommits(NamedTuple):
    base: str | None
    head: str | None
    reviewed: str | None


class ProgressProjectError(ValueError):
    """The project's committed progress data cannot be read."""


def progress_projects(
    ledger: Ledger, *, now: float, scope: Callable[[str], bool] | None = None
) -> list[str]:
    """Select recent projects by their stored keys, which may be symlinks."""
    projects = (
        ledger._get_conn()
        .execute(
            "SELECT DISTINCT project FROM tasks WHERE updated_at BETWEEN ? AND ? ORDER BY project",
            (now - 30 * 86400, now),
        )
        .fetchall()
    )
    return [project for (project,) in projects if scope is None or scope(project)]


def daily_progress_path(reports: Path, project: str, day: date) -> Path:
    suffix = sha256(project.encode("utf-8")).hexdigest()[:8]
    return reports / f"{Path(project).name}-{suffix}" / f"daily-{day.isoformat()}.html"


def _run_git(project: Path, *args: str, input_data: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", *args],
        cwd=project,
        env={**os.environ, "LC_ALL": "C", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"},
        input=input_data,
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout


def _git(project: Path, *args: str, input_data: bytes | None = None) -> bytes | None:
    try:
        return _run_git(project, *args, input_data=input_data)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _branch_attached(project: Path, *, strict: bool) -> bool:
    try:
        _run_git(project, "symbolic-ref", "--quiet", "HEAD")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        # symbolic-ref exits 1 for a non-symbolic HEAD, not for operational failures.
        if not strict or (isinstance(exc, subprocess.CalledProcessError) and exc.returncode == 1):
            return False
        raise ProgressProjectError(
            f"cannot determine Git branch for {project} (git symbolic-ref HEAD)"
        ) from exc
    return True


def _primary_checkout(project: Path) -> Path:
    try:
        output = _git(project.expanduser(), "worktree", "list", "--porcelain", "-z")
        first = (output or b"").split(b"\0", 1)[0]
        if first.startswith(b"worktree "):
            primary = Path(os.fsdecode(first.removeprefix(b"worktree ")))
            if primary.is_absolute():
                primary = primary.resolve(strict=True)
                if _git(primary, "rev-parse", "--show-toplevel") == os.fsencode(primary) + b"\n":
                    return primary
    except (OSError, RuntimeError, ValueError):
        pass
    raise ProgressProjectError(f"cannot use the primary Git checkout for {project}")


def _source(frontmatter: dict[str, Any]) -> str:
    source = frontmatter.get("source")
    if isinstance(source, str) and source.startswith("scout"):
        return "auto" if frontmatter.get("queued_by") == "helmraiser" else "scout"
    return "manual"


def _run_source(ledger_source: str, declaration: dict[str, Any] | None) -> str:
    """Keep ledger attribution unless the run and task disagree about automatic queueing."""
    if not declaration:
        return ledger_source
    run_source = _source(declaration)
    return run_source if "auto" in (run_source, ledger_source) else ledger_source


def _goal(body: str) -> str:
    heading = re.search(r"(?m)^##[ \t]+Goal[ \t]*\r?$", body)
    if heading is None:
        return ""
    paragraph = []
    for line in body[heading.end() :].strip().splitlines():
        line = line.strip()
        if not line or re.match(r"^#{1,6}(?:\s|$)", line):
            break
        paragraph.append(line)
    goal = " ".join(paragraph)
    if len(goal) <= 400:
        return goal
    prefix = goal[:400]
    if not goal[400].isspace() and not prefix[-1].isspace():
        words = prefix.rsplit(maxsplit=1)
        prefix = words[0] if len(words) == 2 else ""
    return prefix.rstrip() + "…"


def _proved_tests(verify: object) -> list[str]:
    if not isinstance(verify, list):
        return []
    marker = "MUTANT SURVIVED:"
    names = []
    for step in verify:
        if not isinstance(step, Mapping) or step.get("red_on_base") is not True:
            continue
        output = step.get("red_output")
        if isinstance(output, str) and output.startswith(marker):
            if name := output.removeprefix(marker).strip():
                names.append(name)
    return list(dict.fromkeys(names))


def _run_frontmatter(run_id: str, data_dir: Path) -> dict[str, Any] | None:
    """Return None for a missing snapshot and an empty mapping for an unusable one."""
    try:
        run_id = resolve_run_id(run_id)
    except ValueError:
        return None

    snapshot = RunDir(run_id, data_dir).task_md
    try:
        mode = snapshot.lstat().st_mode
    except FileNotFoundError:
        return None
    except OSError:
        return {}
    if not stat.S_ISREG(mode):
        return {}
    try:
        parsed = parse_frontmatter(snapshot.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return {}
    return cast(dict[str, Any], parsed["frontmatter"])


def _landed_at(run: dict[str, Any], events: list[dict[str, Any]]) -> float | None:
    if run["status"] != "landed":
        return None
    if run["delivery"] == "pr":
        last = next((e for e in reversed(events) if e["type"] in _LANDING_EVENTS), None)
        if last is not None and (
            last["type"] == "landed_outside"
            or (last["type"] == "land" and last["payload"].get("result") == "merged")
        ):
            return float(last["ts"])
        return None
    # record-landed keeps the failed or aborted run's original end time.
    outside = next((e for e in reversed(events) if e["type"] == "landed_outside"), None)
    timestamp = outside["ts"] if outside is not None else run["ended_at"]
    return float(timestamp) if timestamp is not None else None


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=UTC).isoformat()


def _draft_timestamp(value: object) -> float | None:
    # YAML can decode an unquoted timestamp before we see it.
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if isinstance(value, datetime):
            return (value if value.tzinfo is not None else value.replace(tzinfo=UTC)).timestamp()
    except (ValueError, OverflowError):
        pass
    return None


def _draft_summary(
    tasks: Iterable[dict[str, Any]], queue_sources: dict[str, str], cutoff: float, now: float
) -> tuple[dict[str, int], dict[str, list[dict[str, Any]]]]:
    proposed = queued = queued_automatically = auto_closed_count = 0
    transitions: dict[str, list[tuple[float, str, dict[str, Any]]]] = {
        "reported": [],
        "dropped": [],
    }
    for task in tasks:
        source = task["source"]
        if task["queued_at"] is not None and cutoff <= task["queued_at"] <= now:
            queue_source = queue_sources.get(task["task_id"], source)
            if queue_source == "auto":
                queued_automatically += 1
            elif queue_source == "scout":
                queued += 1
        if source not in _SCOUT_SOURCES:
            continue
        proposed += cutoff <= task["created_at"] <= now
        frontmatter = task["frontmatter"]
        reported_at = _draft_timestamp(frontmatter.get("reported_at"))
        if reported_at is not None and cutoff <= reported_at <= now:
            transitions["reported"].append(
                (
                    reported_at,
                    task["task_id"],
                    {
                        "task_id": task["task_id"],
                        "title": task["title"],
                        "reason": str(frontmatter.get("report_reason") or ""),
                        "promote_command": f"helmraiser drafts promote {shlex.quote(task['task_id'])}",
                    },
                )
            )
        dropped_at = _draft_timestamp(frontmatter.get("dropped_at"))
        if dropped_at is not None and cutoff <= dropped_at <= now:
            drop_class = frontmatter.get("drop_class")
            auto_closed = frontmatter.get("closed_by") == "helmraiser"
            auto_closed_count += auto_closed
            transitions["dropped"].append(
                (
                    dropped_at,
                    task["task_id"],
                    {
                        "task_id": task["task_id"],
                        "title": task["title"],
                        "class": str(drop_class) if drop_class is not None else None,
                        "reason": str(frontmatter.get("drop_reason") or ""),
                        "auto_closed": auto_closed,
                    },
                )
            )
    counts = {
        "drafts_proposed": proposed,
        "drafts_queued_by_hand": queued,
        "drafts_queued_automatically": queued_automatically,
        "drafts_reported": len(transitions["reported"]),
        "drafts_dropped": len(transitions["dropped"]) - auto_closed_count,
        "drafts_auto_closed": auto_closed_count,
    }
    drafts = {
        kind: [row for _, _, row in sorted(rows, key=lambda item: (-item[0], item[1]))]
        for kind, rows in transitions.items()
    }
    return counts, drafts


def _auto_queue_refusals(
    scout_ids: Iterable[str],
    tasks: Mapping[str, dict[str, Any]],
    queued_by_triage: set[str],
    data_dir: Path,
) -> dict[str, list[dict[str, str]]]:
    from helmraiser.loop.scout_auto import is_temporary_auto_queue_refusal, read_auto_queue_record

    rows: dict[str, list[dict[str, str]]] = {"left_for_a_person": [], "waiting_for_a_turn": []}
    seen: set[str] = set()
    for scout_id in scout_ids:
        for item in read_auto_queue_record(data_dir, scout_id):
            task_id, reason = item["task_id"], item["reason"]
            if item["queued"] or task_id in seen:
                continue
            task = tasks.get(task_id)
            if task is None or task["status"] != "draft":
                continue
            key = (
                "waiting_for_a_turn"
                if task_id in queued_by_triage and is_temporary_auto_queue_refusal(reason)
                else "left_for_a_person"
            )
            rows[key].append({"task_id": task_id, "title": task["title"], "reason": reason})
            seen.add(task_id)
    return rows


def drafts_without_landings(data: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Display draft decisions only when the task did not land in this window."""
    landed_ids = {run["task_id"] for run in data["landed"]}
    return {
        kind: [draft for draft in data["drafts"][kind] if draft["task_id"] not in landed_ids]
        for kind in ("reported", "dropped")
    }


def _triage_totals(
    ledger: Ledger, project: str, cutoff: float, now: float
) -> dict[str, int | float]:
    if not ledger.triage_available:
        return {"triage_sessions": 0, "triage_cost_usd": 0.0}
    count, cost = (
        ledger._get_conn()
        .execute(
            "SELECT COUNT(*), COALESCE(SUM(cost_usd), 0) FROM triage_sessions "
            "WHERE project = ? AND started_at BETWEEN ? AND ?",
            (project, cutoff, now),
        )
        .fetchone()
    )
    return {"triage_sessions": int(count), "triage_cost_usd": round(float(cost), 4)}


def _cost_by_source(
    spend_rows: Iterable[dict[str, Any]], sources: dict[str, str], cutoff: float, now: float
) -> dict[str, float]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in spend_rows:
        grouped[row["run_id"]].append(row)

    totals = {"manual": 0.0, "scout": 0.0, "auto": 0.0}
    for run_id, rows in grouped.items():
        source = sources[run_id]
        first = rows[0]
        plan_cost = float(first["plan_cost_usd"] or 0.0)
        if cutoff <= first["run_started_at"] <= now:
            totals[source] += plan_cost
        iteration_total = 0.0
        for row in rows:
            if row["n"] is None:
                continue
            cost = float(row["iteration_cost_usd"] or 0.0)
            iteration_total += cost  # Even out-of-window iterations reduce the remainder.
            ended = row["iteration_ended_at"]
            timestamp = ended if ended is not None else row["iteration_started_at"]
            if cutoff <= timestamp <= now:
                totals[source] += cost
        latest = rows[-1]  # spend_rows orders iterations by n.
        if latest["n"] is not None and latest["iteration_ended_at"] is None:
            timestamp = latest["iteration_started_at"]
        else:
            ended = first["run_ended_at"]
            timestamp = ended if ended is not None else first["run_started_at"]
        remainder = float(first["run_cost_usd"] or 0.0) - iteration_total - plan_cost
        if remainder > 0 and cutoff <= timestamp <= now:
            totals[source] += remainder
    return {source: round(total, 4) for source, total in totals.items()}


def _oid(value: object) -> str | None:
    return value.lower() if isinstance(value, str) and _OID.fullmatch(value) else None


def _discarded_iteration_numbers(ledger: Ledger, run_id: str) -> set[int]:
    """Find iterations whose commits were rolled back with an abandoned review round."""
    open_round: int | None = None
    pending: set[int] = set()
    discarded: set[int] = set()
    for event in ledger.events(
        run_id,
        types=("review_feedback", "verify_result", "review_verdict", "review_round_abandoned"),
    ):
        if event["source"] != "helmraiser":
            continue
        kind, payload = event["type"], event["payload"]
        if kind == "review_feedback":
            number = payload.get("round")
            open_round = number if type(number) is int else None
            pending.clear()
        elif kind == "verify_result":
            n = payload.get("n")
            if type(n) is int:
                # A retry can record verify again for the same iteration row.
                discarded.discard(n)
                if open_round is not None:
                    pending.add(n)
        elif kind == "review_round_abandoned":
            number = payload.get("round")
            if type(number) is int and number == open_round:
                discarded.update(pending)
                open_round = None
                pending.clear()
        elif kind == "review_verdict":
            open_round = None
            pending.clear()
    return discarded


def _last_iteration_commit(ledger: Ledger, run_id: str) -> str | None:
    discarded = _discarded_iteration_numbers(ledger, run_id)
    rows = ledger._get_conn().execute(
        "SELECT n, commit_sha FROM iterations WHERE run_id = ? AND commit_sha IS NOT NULL "
        "ORDER BY n DESC",
        (run_id,),
    )
    return next((_oid(sha) for n, sha in rows if n not in discarded), None)


def _recorded_run_commits(ledger: Ledger, run: dict[str, Any]) -> _RunCommits:
    return _RunCommits(
        _oid(run["base_commit"]),
        _oid(run["head_commit"]),
        _last_iteration_commit(ledger, run["run_id"]),
    )


def _own_commit_range(project: Path, commits: _RunCommits) -> tuple[str, str] | None:
    base, head, reviewed = commits
    if base and reviewed:
        output = _git(project, "merge-base", base, reviewed)
        if output and (merge_base := _oid(output.decode("ascii", errors="replace").strip())):
            return merge_base, reviewed
    return (base, head) if base and head else None


def _shortstat(project: Path, commits: tuple[str, str] | None) -> dict[str, int | None]:
    counts: tuple[int | None, ...] = (None, None, None)
    if commits is not None:
        output = _git(
            project,
            "diff",
            "--shortstat",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            *commits,
            "--",
        )
        if output is not None:
            if not output.strip():
                counts = (0, 0, 0)
            elif match := _SHORTSTAT.fullmatch(output.strip()):
                counts = tuple(int(value or 0) for value in match.groups())
    return dict(zip(("files_changed", "insertions", "deletions"), counts, strict=True))


def _structure_for_range(
    project: Path, commits: tuple[str, str] | None, cache: StructureCache
) -> StructureResult:
    if commits is None:
        return {"unavailable": "run commit range is missing"}
    key = (project, *commits)
    if key not in cache:
        from helmraiser.loop.structure_change import compare_structure

        cache[key] = compare_structure(project, *commits)
    return cache[key]


def _history(project: Path, head: str, *, strict: bool = False) -> list[_Commit]:
    output = _git(
        project,
        "log",
        "--no-show-signature",
        "--encoding=UTF-8",
        "-z",
        "--format=%H%x00%ct%x00%s%x00%P",
        head,
        "--",
    )
    if not output:
        if strict:
            raise ProgressProjectError(f"cannot read Git history for {project}")
        return []
    fields = output.removesuffix(b"\0").decode("utf-8", errors="replace").split("\0")
    try:
        history = []
        for sha, timestamp, subject, parents in zip(
            fields[::4], fields[1::4], fields[2::4], fields[3::4], strict=True
        ):
            parent_ids = parents.split()
            if strict and (_oid(sha) is None or any(_oid(parent) is None for parent in parent_ids)):
                raise ValueError("invalid commit ID")
            history.append(_Commit(sha, int(timestamp), subject, len(parent_ids) > 1))
        return history
    except ValueError as exc:
        if strict:
            raise ProgressProjectError(f"cannot parse Git history for {project}") from exc
        return []


def _patch_ids(project: Path, *revisions: str, no_walk: bool = False) -> dict[str, str]:
    patches = _git(
        project,
        "log",
        "--format=commit %H",
        "--patch",
        "--root",
        "--no-diff-merges",
        "--no-show-signature",
        "--no-notes",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        "--no-renames",
        "--full-index",
        "--binary",
        *(["--no-walk=unsorted"] if no_walk else []),
        *revisions,
        "--",
    )
    if not patches:
        return {}
    output = _git(project, "patch-id", "--stable", input_data=patches)
    ids = {}
    for line in (output or b"").decode("ascii", errors="replace").splitlines():
        fields = line.split()
        if len(fields) == 2 and (patch_id := _oid(fields[0])) and (sha := _oid(fields[1])):
            ids[sha] = patch_id
    return ids


def _other_commits(
    project: Path,
    candidates: list[_Commit],
    delivered_ranges: set[tuple[str, str]],
    recorded_heads: set[str],
) -> list[dict[str, str]]:
    matched = {
        commit.sha for commit in candidates if commit.is_merge and commit.sha in recorded_heads
    }
    ordinary = [commit.sha for commit in candidates if not commit.is_merge]
    if ordinary:
        delivered_patches = {
            patch_id
            for base, tip in sorted(delivered_ranges)
            for patch_id in _patch_ids(project, f"{base}..{tip}").values()
        }
        if delivered_patches:
            for batch in batched(ordinary, 128):
                matched.update(
                    sha
                    for sha, patch_id in _patch_ids(project, *batch, no_walk=True).items()
                    if patch_id in delivered_patches
                )
    return [
        {"sha": commit.sha, "subject": commit.subject, "committed_at": _iso(commit.timestamp)}
        for commit in sorted(candidates, key=lambda commit: (commit.timestamp, commit.sha))
        if commit.sha not in matched
    ]


def _heading_title(tail: str) -> str:
    title = tail.lstrip(" \t")
    if title and title[0] in "—–-:":
        title = title[1:].lstrip(" \t")
    return title


def _task_heading(line: str) -> tuple[str, str] | None:
    if match := _TASK_HEADING.fullmatch(line.rstrip()):
        task_id, tail = match.groups()
        if title := _heading_title(tail):
            return task_id, title
    return None


def _parse_tasks(text: str) -> dict[str, dict[str, str]] | None:
    tasks = {}
    for line in text.splitlines():
        if heading := _task_heading(line):
            task_id, title = heading
            tasks[task_id] = {"id": task_id, "title": title}
    return tasks or None


def _parse_task_states(text: str) -> dict[str, dict[str, str]]:
    tasks = {}
    for section in re.split(r"(?m)(?=^ {0,3}#{1,6}(?:[ \t]|$))", text):
        heading, _, body = section.partition("\n")
        if parsed := _task_heading(heading):
            task_id, title = parsed
            task = {"id": task_id, "title": title}
            for field in _TASK_FIELD.finditer(body):
                task.setdefault((field[1] or field[2]).lower(), field[3].strip())
            tasks[task_id] = task
    return tasks


def _parse_issues(text: str) -> dict[str, dict[str, str]] | None:
    issues = {}
    for section in re.split(r"(?m)(?=^#{1,6}[ \t]+)", text):
        heading, _, body = section.partition("\n")
        match = _ISSUE_HEADING.fullmatch(heading.rstrip())
        status = _ISSUE_STATUS.search(body)
        if match and status:
            issue_id, tail = match.groups()
            issues[issue_id] = {
                "id": issue_id,
                "title": _heading_title(tail),
                "status": status[1].strip(),
            }
    return issues or None


def _read_plan_file(
    project: Path,
    revision: str | None,
    path: str,
    parse: Callable[[str], dict[str, dict[str, str]] | None],
    *,
    missing_as_empty: bool = False,
) -> dict[str, dict[str, str]] | None:
    if revision is None:
        return {}  # No baseline commit.
    contents = _git(project, "show", f"{revision}:{path}")
    if contents is None:
        # Only a genuinely absent file is treated as empty, not an unreadable file.
        if missing_as_empty and _git(project, "ls-tree", revision, "--", path) == b"":
            return {}
        return None
    try:
        return parse(contents.decode("utf-8"))
    except UnicodeDecodeError:
        return None


def _plan_revisions(
    history: list[_Commit], cutoff: float, through: float
) -> tuple[str | None, str | None]:
    end = max(
        (commit for commit in history if commit.timestamp <= through),
        key=lambda commit: commit.timestamp,
        default=None,
    )
    baseline = max(
        (commit for commit in history if commit.timestamp < cutoff),
        key=lambda commit: commit.timestamp,
        default=None,
    )
    return baseline.sha if baseline else None, end.sha if end else None


def _newly_waiting_tasks(
    project: Path, revisions: tuple[str | None, str | None]
) -> list[dict[str, str]]:
    before, after = (
        _read_plan_file(project, sha, "TASKS.md", _parse_task_states, missing_as_empty=True)
        for sha in revisions
    )
    if before is None or after is None:
        raise ProgressProjectError(f"cannot read committed TASKS.md for {project}")
    return [
        {key: after[task_id][key] for key in ("id", "title", "summary") if after[task_id].get(key)}
        for task_id in sorted(after, key=lambda key: (int(key.split("-")[1]), key))
        if after[task_id].get("status") == "waiting"
        and before.get(task_id, {}).get("status") != "waiting"
    ]


def _plan_changes(
    project: Path, revisions: tuple[str | None, str | None]
) -> dict[str, dict[str, list[dict[str, str]]]]:
    previous, end = revisions
    if end is None:
        return {}
    plan = {}
    for category, path, parse in (
        ("tasks", "TASKS.md", _parse_tasks),
        ("known_issues", "docs/known-issues.md", _parse_issues),
    ):
        after = _read_plan_file(project, end, path, parse)
        if after is None:
            continue
        before = _read_plan_file(project, previous, path, parse, missing_as_empty=True)
        if before is None:
            continue
        ordered_ids = sorted(
            before.keys() | after.keys(), key=lambda key: (int(key.split("-")[1]), key)
        )
        added = [after[key] for key in ordered_ids if key in after and key not in before]
        if category == "tasks":
            removed = [before[key] for key in ordered_ids if key in before and key not in after]
            if added or removed:
                plan[category] = {"added": added, "removed": removed}
        else:
            changed = [
                {
                    "id": key,
                    "title": after[key]["title"],
                    "old_status": before[key]["status"],
                    "new_status": after[key]["status"],
                }
                for key in ordered_ids
                if key in before and key in after and before[key]["status"] != after[key]["status"]
            ]
            if added or changed:
                plan[category] = {"opened": added, "status_changed": changed}
    return plan


def build_progress(
    ledger: Ledger,
    project: Path | str,
    *,
    since: str = "24h",
    now: float | None = None,
    live: bool = True,
    trend_only: bool = False,
    include_waiting_tasks: bool = False,
    structure_cache: StructureCache | None = None,
) -> dict[str, Any]:
    """Summarize a UTC window; historical windows exclude the end and current in-flight runs.

    For a historical trend row, return only the ledger headline and landings, without
    triage or Git details. This subset is not a renderable report. Only a full historical
    report can opt in to newly waiting tasks from the committed plan.
    """
    from helmraiser.loop.stats import _triage_summary

    if trend_only and live:
        raise ValueError("trend rows require a historical window")
    if include_waiting_tasks and (live or trend_only):
        raise ValueError("waiting tasks require a full historical report")
    now = time.time() if now is None else now
    cutoff = now - parse_since(since)
    through = now if live else math.nextafter(now, -math.inf)
    window = {"since": since, "from": _iso(cutoff), "to": _iso(now)}
    primary = None if trend_only else _primary_checkout(Path(project))
    # The writer selects registered keys, including symlinks to a checkout shared by other keys.
    project_key = str(primary) if live else str(project)
    landed: list[tuple[float, dict[str, Any]]] = []
    run_commits: dict[str, _RunCommits] = {}
    in_flight: list[dict[str, Any]] = []
    first_queued_runs: dict[str, str] = {}
    run_tasks: dict[str, dict[str, Any]] = {}
    queued_by_triage: set[str] = set()
    with ledger.read_snapshot():
        tasks = {}
        for task in ledger.list_tasks(project=project_key):
            parsed = parse_frontmatter(task["snapshot"])
            tasks[task["task_id"]] = {
                **task,
                "title": task["title"] or task["task_id"],
                "frontmatter": parsed["frontmatter"],
                "source": _source(parsed["frontmatter"]),
                "why": "" if trend_only else _goal(parsed["body"]),
            }
        event_types = (
            _LANDING_EVENTS
            if trend_only
            else (*_LANDING_EVENTS, "review_feedback", "structure_note", "run_start")
        )
        runs = ledger.list_runs(project=project_key)
        for run in sorted(runs, key=lambda r: (-r["started_at"], r["run_id"])):
            run_id, task_id, status = run["run_id"], run["task_id"], run["status"]
            task_data = tasks.get(task_id) or {"title": task_id, "source": "manual", "why": ""}
            run_tasks[run_id] = task_data
            queued_at = task_data.get("queued_at")
            # Re-intake can keep the original timestamp. Check its first run
            # for automatic queueing, not a later retry.
            if (
                queued_at is not None
                and cutoff <= queued_at <= through
                and queued_at <= run["started_at"]
            ):
                first_queued_runs[task_id] = run_id  # Newest runs are visited first.
            entry = {"run_id": run_id, "title": task_data["title"]}
            if live and status not in TERMINAL_RUN_STATUSES:
                pending = ledger.pending_approval(run_id)
                in_flight.append(
                    {**entry, "status": status, "pending": pending and pending["kind"]}
                )
            elif status == "landed":
                events = ledger.events(run_id, types=event_types)
                timestamp = _landed_at(run, events)
                if timestamp is None:
                    continue
                if not trend_only:
                    run_commits[run_id] = _recorded_run_commits(ledger, run)
                if not cutoff <= timestamp <= through:
                    continue
                if not trend_only:
                    from helmraiser.loop.structure_note import latest_structure_note

                    estimate = recorded_run_estimate(events)
                    entry.update(
                        task_id=task_id,
                        landed_at=_iso(timestamp),
                        why=task_data["why"],
                        cost_usd=round(float(run["cost_usd"] or 0.0), 4),
                        estimate_usd=estimate.cost_usd if estimate is not None else None,
                        review_rounds=sum(e["type"] == "review_feedback" for e in events),
                        pr_url=run["pr_url"],
                        structure_note=latest_structure_note(events),
                    )
                landed.append((timestamp, entry))
        spend_rows = [row for row in ledger.spend_rows(cutoff) if row["run_id"] in run_tasks]
        if not trend_only:
            triage_totals = _triage_totals(ledger, project_key, cutoff, through)
            triage_rows = _triage_summary(ledger, project_key, float("-inf"), through)
            scouts = (
                ledger._get_conn()
                .execute(
                    "SELECT id FROM scouts WHERE project = ? AND ended_at BETWEEN ? AND ? "
                    "ORDER BY ended_at DESC, id ASC",
                    (project_key, cutoff, through),
                )
                .fetchall()
            )
            if scouts and ledger.triage_available:
                # Current decisions, including decisions made after a dated page's window.
                queued_by_triage = {
                    task_id
                    for (task_id,) in ledger._get_conn().execute(
                        "SELECT tasks.task_id FROM tasks JOIN triage_decisions USING (task_id) "
                        "WHERE tasks.project = ? AND tasks.status = 'draft' AND decision = 'queue'",
                        (project_key,),
                    )
                }

    # Read each needed run declaration once, after releasing the ledger snapshot.
    visible_runs = [entry for _, entry in landed] + in_flight
    source_ids = (
        {row["run_id"] for row in spend_rows}
        | {entry["run_id"] for entry in visible_runs}
        | set(first_queued_runs.values())
    )
    declarations = {
        run_id: _run_frontmatter(run_id, ledger.db_path.parent) for run_id in source_ids
    }
    sources = {
        run_id: _run_source(run_tasks[run_id]["source"], declaration)
        for run_id, declaration in declarations.items()
    }
    for entry in visible_runs:
        entry["source"] = sources[entry["run_id"]]
    queue_sources = {task_id: sources[run_id] for task_id, run_id in first_queued_runs.items()}
    draft_counts, drafts = _draft_summary(tasks.values(), queue_sources, cutoff, through)
    headline = {
        **draft_counts,
        "runs_landed": len(landed),
        **({"runs_in_flight": len(in_flight)} if live else {}),
        "cost_by_source_usd": _cost_by_source(spend_rows, sources, cutoff, through),
    }
    if primary is None:
        return {"headline": headline, "landed": [entry for _, entry in landed]}
    drafts.update(
        _auto_queue_refusals(
            (scout_id for (scout_id,) in scouts), tasks, queued_by_triage, ledger.db_path.parent
        )
    )

    # Git reads also happen outside the ledger snapshot.
    output = _git(primary, "rev-parse", "--verify", "HEAD^{commit}")
    if live:
        head = output.decode("ascii").strip() if output else None
    else:
        head = _oid((output or b"").decode("ascii", errors="replace").strip())
        if head is None:
            raise ProgressProjectError(f"cannot resolve Git HEAD for {project}")
    history = _history(primary, head, strict=not live) if head else []
    attached = _branch_attached(primary, strict=not live)
    candidates = (
        [commit for commit in history if cutoff <= commit.timestamp <= through] if attached else []
    )
    # Historical landings are needed only for patch attribution to branch commits.
    displayed_ids = {entry["run_id"] for _, entry in landed}
    needed_ids = (
        run_commits.keys() if any(not commit.is_merge for commit in candidates) else displayed_ids
    )
    own_ranges = {run_id: _own_commit_range(primary, run_commits[run_id]) for run_id in needed_ids}
    landed.sort(key=lambda item: (-item[0], item[1]["run_id"]))
    cache = {} if structure_cache is None else structure_cache
    landed_rows = []
    for _, entry in landed:
        run_id = entry["run_id"]
        commits = own_ranges[run_id]
        frontmatter = declarations[run_id]
        if frontmatter is None:
            frontmatter = run_tasks[run_id].get("frontmatter", {})
        landed_rows.append(
            {
                **entry,
                **_shortstat(primary, commits),
                "proved": _proved_tests(frontmatter.get("verify")),
                "structure": _structure_for_range(primary, commits, cache),
            }
        )
    other_commits = _other_commits(
        primary,
        candidates,
        {commits for commits in own_ranges.values() if commits is not None},
        {commits.head for commits in run_commits.values() if commits.head is not None},
    )
    revisions = _plan_revisions(history, cutoff, through)
    return {
        "project": project_key,
        "window": window,
        "headline": {**headline, **triage_totals},
        "landed": landed_rows,
        **({"in_flight": in_flight} if live else {}),
        "drafts": drafts,
        "other_commits": other_commits,
        "plan": _plan_changes(primary, revisions),
        **(
            {"waiting_tasks": _newly_waiting_tasks(primary, revisions)}
            if include_waiting_tasks
            else {}
        ),
        # Keep shadow verdicts blind: expose only aggregate numbers.
        "triage": (
            {
                key: triage_rows[0][key]
                for key in ("decided", "agreed", "agreement_rate", "gate_held", "queue_on_wrong")
            }
            if triage_rows
            else None
        ),
    }


def proved_line(run: dict[str, Any]) -> str:
    if not (names := run.get("proved")):
        return ""
    label = (
        "Test that now fails when its behaviour breaks: "
        if len(names) == 1
        else "Tests that now fail when their behaviour breaks: "
    )
    return label + "; ".join(f'"{name}"' for name in names)


def structure_lines(run: dict[str, Any]) -> list[str]:
    """Format the same plain structure facts for the text and HTML reports."""
    change: StructureResult = run.get("structure")
    if change is None:
        return []
    if "unavailable" in change:
        reason = cast("StructureUnavailable", change)["unavailable"]
        return [f"Structure unavailable: {reason}"]
    lines = []
    for link in change["links_added"]:
        line = f"New connection: {link['from']['name']} → {link['to']['name']}"
        if link["mutual"]:
            line += " — these two now depend on each other"
        lines.append(line)
    lines.extend(
        f"Connection removed: {link['from']['name']} → {link['to']['name']}"
        for link in change["links_removed"]
    )
    lines.extend(f"New dependency: {name}" for name in change["dependencies_added"])

    def file_label(row: _FileChange) -> str:
        path, part = row["path"], row["part"]
        return (
            f"{path if path.isprintable() else repr(path)} [{part['name'] if part else 'unplaced'}]"
        )

    for label, files in (
        ("New files", change["files_added"]),
        ("Files removed", change["files_removed"]),
    ):
        if files:
            line = f"{label}: " + ", ".join(map(file_label, files[:5]))
            if len(files) > 5:
                line += f", and {len(files) - 5} more"
            lines.append(line)
    return lines


def landed_cost_text(run: dict[str, Any]) -> str:
    cost = f"${run['cost_usd']:.4f}"
    estimate = run.get("estimate_usd")
    return cost if estimate is None else f"{cost} (estimated ${estimate:.2f})"


def render_progress(data: dict[str, Any]) -> str:
    """Render the report without terminal markup or empty sections."""
    h = data["headline"]
    window = data["window"]
    spend = ", ".join(f"{source} ${cost:.4f}" for source, cost in h["cost_by_source_usd"].items())
    lines = [
        f"{data['project']} ({window['since']}: {window['from']} to {window['to']}) | "
        f"Drafts: {h['drafts_proposed']} proposed, {h['drafts_queued_by_hand']} queued by hand, "
        f"{h['drafts_queued_automatically']} queued automatically, "
        f"{h['drafts_reported']} reported, {h['drafts_dropped']} dropped, "
        f"{h['drafts_auto_closed']} closed automatically | "
        f"Runs: {h['runs_landed']} landed, {h['runs_in_flight']} in flight | "
        f"Run spend: {spend} | Triage: {h['triage_sessions']} sessions, ${h['triage_cost_usd']:.4f}"
    ]
    if data["landed"]:
        lines += ["", "Landed"]
        for run in data["landed"]:
            diff = (
                f"files changed: {run['files_changed']}, +{run['insertions']}/-{run['deletions']}"
                if run["files_changed"] is not None
                else "diff unavailable"
            )
            lines.append(
                f"- [{run['source']}] {run['title']} ({run['run_id']}) — "
                f"{landed_cost_text(run)}, review rounds: {run['review_rounds']}, {diff}"
            )
            if run["why"]:
                lines.append(f"  Why: {run['why']}")
            if run["pr_url"]:
                lines.append(f"  PR: {run['pr_url']}")
            if proof := proved_line(run):
                lines.append(f"  {proof}")
            if note := run.get("structure_note"):
                lines.extend((f"  {note['title']}", f"  {note['text']}"))
            lines.extend(f"  {line}" for line in structure_lines(run))
    if data["in_flight"]:
        lines += ["", "In flight"]
        for run in data["in_flight"]:
            pending = f"; pending {run['pending']} approval" if run["pending"] else ""
            lines.append(
                f"- [{run['source']}] {run['title']} ({run['run_id']}) — {run['status']}{pending}"
            )
    if data["drafts"]["reported"]:
        lines += ["", "Reported"]
        for draft in data["drafts"]["reported"]:
            lines += [f"- {draft['title']} — {draft['reason']}", f"  {draft['promote_command']}"]
    if data["drafts"]["dropped"]:
        lines += ["", "Dropped"]
        for draft in data["drafts"]["dropped"]:
            label = f" ({draft['class']})" if draft["class"] else ""
            if draft["auto_closed"]:
                label += " (closed automatically)"
            lines.append(f"- {draft['title']}{label} — {draft['reason']}")
    for key, heading in (
        ("waiting_for_a_turn", "Waiting for its turn"),
        ("left_for_a_person", "Left for a person"),
    ):
        if rows := data["drafts"][key]:
            lines += ["", heading]
            lines.extend(f"- {draft['title']} — {draft['reason']}" for draft in rows)
    if data["other_commits"]:
        lines += ["", "Other commits"]
        lines.extend(
            f"- {commit['sha'][:12]} {commit['subject']}" for commit in data["other_commits"]
        )
    if data["plan"]:
        lines += ["", "Plan"]
        tasks = data["plan"].get("tasks", {})
        for change in ("added", "removed"):
            lines.extend(
                f"- {change}: {task['id']} {task['title']}" for task in tasks.get(change, [])
            )
        issues = data["plan"].get("known_issues", {})
        lines.extend(
            f"- opened: {issue['id']} {issue['title']} ({issue['status']})"
            for issue in issues.get("opened", [])
        )
        lines.extend(
            f"- {issue['id']} {issue['title']}: {issue['old_status']} -> {issue['new_status']}"
            for issue in issues.get("status_changed", [])
        )
    if (triage := data["triage"]) is not None:
        rate = "n/a" if triage["agreement_rate"] is None else f"{triage['agreement_rate']:.1%}"
        lines += [
            "",
            "Triage",
            f"Triage agreement to date: {triage['agreed']}/{triage['decided']} ({rate}); "
            f"gate held: {triage['gate_held']}; queue on wrong: {triage['queue_on_wrong']}",
        ]
    return "\n".join(lines)
