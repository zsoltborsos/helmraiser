"""Conservative cleanup of run worktrees and discarded review fix refs."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Any

from helmraiser.ledger.db import TERMINAL_RUN_STATUSES, Ledger
from helmraiser.loop import blinding
from helmraiser.loop.discarded_fixes import FIX_GIT_NO_HOOKS, FIX_REF_NAMESPACE
from helmraiser.pipeline.worktree import WorktreeManager
from helmraiser.task.project import worktree_manager


def clean_worktrees(
    ledger: Ledger,
    *,
    config: dict[str, Any],
    project: Path | None = None,
    dry_run: bool = False,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Remove only clean, registered failed/aborted trees; always keep branches."""
    now = time.time() if now is None else now
    days = config.get("cleanup", {}).get("failed_after_days", 7)
    runs = ledger.list_runs()
    landed: dict[str, float] = {}
    for row in runs:
        if row["status"] == "landed":
            task_id = str(row["task_id"])
            landed[task_id] = max(landed.get(task_id, float("-inf")), row["started_at"])

    groups: dict[str, list[dict[str, Any]]] = {}
    for row in runs:
        if row["status"] not in ("failed", "aborted") or not row["worktree_path"]:
            continue
        path = Path(row["project"])
        if project is not None and path.expanduser().resolve() != project.expanduser().resolve():
            continue
        if not path.is_dir():
            continue
        if landed.get(row["task_id"], float("-inf")) > row["started_at"]:
            reason = "superseded"
        elif (
            days is not None
            and row["ended_at"] is not None
            and row["ended_at"] < now - days * 86400
        ):
            reason = "age"
        else:
            continue
        entry = {
            key: row[key]
            for key in ("run_id", "task_id", "project", "worktree_path", "branch_name")
        }
        entry.update(reason=reason, action="kept", detail=None)
        groups.setdefault(str(path), []).append(entry)

    results: list[dict[str, Any]] = []
    for project_name, entries in groups.items():
        try:
            manager = worktree_manager(Path(project_name))
        except Exception as exc:
            for entry in entries:
                entry["detail"] = str(exc)
            results.extend(entries)
            continue
        for entry in entries:
            run_id = entry["run_id"]
            topic_id = entry["task_id"].rsplit(":", 1)[-1]
            try:
                info = manager.get_info(topic_id, run_id)
                if info is None:
                    continue
                status = manager._git(
                    "status", "--porcelain", "--untracked-files=all", cwd=Path(info["path"])
                ).stdout
            except Exception as exc:
                entry["detail"] = str(exc)
                results.append(entry)
                continue
            results.append(entry)
            if status.strip():
                count = len([line for line in status.splitlines() if line.strip()])
                entry["detail"] = f"dirty: {count} paths"
                continue
            if dry_run:
                entry["action"] = "would_remove"
                continue
            try:
                with manager._finalization_lock():
                    current = ledger.get_run(run_id)
                    if current is None or current["status"] not in ("failed", "aborted"):
                        status_name = current["status"] if current else "missing"
                        entry["detail"] = f"status changed: {status_name}"
                        continue
                    manager.discard(topic_id, run_id)
            except (RuntimeError, subprocess.CalledProcessError, OSError) as exc:
                entry["detail"] = str(exc)
                continue
            entry["action"] = "removed"
            # Do not disguise an event-write failure as a failed removal.
            ledger.append_event(
                run_id,
                "helmraiser",
                "worktree_cleaned",
                {key: entry[key] for key in ("reason", "worktree_path", "branch_name")},
            )
    return sorted(results, key=lambda entry: (entry["project"], entry["run_id"]))


def _fix_ref_git(manager: WorktreeManager, operation: str, *args: str) -> tuple[str, str | None]:
    """Return output for internal use only; diagnostics never include Git's output or OIDs."""
    try:
        result = manager._git(*FIX_GIT_NO_HOOKS, operation, *args, timeout=60, check=False)
    except Exception as exc:
        error = exc.__cause__ or exc
        if isinstance(error, subprocess.TimeoutExpired):
            return "", f"git {operation} timed out"
        return "", f"git {operation} failed ({type(error).__name__})"
    if result.returncode != 0:
        return "", f"git {operation} exited with status {result.returncode}"
    return result.stdout, None


def clean_discarded_fixes(
    ledger: Ledger,
    *,
    config: dict[str, Any],
    project: Path | None = None,
    dry_run: bool = False,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Expire local fix refs only for known terminal runs past the retention cutoff."""
    days = config.get("cleanup", {}).get("failed_after_days", 7)
    if days is None:
        return []
    cutoff = (time.time() if now is None else now) - days * 86400
    selected = project.expanduser().resolve() if project is not None else None

    def eligible(row: dict[str, Any]) -> bool:
        return (
            row["status"] in TERMINAL_RUN_STATUSES
            and row["ended_at"] is not None
            and row["ended_at"] < cutoff
        )

    groups: dict[str, set[str]] = {}
    for row in ledger.list_runs():
        if eligible(row):
            path = Path(row["project"]).expanduser()
            if selected is None or path.resolve() == selected:
                groups.setdefault(row["project"], set()).add(row["run_id"])

    results: list[dict[str, Any]] = []
    prefix = f"{FIX_REF_NAMESPACE}/"
    for project_name, run_ids in sorted(groups.items()):
        error: str | None
        try:
            path = Path(project_name).expanduser()
            path.stat()
            manager = WorktreeManager(path)
        except FileNotFoundError:
            continue  # The ledger keeps runs after the project checkout is removed.
        except (OSError, RuntimeError, ValueError) as exc:
            error = f"project checkout unavailable ({type(exc).__name__})"
        else:
            root, error = _fix_ref_git(manager, "rev-parse", "--show-toplevel")
            if error is None and Path(root.rstrip("\n")) != manager.codebase_dir:
                # Git can discover an enclosing repository if the checkout disappeared.
                error = "project is not the Git checkout root"
            if error is None:
                listing, error = _fix_ref_git(
                    manager,
                    "for-each-ref",
                    "--format=%(refname)%00%(objectname)%00%(symref)",
                    prefix,
                )
        if error is not None:
            results.append({"project": project_name, "refs": [], "detail": error})
            continue

        by_run: dict[str, list[dict[str, Any]]] = {}
        hidden: dict[str, bool] = {}
        for line in sorted(listing.split("\n")):
            ref, sep, values = line.partition("\0")
            if not sep or not ref.startswith(prefix):
                continue
            oid, sep, target = values.partition("\0")
            run_id, _, name = ref.removeprefix(prefix).partition("/")
            if not sep or not oid or target or run_id not in run_ids or not name or "/" in name:
                continue
            if run_id not in hidden:
                hidden[run_id] = blinding.blinded(ledger, run_id)
            entry = {
                "ref": blinding.HIDDEN if hidden[run_id] else ref,
                "action": "would_remove" if dry_run else "kept",
                "detail": None,
            }
            by_run.setdefault(run_id, []).append(entry)
            if dry_run:
                continue
            current = ledger.get_run(run_id)
            if current is None or current["project"] != project_name or not eligible(current):
                entry["detail"] = "run no longer eligible"
                continue
            _, error = _fix_ref_git(manager, "update-ref", "--no-deref", "-d", ref, oid)
            if error is not None:
                entry["detail"] = error
            else:
                entry["action"] = "removed"
        results.extend(
            {"project": project_name, "run_id": run_id, "refs": refs}
            for run_id, refs in sorted(by_run.items())
        )
    return results


def discard_landed_worktree(ledger: Ledger, row: dict[str, Any]) -> dict[str, Any]:
    """Remove the clean worktree of a run just recorded as landed outside Helmraiser.

    The sweep above only looks at failed and aborted runs, so nothing else would ever
    remove it. As there, a dirty tree is kept, removal never forces, and the branch stays.
    Returns ``{action: removed|kept|absent, path, detail}``; never raises.
    """
    run_id = str(row["run_id"])
    result: dict[str, Any] = {"action": "absent", "path": row["worktree_path"], "detail": None}
    topic_id = str(row["task_id"]).rsplit(":", 1)[-1]
    try:
        manager = worktree_manager(Path(str(row["project"])))
        info = manager.get_info(topic_id, run_id)
        if info is None:
            return result
        result["action"] = "kept"
        dirty = manager._git(
            "status", "--porcelain", "--untracked-files=all", cwd=Path(info["path"])
        ).stdout
        if dirty.strip():
            count = len([line for line in dirty.splitlines() if line.strip()])
            result["detail"] = f"dirty: {count} paths"
            return result
        with manager._finalization_lock():
            manager.discard(topic_id, run_id)
    except (RuntimeError, subprocess.SubprocessError, OSError, ValueError) as exc:
        result["detail"] = str(exc)
        return result
    result["action"] = "removed"
    ledger.append_event(
        run_id,
        "helmraiser",
        "worktree_cleaned",
        {
            "reason": "landed_outside",
            "worktree_path": str(row["worktree_path"]),
            "branch_name": row["branch_name"],
        },
    )
    return result
