"""Read-only dashboard aggregates. All ledger reads are bulk, within one snapshot."""

from __future__ import annotations

import math
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple, TypedDict

from helmraiser.config import load_config
from helmraiser.ledger.db import Ledger, pair_loser
from helmraiser.loop.budget import recorded_run_estimate
from helmraiser.loop.reworks import REWORK_TRIPWIRE, coordinator_reworks, is_rebase_only
from helmraiser.loop.scout import (
    DROP_CLASSES,
    ScoutError,
    configured_focus_projects,
    draft_acceptance_scope_hash,
    draft_drop_class,
    head_commit,
    scout_due_at,
)
from helmraiser.loop.scout_lenses import LENSES, scout_lens_settings
from helmraiser.loop.severe import approvals_over_severe
from helmraiser.utils.markdown import parse_frontmatter

WINDOWS = {"24h": 86400, "7d": 604800, "30d": 2592000, "90d": 7776000, "all": None}
_SCOPE_STAGES = ("plan", "implement")
_SCOPE_OUTCOMES = ("approved", "declined", "rejected", "pending", "unknown")


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, UTC).isoformat() if ts is not None else None


def _rate(n: int | float, d: int) -> float | None:
    return round(n / d, 3) if d else None


def _distribution(values: list[float]) -> dict[str, float | None]:
    values = sorted(values)

    def percentile(p: float) -> float | None:
        if not values:
            return None
        pos = (len(values) - 1) * p
        lo = math.floor(pos)
        return values[lo] + (values[math.ceil(pos)] - values[lo]) * (pos - lo)

    return {"median": percentile(0.5), "p90": percentile(0.9)}


def _counts(rows: list[dict[str, Any]], pair_rejected: set[str]) -> dict[str, int]:
    result = dict.fromkeys(
        ("landed", "failed", "aborted", "awaiting_approval", "active", "pair_rejected"), 0
    )
    for row in rows:
        if row["run_id"] in pair_rejected:
            result["pair_rejected"] += 1
        else:
            status = row["status"]
            result[status if status in result else "active"] += 1
    return result


class _ReviewSession(NamedTuple):
    session_id: str | None
    trigger: str
    passed: bool


class _TriggerTotals(TypedDict):
    sessions: int
    cost_usd: float


def _review_sessions(events: list[dict[str, Any]]) -> list[_ReviewSession]:
    sessions: list[_ReviewSession] = []
    pending: str | None = None
    seen = False
    for event in sorted(events, key=lambda e: e["id"]):
        kind, payload = event["type"], event["payload"]
        if kind == "review_feedback" or (kind == "escalated" and payload.get("reason") == "review"):
            pending = "feedback"
        elif kind == "review_round_abandoned" and pending == "feedback":
            pending = None
        elif kind == "rework_requested":
            pending = "rebase" if is_rebase_only(payload) else "rework"
        elif kind == "review_verdict":
            trigger = pending if pending is not None else ("other" if seen else "first")
            sessions.append(
                _ReviewSession(event["session_id"], trigger, payload.get("verdict") == "pass")
            )
            pending = None
            seen = True
    return sessions


def _mean_rounds(rounds: list[int]) -> float | None:
    return round(sum(rounds) / len(rounds), 2) if rounds else None


def _first_pass_rows(groups: dict[str, list[bool]], key: str) -> list[dict[str, Any]]:
    return [
        {
            key: label,
            "reviewed": len(results),
            "passed": sum(results),
            "rate": _rate(sum(results), len(results)),
        }
        for label, results in sorted(groups.items())
    ]


def _review_summary(
    runs: list[dict[str, Any]],
    sessions: dict[str, list[_ReviewSession]],
    session_costs: dict[str, dict[str | None, float]],
) -> dict[str, Any]:
    triggers: dict[str, _TriggerTotals] = {
        k: {"sessions": 0, "cost_usd": 0.0}
        for k in ("first", "feedback", "rework", "rebase", "other")
    }
    rounds: list[int] = []
    projects: dict[str, list[bool]] = defaultdict(list)
    models: dict[str, list[bool]] = defaultdict(list)
    first_passes = 0
    for row in runs:
        rid = row["run_id"]
        reviews = sessions[rid]
        if reviews:
            rounds.append(len(reviews))
            passed = reviews[0].passed
            first_passes += passed
            projects[row["project"]].append(passed)
            model = row["model_review"]
            models[model if model is not None else "unknown"].append(passed)
        costs = session_costs.get(rid, {}).copy()
        for session_id, trigger, _ in reviews:
            triggers[trigger]["sessions"] += 1
            if session_id is not None:
                triggers[trigger]["cost_usd"] += costs.pop(session_id, 0.0)
        # Unmatched costs still count as review spend, but not as additional sessions.
        triggers["other"]["cost_usd"] += sum(costs.values())
    distribution = Counter(str(n) if n < 4 else "4+" for n in rounds)
    return {
        "runs_reviewed": len(rounds),
        "rounds": {
            "mean": _mean_rounds(rounds),
            "distribution": {k: distribution[k] for k in ("1", "2", "3", "4+")},
        },
        "first_pass": {
            "count": first_passes,
            "rate": _rate(first_passes, len(rounds)),
            "by_project": _first_pass_rows(projects, "project"),
            "by_model": _first_pass_rows(models, "model"),
        },
        "by_trigger": triggers,
    }


def _reworks_summary(
    runs: list[dict[str, Any]], events: dict[str, list[dict[str, Any]]]
) -> dict[str, Any]:
    by_count = {k: {"runs": 0, "cost_usd": 0.0} for k in ("0", "1", "2", "3+")}
    rebase_only = {"runs": 0, "requests": 0}
    tripwire_runs = 0
    for run in runs:
        payloads = [
            event["payload"]
            for event in events[run["run_id"]]
            if event["type"] == "rework_requested"
        ]
        count = coordinator_reworks(payloads)
        bucket = by_count[str(count) if count < 3 else "3+"]
        bucket["runs"] += 1
        bucket["cost_usd"] += run["cost_usd"]
        rebases = len(payloads) - count
        if rebases:
            rebase_only["runs"] += 1
            rebase_only["requests"] += rebases
        tripwire_runs += count >= REWORK_TRIPWIRE
    return {
        "by_count": by_count,
        "rebase_only": rebase_only,
        "tripwire": {"threshold": REWORK_TRIPWIRE, "runs": tripwire_runs},
    }


def _scope_requests_summary(
    runs: list[dict[str, Any]],
    events: dict[str, list[dict[str, Any]]],
    approvals: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    zeros = dict.fromkeys(("requests", *_SCOPE_OUTCOMES), 0)
    by_stage = {stage: zeros.copy() for stage in _SCOPE_STAGES}
    total = 0
    for run in runs:
        rid = run["run_id"]
        requests = sorted(
            (e for e in events[rid] if e["type"] == "scope_requested"), key=lambda e: e["id"]
        )
        decisions = sorted(
            (a for a in approvals[rid] if a["kind"] == "scope"), key=lambda a: a["id"]
        )
        total += len(requests)
        # Pair by ordinal because resolving a pending approval changes its timestamp.
        for i, request in enumerate(requests):
            stage = request["stage"] or "unknown"
            row = by_stage.setdefault(stage, zeros.copy())
            decision = decisions[i]["decision"] if i < len(decisions) else "unknown"
            row["requests"] += 1
            row[decision if decision in _SCOPE_OUTCOMES else "unknown"] += 1
    return {"total": total, "by_stage": by_stage}


class _HostUsage(TypedDict):
    host: str
    batches: int
    seconds_total: float
    peak_busy_slots: int
    drop_failures: int


def _peak_busy_slots(intervals: list[tuple[float, float]]) -> int:
    endpoints: list[tuple[float, int]] = []
    for start, end in intervals:
        if start < end:
            endpoints.extend(((start, 1), (end, -1)))
    busy = peak = 0
    # The negative delta sorts first at a tie: touching intervals do not overlap.
    for _, delta in sorted(endpoints):
        busy += delta
        peak = max(peak, busy)
    return peak


def _remote_hosts_summary(
    runs: list[dict[str, Any]], events: dict[str, list[dict[str, Any]]]
) -> dict[str, Any]:
    remote = fallback_local = drop_failures = 0
    durations: dict[str, list[float]] = {"verify": [], "evidence": []}
    fallbacks_by_kind: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    by_host: dict[str, _HostUsage] = {}
    intervals: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for run in runs:
        for event in events.get(run["run_id"], []):
            event_type = event["type"]
            if event_type not in {"host_batch", "host_fallback", "host_drop_failed"}:
                continue
            payload = event["payload"]
            host, kind = payload.get("host"), payload.get("kind")
            row = None
            if host is not None:
                row = by_host.setdefault(
                    host,
                    {
                        "host": host,
                        "batches": 0,
                        "seconds_total": 0.0,
                        "peak_busy_slots": 0,
                        "drop_failures": 0,
                    },
                )
            if event_type == "host_batch":
                remote += 1
                seconds, end = payload["seconds"], event["ts"]
                if kind in durations:
                    durations[kind].append(seconds)
                if row is not None:
                    row["batches"] += 1
                    row["seconds_total"] += seconds
                    intervals[host].append((end - seconds, end))
            elif event_type == "host_fallback":
                fallback_local += 1
                if kind in durations:
                    fallbacks_by_kind[kind] += 1
                reason = (payload.get("reason") or "").split(":", 1)[0].strip() or "unknown"
                reasons[reason] += 1
            else:
                drop_failures += 1
                if row is not None:
                    row["drop_failures"] += 1
    for host, spans in intervals.items():
        by_host[host]["peak_busy_slots"] = _peak_busy_slots(spans)
    return {
        "batches": {"remote": remote, "fallback_local": fallback_local},
        "by_kind": {
            kind: {
                "remote": len(samples),
                "fallback_local": fallbacks_by_kind[kind],
                "seconds": _distribution(samples),
            }
            for kind, samples in durations.items()
        },
        "by_host": [by_host[host] for host in sorted(by_host)],
        "peak_busy_slots": max((row["peak_busy_slots"] for row in by_host.values()), default=0),
        "fallbacks": {"total": fallback_local, "by_reason": dict(reasons)},
        "drop_failures": drop_failures,
    }


def _triage_summary(
    ledger: Ledger, project: str | None, cutoff: float, now: float
) -> list[dict[str, Any]]:
    if not ledger.triage_available:
        return []
    where = "WHERE s.started_at BETWEEN ? AND ?"
    params: tuple[float | str, ...] = (cutoff, now)
    if project is not None:
        where += " AND s.project = ?"
        params += (project,)
    conn = ledger._get_conn()
    sessions = conn.execute(
        "SELECT s.project, COUNT(*) AS sessions, "
        "SUM(s.outcome = 'failed') AS failed_sessions, SUM(s.cost_usd) AS cost_usd "
        f"FROM triage_sessions s {where} GROUP BY s.project",
        params,
    ).fetchall()
    if not sessions:
        return []

    from helmraiser.loop.scout_triage import owner_decision

    decisions = ("queue", "report", "drop")
    by_project: dict[str, dict[str, Any]] = {
        row["project"]: {
            **dict(row),
            "triaged": 0,
            "undecided": 0,
            "decided": 0,
            "agreed": 0,
            "confusion": {f"{triage}->{owner}": 0 for triage in decisions for owner in decisions},
            "queue_on_wrong": 0,
            "gate_held": 0,
            "disagreements": [],
        }
        for row in sessions
    }
    # Each draft keeps only its latest verdict; its session determines cohort membership.
    for row in conn.execute(
        "SELECT s.project, t.task_id, t.title, t.status, t.snapshot, t.queued_at, t.updated_at, "
        "d.decision AS triage_decision, d.reason AS triage_reason "
        "FROM triage_sessions s JOIN triage_decisions d ON d.session_id = s.id "
        f"JOIN tasks t ON t.task_id = d.task_id {where} ORDER BY t.task_id",
        params,
    ):
        summary = by_project[row["project"]]
        summary["triaged"] += 1
        owner = owner_decision(dict(row))
        if owner is None:
            summary["undecided"] += 1
            continue
        triage, decision = row["triage_decision"], owner["decision"]
        summary["confusion"][f"{triage}->{decision}"] += 1
        if triage == "report" and decision == "queue":
            meta = parse_frontmatter(row["snapshot"])["frontmatter"]
            if meta.get("size") != "S" or meta.get("risk") == "high":
                summary["gate_held"] += 1
                continue
        summary["decided"] += 1
        if triage == decision:
            summary["agreed"] += 1
        else:
            summary["disagreements"].append(
                {
                    "task_id": row["task_id"],
                    "title": row["title"],
                    "triage_decision": triage,
                    "triage_reason": row["triage_reason"],
                    "owner_decision": decision,
                    "owner_drop_class": owner["drop_class"],
                    "owner_reason": owner["reason"],
                }
            )
            if triage == "queue" and decision == "drop" and owner["drop_class"] == "wrong":
                summary["queue_on_wrong"] += 1

    for summary in by_project.values():
        summary["agreement_rate"] = _rate(summary["agreed"], summary["decided"])
    return [by_project[proj] for proj in sorted(by_project)]


def _estimates_summary(
    runs: list[dict[str, Any]], events: dict[str, list[dict[str, Any]]]
) -> dict[str, Any]:
    def row(samples: list[tuple[float, float]]) -> dict[str, Any]:
        return {
            "runs": len(samples),
            "estimated_usd": sum((estimate for estimate, _ in samples), 0.0),
            "cost_usd": sum((cost for _, cost in samples), 0.0),
            "cost_to_estimate": _distribution(
                [cost / estimate for estimate, cost in samples if estimate]
            ),
            "over_estimate": sum(cost > estimate for estimate, cost in samples),
        }

    overall: list[tuple[float, float]] = []
    by_size: dict[str, list[tuple[float, float]]] = defaultdict(list)
    by_source: dict[str, list[tuple[float, float]]] = defaultdict(list)
    not_recorded = 0
    for run in runs:
        if run["status"] != "landed":
            continue
        estimate = recorded_run_estimate(events[run["run_id"]])
        if estimate is None:
            not_recorded += 1
            continue
        sample = (estimate.cost_usd, run["cost_usd"])
        overall.append(sample)
        by_size[estimate.size if estimate.size is not None else "none"].append(sample)
        by_source[estimate.source].append(sample)
    return {
        "overall": row(overall),
        "by_size": {size: row(by_size[size]) for size in sorted(by_size)},
        "by_source": {source: row(by_source[source]) for source in sorted(by_source)},
        "not_recorded": not_recorded,
    }


def build_stats(
    ledger: Ledger,
    since: str = "7d",
    project: str | None = None,
    *,
    config: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Return the complete JSON contract, without writing or reading run directories."""
    if since not in WINDOWS:
        raise ValueError("--since must be one of: " + ", ".join(WINDOWS))
    now = time.time() if now is None else now
    config = load_config() if config is None else config
    seconds = WINDOWS[since]
    cutoff = now - seconds if seconds is not None else float("-inf")
    with ledger.read_snapshot():
        all_runs = ledger.list_runs(project=project)
        scouts = ledger.list_scouts(project=project)
        iterations = {r["run_id"]: r for r in ledger.stats_iterations(project)}
        detail = ledger.stats_history(project)
        review_cost_rows = ledger.stats_session_costs(
            project, cutoff if seconds is not None else None
        )
        drafts = ledger.stats_drafts(project)
        idle_marks = {r["scout_id"] for r in ledger.idle_scout_marks(project)}
        idle_seconds = ledger.idle_seconds(
            cutoff if seconds is not None else None, project, now=now
        )
        first_reviews = {r["run_id"]: r["verdict"] for r in ledger.stats_first_reviews(project)}
        settings = scout_lens_settings(config, ledger)
        triage = _triage_summary(ledger, project, cutoff, now)
    by_id = {r["run_id"]: r for r in all_runs}
    pair_rejected: set[str] = set()
    for pair in detail["pairs"]:
        loser = pair_loser(pair, by_id)
        if loser is not None and loser in by_id:
            row = by_id[loser]
            if row["status"] == "failed" and row["failure_reason"] == "rejected":
                pair_rejected.add(loser)
    window_runs = [r for r in all_runs if cutoff <= r["started_at"] <= now]
    runs = [r for r in window_runs if r["run_id"] not in pair_rejected]
    history = [r for r in all_runs if r["run_id"] not in pair_rejected]
    selected_scouts = [s for s in scouts if cutoff <= s["started_at"] <= now]
    approvals: dict[str, list[dict[str, Any]]] = defaultdict(list)
    events: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in detail["approvals"]:
        approvals[row["run_id"]].append(row)
    for row in detail["events"]:
        events[row["run_id"]].append(row)
    sessions = {r["run_id"]: _review_sessions(events[r["run_id"]]) for r in runs}
    earlier: set[str] = set()
    first: set[str] = set()
    latest: dict[str, dict[str, Any]] = {}
    for row in sorted(history, key=lambda r: (r["started_at"], r["run_id"])):
        if row["task_id"] not in earlier:
            first.add(row["run_id"])
        earlier.add(row["task_id"])
        latest[row["task_id"]] = row
    landed_tasks = {r["task_id"] for r in history if r["status"] == "landed"}
    scope = {rid for rid, rows in approvals.items() if any(a["kind"] == "scope" for a in rows)}
    scope.update(
        rid for rid, rows in events.items() if any(e["type"] == "scope_requested" for e in rows)
    )
    rework = {
        rid
        for rid, rows in approvals.items()
        if any(a["kind"] == "merge" and a["decision"] == "rework" for a in rows)
    }
    merge = {
        rid
        for rid, rows in approvals.items()
        if any(a["kind"] == "merge" and a["decision"] != "pending" for a in rows)
    }
    ftr = {
        r["run_id"]
        for r in runs
        if r["status"] == "landed"
        and r["run_id"] in first
        and iterations.get(r["run_id"], {}).get("count") == 1
        and r["run_id"] not in scope | rework
    }
    ids = {r["run_id"] for r in runs}
    counts = _counts(window_runs, pair_rejected)
    failures: dict[str, Any] = {}
    for row in sorted(runs, key=lambda r: (r["started_at"], r["run_id"]), reverse=True):
        if row["status"] not in {"failed", "aborted"}:
            continue
        cls = (row["failure_reason"] or "").split(":", 1)[0].strip() or "unknown"
        entry = failures.setdefault(cls, {"count": 0, "run_ids": []})
        entry["count"] += 1
        if len(entry["run_ids"]) < 3:
            entry["run_ids"].append(row["run_id"])
    active = []
    waits: dict[str, list[float]] = {k: [] for k in ("plan", "scope", "merge")}
    for row in runs:
        rid = row["run_id"]
        ends = sorted(
            (e for e in events[rid] if e["type"] == "run_end"), key=lambda e: (e["ts"], e["id"])
        )
        samples = [e["payload"].get("active_minutes") for e in ends]
        numeric = [v for v in samples if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if row["status"] == "landed" and numeric:
            active.append(sum(numeric))
        waiting = [e for e in ends if e["payload"].get("status") == "awaiting_approval"]
        decisions = sorted(
            (a for a in approvals[rid] if a["decision"] != "pending"),
            key=lambda a: (a["decided_at"], a["id"]),
        )
        used: set[int] = set()
        for i, event in enumerate(waiting):
            stop = waiting[i + 1]["ts"] if i + 1 < len(waiting) else float("inf")
            decision = next(
                (
                    a
                    for a in decisions
                    if a["id"] not in used and event["ts"] <= a["decided_at"] < stop
                ),
                None,
            )
            if decision is not None:
                used.add(decision["id"])
                if decision["kind"] in waits:
                    waits[decision["kind"]].append((decision["decided_at"] - event["ts"]) / 60)
    total = sum(r["cost_usd"] for r in window_runs)
    plan = sum(r["plan_cost_usd"] for r in window_runs)
    implement = sum(iterations.get(r["run_id"], {}).get("cost", 0) for r in window_runs)
    rejected_cost = sum((r["cost_usd"] for r in window_runs if r["run_id"] in pair_rejected), 0.0)
    session_costs: dict[str, dict[str | None, float]] = defaultdict(dict)
    for row in review_cost_rows:
        session_costs[row["run_id"]][row["session_id"]] = row["cost_usd"]
    review_costs = {rid: sum(costs.values(), 0.0) for rid, costs in session_costs.items()}
    review_cost = sum((review_costs.get(r["run_id"], 0.0) for r in window_runs), 0.0)
    focus = {str(p) for p in configured_focus_projects(config)}
    projects = {project} if project is not None else focus | {s["project"] for s in scouts}
    by_scout: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for draft in drafts:
        by_scout[draft["scout_id"]].append(draft)

    def ever_queued(d: dict[str, Any]) -> bool:
        return d["status"] == "queued" or d["task_id"] in latest

    def outcome(d: dict[str, Any]) -> str:
        if d["status"] == "reported":
            return "reported"
        task = d["task_id"]
        if task in landed_tasks:
            return "landed"
        if d["status"] == "dropped":
            return "dropped"
        if task in latest and latest[task]["status"] in {"failed", "aborted"}:
            return "failed"
        return "queued" if ever_queued(d) else "pending"

    def draft_funnel(
        ds: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        outcomes: Counter[str] = Counter()
        dropped_by_class = dict.fromkeys((*DROP_CLASSES, "unclassified"), 0)
        queued_drafts = []
        for d in ds:
            result = outcome(d)
            outcomes[result] += 1
            if result == "dropped":
                frontmatter = parse_frontmatter(d["snapshot"]).get("frontmatter") or {}
                classification = draft_drop_class(frontmatter)
                dropped_by_class[classification or "unclassified"] += 1
            if ever_queued(d):
                queued_drafts.append(d)
        return (
            {
                **{k: outcomes[k] for k in ("pending", "queued", "landed", "dropped")},
                **({"reported": outcomes["reported"]} if outcomes["reported"] else {}),
                "failed_drafts": outcomes["failed"],
                "dropped_by_class": dropped_by_class,
            },
            queued_drafts,
        )

    grid = []
    for proj in sorted(projects):
        scheduling_error = None
        current_head = None
        try:
            current_head = head_commit(Path(proj))
        except (OSError, RuntimeError, ValueError, ScoutError) as exc:
            scheduling_error = "repository unavailable: " + str(exc).splitlines()[0][:160]
        for lens in LENSES:
            full = [s for s in scouts if s["project"] == proj and s["lens"] == lens]
            cohort = [s for s in selected_scouts if s["project"] == proj and s["lens"] == lens]
            last = max(full, key=lambda s: (s["started_at"], s["id"]), default=None)
            ds = [d for s in cohort for d in by_scout[s["id"]]]
            outcomes, queued_drafts = draft_funnel(ds)
            hashes: Counter[str] = Counter()
            for d in queued_drafts:
                baseline = d["acceptance_scope_sha256"]
                hashes[
                    (
                        "unknown"
                        if baseline is None
                        else (
                            "unchanged"
                            if baseline == draft_acceptance_scope_hash(d["snapshot"])
                            else "changed"
                        )
                    )
                ] += 1
            due = float("-inf")
            if scheduling_error is None:
                due = scout_due_at(
                    Path(proj),
                    ledger,
                    config,
                    lens=lens,
                    scouts=scouts,
                    settings=settings,
                    current_head=current_head,
                )
            grid.append(
                {
                    "project": proj,
                    "lens": lens,
                    "scouts": len(cohort),
                    "succeeded": sum(s["outcome"] == "succeeded" for s in cohort),
                    "failed": sum(s["outcome"] == "failed" for s in cohort),
                    "running": sum(s["outcome"] not in {"succeeded", "failed"} for s in cohort),
                    "drafts_written": len(ds),
                    "cost_usd": sum(s["cost_usd"] for s in cohort),
                    **outcomes,
                    **{"queued_" + k: hashes[k] for k in ("unchanged", "changed", "unknown")},
                    "last_scout_ended_at": _iso(last["ended_at"]) if last else None,
                    "last_scout_ok": last["outcome"] == "succeeded" if last else None,
                    "last_scout_error": last.get("error") or None if last else None,
                    "last_scout_drafts": len(last["drafts_written"]) if last else None,
                    "auto": settings[lens]["auto"],
                    "cooldown_hours": settings[lens]["cooldown_hours"],
                    "next_eligible_at": _iso(due) if math.isfinite(due) else None,
                    "scheduling_error": scheduling_error,
                    "in_focus": proj in focus,
                }
            )

    idle_by_project: dict[str, list[dict[str, Any]]] = defaultdict(list)
    idle_by_lens: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for scout in selected_scouts:
        if scout["id"] in idle_marks:
            idle_by_project[scout["project"]].append(scout)
            idle_by_lens[scout["project"], scout["lens"]].append(scout)

    def idle_totals(cohort: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "idle_scouts": len(cohort),
            "succeeded": sum(s["outcome"] == "succeeded" for s in cohort),
            "failed": sum(s["outcome"] == "failed" for s in cohort),
            "running": sum(s["outcome"] not in {"succeeded", "failed"} for s in cohort),
            "drafts_written": sum(len(by_scout[s["id"]]) for s in cohort),
            "scout_cost_usd": sum((s["cost_usd"] for s in cohort), 0.0),
        }

    idle_projects = focus | idle_by_project.keys() | idle_seconds.keys()
    if project is not None:
        idle_projects &= {project}
    maintenance_projects = [
        {
            "project": proj,
            "idle_hours_available": round(idle_seconds.get(proj, 0.0) / 3600, 2),
            **idle_totals(idle_by_project.get(proj, [])),
        }
        for proj in sorted(idle_projects)
    ]

    first_run: dict[str, str] = {}
    run_costs: dict[str, float] = defaultdict(float)
    if idle_by_lens:
        # Maintenance follows the draft's entire run history, including rejected pair arms.
        for row in sorted(all_runs, key=lambda r: (r["started_at"], r["run_id"])):
            task = row["task_id"]
            first_run.setdefault(task, row["run_id"])
            run_costs[task] += row["cost_usd"]
    first_review_by_task = {task: first_reviews.get(rid) for task, rid in first_run.items()}
    maintenance_lenses = []
    for (proj, lens), cohort in sorted(idle_by_lens.items()):
        ds = [d for s in cohort for d in by_scout[s["id"]]]
        outcomes, queued_drafts = draft_funnel(ds)
        verdicts_for_drafts = [first_review_by_task.get(d["task_id"]) for d in queued_drafts]
        reviewed_drafts = sum(v is not None for v in verdicts_for_drafts)
        passed_drafts = verdicts_for_drafts.count("pass")
        totals = idle_totals(cohort)
        run_cost = sum((run_costs.get(d["task_id"], 0.0) for d in ds), 0.0)
        landed = outcomes["landed"]
        maintenance_lenses.append(
            {
                "project": proj,
                "lens": lens,
                **totals,
                "queued_ever": len(queued_drafts),
                **outcomes,
                "first_review": {
                    "reviewed": reviewed_drafts,
                    "passed": passed_drafts,
                    "rate": _rate(passed_drafts, reviewed_drafts),
                },
                "run_cost_usd": run_cost,
                "cost_per_landed_usd": (
                    (totals["scout_cost_usd"] + run_cost) / landed if landed else None
                ),
            }
        )

    def monday(ts: float) -> datetime:
        dt = datetime.fromtimestamp(ts, UTC)
        return dt.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=dt.weekday())

    start = (
        cutoff
        if seconds is not None
        else min(
            [r["started_at"] for r in window_runs]
            + [s["started_at"] for s in selected_scouts]
            + [now]
        )
    )
    week = max(monday(start), monday(now) - timedelta(weeks=25))
    weekly = []
    while week <= monday(now):
        start_ts, end = week.timestamp(), (week + timedelta(weeks=1)).timestamp()
        cohort_runs = [r for r in window_runs if start_ts <= r["started_at"] < end]
        wr = [r for r in cohort_runs if r["run_id"] not in pair_rejected]
        ws = [s for s in selected_scouts if start_ts <= s["started_at"] < end]
        wd = [d for s in ws for d in by_scout[s["id"]]]
        reviewed = [r["run_id"] for r in wr if sessions[r["run_id"]]]
        weekly.append(
            {
                "week": week.strftime("%G-W%V"),
                "landed": sum(r["status"] == "landed" for r in wr),
                "failed": sum(r["status"] == "failed" for r in wr),
                "pair_rejected": len(cohort_runs) - len(wr),
                "first_time_right_rate": _rate(
                    sum(r["run_id"] in ftr for r in wr), sum(r["status"] == "landed" for r in wr)
                ),
                "review_rounds_per_run": _mean_rounds([len(sessions[rid]) for rid in reviewed]),
                "first_review_pass_rate": _rate(
                    sum(sessions[rid][0].passed for rid in reviewed), len(reviewed)
                ),
                "review_usd_per_run": (
                    sum(review_costs.get(rid, 0.0) for rid in reviewed) / len(reviewed)
                    if reviewed
                    else None
                ),
                "drafts_written": sum(len(s["drafts_written"]) for s in ws),
                "drafts_landed": sum(d["task_id"] in landed_tasks for d in wd),
            }
        )
        week += timedelta(weeks=1)
    verdicts = Counter(r["verdict"] or "none" for r in runs)
    with_note = without_note = 0
    for run in runs:
        rid = run["run_id"]
        reviews = [event for event in events[rid] if event["type"] == "review_verdict"]
        for approval in approvals_over_severe(approvals[rid], reviews):
            if approval["note"] is not None:
                with_note += 1
            else:
                without_note += 1
    return {
        "window": {
            "since": since,
            "since_seconds": seconds,
            "generated_at": _iso(now),
            "project": project,
        },
        "runs": {
            "overall": counts,
            "by_project": [
                {
                    "project": p,
                    **_counts([r for r in window_runs if r["project"] == p], pair_rejected),
                }
                for p in sorted({r["project"] for r in window_runs})
            ],
        },
        "quality": {
            "first_time_right": {"count": len(ftr), "rate": _rate(len(ftr), counts["landed"])},
            "rework_rate": _rate(len(rework & ids), len(merge & ids)),
            "scope_request_rate": _rate(len(scope & ids), len(runs)),
            "retried_tasks": sum(n > 1 for n in Counter(r["task_id"] for r in runs).values()),
            "review_verdicts": {k: verdicts[k] for k in ("pass", "concerns", "uncertain", "none")},
        },
        "review": _review_summary(runs, sessions, session_costs),
        "severe_approvals": {
            "approvals": with_note + without_note,
            "with_note": with_note,
            "without_note": without_note,
        },
        "reworks": _reworks_summary(runs, events),
        "scope_requests": _scope_requests_summary(runs, events, approvals),
        "remote_hosts": _remote_hosts_summary(window_runs, events),
        "failures": dict(sorted(failures.items())),
        "cost": {
            "total_usd": total,
            "plan_usd": plan,
            "implement_usd": implement,
            "review_usd": review_cost,
            "other_usd": max(0, total - plan - implement - review_cost),
            "per_landed_usd": total / counts["landed"] if counts["landed"] else None,
            "pair_rejected_usd": rejected_cost,
        },
        "estimates": _estimates_summary(runs, events),
        "latency": {
            "active_minutes": _distribution(active),
            "approval_wait_minutes": {k: _distribution(v) for k, v in waits.items()},
        },
        "scouts": grid,
        "triage": triage,
        "maintenance": {"projects": maintenance_projects, "lenses": maintenance_lenses},
        "weekly": weekly,
    }


def _percent(rate: float | None) -> str:
    return "-" if rate is None else f"{rate:.0%}"


def _money(usd: float | None) -> str:
    return "-" if usd is None else f"${usd:.2f}"


def _decimal(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


def _format_rate(rate: float | None, count: int, total: int) -> str:
    return f"{_percent(rate)} ({count}/{total})"


def _render_runs(runs: dict[str, Any]) -> list[str]:
    def counts(row: dict[str, Any]) -> str:
        return ", ".join(f"{k}={v}" for k, v in row.items() if k != "project")

    return [
        "Runs: " + counts(runs["overall"]),
        "Runs by project:" if runs["by_project"] else "Runs by project: none",
        *(f"  {row['project']}: {counts(row)}" for row in runs["by_project"]),
    ]


def _render_cost(cost: dict[str, Any]) -> list[str]:
    split = ", ".join(
        f"{k}={_money(cost[k + '_usd'])}" for k in ("plan", "implement", "review", "other")
    )
    return [
        f"Cost: {_money(cost['total_usd'])}",
        "  " + split,
        f"  rejected pair arms={_money(cost['pair_rejected_usd'])} (of total); "
        f"per landed={_money(cost['per_landed_usd'])}",
    ]


def _render_estimates(estimates: dict[str, Any]) -> list[str]:
    overall = estimates["overall"]
    missing = f"not recorded={estimates['not_recorded']}"
    if not overall["runs"]:
        return [f"Estimates: no recorded estimates ({missing})"]

    def row(label: str, values: dict[str, Any]) -> str:
        ratios = values["cost_to_estimate"]
        ratio = (
            f"median {_percent(ratios['median'])} of estimate (p90 {_percent(ratios['p90'])})"
            if ratios["median"] is not None
            else "ratio unavailable"
        )
        return (
            f"{label}: runs={values['runs']}, estimated={_money(values['estimated_usd'])}, "
            f"cost={_money(values['cost_usd'])}, {ratio}, over={values['over_estimate']}"
        )

    return [
        f"Estimates: ({missing})",
        "  " + row("Overall", overall),
        "  By size:",
        *("    " + row(label, values) for label, values in estimates["by_size"].items()),
        "  By source:",
        *("    " + row(label, values) for label, values in estimates["by_source"].items()),
    ]


def _render_review(review: dict[str, Any]) -> list[str]:
    reviewed, first = review["runs_reviewed"], review["first_pass"]
    rounds = review["rounds"]
    distribution = ", ".join(
        f"{k}={_percent(n / reviewed if reviewed else None)}"
        for k, n in rounds["distribution"].items()
    )
    lines = [
        f"Review: reviewed={reviewed}; mean rounds={_decimal(rounds['mean'])}; "
        f"rounds: {distribution}; first-review pass={_format_rate(first['rate'], first['count'], reviewed)}"
    ]
    for key in ("project", "model"):
        rows = first[f"by_{key}"]
        lines.append(f"  First-review pass by {key}:" + ("" if rows else " none"))
        for row in rows:
            lines.append(
                f"    {row[key]}: {_format_rate(row['rate'], row['passed'], row['reviewed'])}"
            )
    lines.append("  Sessions by trigger:")
    for trigger, entry in review["by_trigger"].items():
        lines.append(
            f"    {trigger}: sessions={entry['sessions']}, cost={_money(entry['cost_usd'])}"
        )
    return lines


def _render_severe_approvals(data: dict[str, int]) -> str:
    return (
        f"Severe approvals: total={data['approvals']}, "
        f"with note={data['with_note']}, without note={data['without_note']}"
    )


def _render_reworks(reworks: dict[str, Any]) -> list[str]:
    buckets = ", ".join(
        f"{count}={row['runs']} ({_money(row['cost_usd'])})"
        for count, row in reworks["by_count"].items()
    )
    tripwire = reworks["tripwire"]
    return [
        f"Reworks: coordinator reworks per run: {buckets}; "
        f"rebase-only runs={reworks['rebase_only']['runs']}; "
        f"tripwire (>={tripwire['threshold']}) runs={tripwire['runs']}"
    ]


def _render_scope_requests(scope: dict[str, Any]) -> list[str]:
    lines = [f"Scope requests: total={scope['total']}"]
    if scope["total"]:
        by_stage = scope["by_stage"]
        for stage in (*_SCOPE_STAGES, *sorted(by_stage.keys() - _SCOPE_STAGES)):
            row = by_stage[stage]
            outcomes = ", ".join(f"{decision}={row[decision]}" for decision in _SCOPE_OUTCOMES)
            lines.append(f"  {stage}: requested={row['requests']}, {outcomes}")
    return lines


def _render_remote_hosts(remote: dict[str, Any]) -> list[str]:
    batches = remote["batches"]
    lines = [
        f"Remote hosts: remote={batches['remote']}, fallback-local={batches['fallback_local']}, "
        f"peak busy slots={remote['peak_busy_slots']}, drop failures={remote['drop_failures']}"
    ]
    if batches["remote"] or batches["fallback_local"] or remote["drop_failures"]:
        for row in remote["by_host"]:
            lines.append(
                f"  {row['host']}: batches={row['batches']}, seconds total={_decimal(row['seconds_total'])}, "
                f"peak busy slots={row['peak_busy_slots']}, drop failures={row['drop_failures']}"
            )
        reasons = ", ".join(
            f"{reason}={n}" for reason, n in sorted(remote["fallbacks"]["by_reason"].items())
        )
        lines.append(f"  fallback reasons: {reasons or 'none'}")
    return lines


def _render_failures(failures: dict[str, Any]) -> list[str]:
    if not failures:
        return ["Failures: none"]
    return ["Failures:", *(f"  {cls}: {entry['count']}" for cls, entry in failures.items())]


def _render_quality(quality: dict[str, Any], landed: int) -> list[str]:
    ftr = quality["first_time_right"]
    verdicts = ", ".join(f"{k}={v}" for k, v in quality["review_verdicts"].items())
    return [
        "Quality:",
        f"  first-time-right: {_format_rate(ftr['rate'], ftr['count'], landed)}",
        f"  rework rate: {_percent(quality['rework_rate'])}",
        f"  scope request rate: {_percent(quality['scope_request_rate'])}",
        f"  retried tasks: {quality['retried_tasks']}",
        f"  review verdicts: {verdicts}",
    ]


def _render_latency(latency: dict[str, Any]) -> list[str]:
    def percentiles(row: dict[str, Any]) -> str:
        return f"median={_decimal(row['median'])}, p90={_decimal(row['p90'])}"

    lines = ["Latency (minutes):", f"  active: {percentiles(latency['active_minutes'])}"]
    for kind, row in latency["approval_wait_minutes"].items():
        lines.append(f"  {kind} approval wait: {percentiles(row)}")
    return lines


def _render_weekly(weekly: list[dict[str, Any]]) -> list[str]:
    lines = [
        "Weekly:",
        "  Week     Landed Failed Rejected arms Rounds/run First pass Review $/run",
    ]
    for row in weekly:
        lines.append(
            f"  {row['week']:<8} {row['landed']:>6} {row['failed']:>6} {row['pair_rejected']:>13} "
            f"{_decimal(row['review_rounds_per_run']):>10} "
            f"{_percent(row['first_review_pass_rate']):>10} {_money(row['review_usd_per_run']):>12}"
        )
    return lines


def _render_triage(rows: list[dict[str, Any]]) -> list[str]:
    lines = []
    for row in rows:
        lines.append(
            f"Triage: {row['project']} agreed={row['agreed']}/{row['decided']} "
            f"({_percent(row['agreement_rate'])}) queue-on-wrong={row['queue_on_wrong']} "
            f"gate-held={row['gate_held']} undecided={row['undecided']} sessions={row['sessions']} "
            f"(failed {row['failed_sessions']}) cost={_money(row['cost_usd'])}"
        )
        for item in row["disagreements"]:
            triage_reason = " ".join(item["triage_reason"].splitlines())
            owner = item["owner_decision"]
            if item["owner_drop_class"] is not None:
                owner += f"/{item['owner_drop_class']}"
            owner_reason = item["owner_reason"]
            owner_reason = (
                " ".join(owner_reason.splitlines())
                if owner_reason and owner_reason.strip()
                else "(no reason)"
            )
            lines.append(
                f"  {item['task_id']}: triage {item['triage_decision']} — {triage_reason} "
                f"| owner {owner} — {owner_reason}"
            )
    return lines


def _render_maintenance(maintenance: dict[str, Any]) -> list[str]:
    by_project: dict[str, list[str]] = defaultdict(list)
    for row in maintenance["lenses"]:
        classes = ", ".join(f"{name}={n}" for name, n in row["dropped_by_class"].items())
        review = row["first_review"]
        cost = row["cost_per_landed_usd"]
        reported = f"reported={row['reported']} " if row.get("reported", 0) > 0 else ""
        by_project[row["project"]].append(
            f"  {row['lens']}: scouts={row['idle_scouts']} drafts={row['drafts_written']} "
            f"queued_ever={row['queued_ever']} landed={row['landed']} {reported}"
            f"dropped={row['dropped']} ({classes}) first-review pass={review['passed']}/{review['reviewed']} "
            f"cost per landed={_money(cost) if cost is not None else 'n/a'}"
        )
    lines = []
    for row in maintenance["projects"]:
        lines.append(
            f"Idle maintenance: {row['project']} idle_hours={row['idle_hours_available']:.2f} "
            f"scouts={row['idle_scouts']}"
        )
        lines.extend(by_project[row["project"]])
    return lines


def render_stats(data: dict[str, Any]) -> str:
    """Render the stats contract as plain text without reading the ledger."""
    runs, *projects = _render_runs(data["runs"])
    return "\n".join(
        [
            f"Stats ({data['window']['since']})",
            runs,
            *_render_cost(data["cost"]),
            *_render_estimates(data["estimates"]),
            *projects,
            *_render_review(data["review"]),
            _render_severe_approvals(data["severe_approvals"]),
            *_render_reworks(data["reworks"]),
            *_render_scope_requests(data["scope_requests"]),
            *_render_remote_hosts(data["remote_hosts"]),
            *_render_failures(data["failures"]),
            *_render_quality(data["quality"], data["runs"]["overall"]["landed"]),
            *_render_latency(data["latency"]),
            *_render_weekly(data["weekly"]),
            f"Scout cohorts: {len(data['scouts'])}; weekly buckets: {len(data['weekly'])}",
            *(
                f"  {row['project']} {row['lens']}: reported={row['reported']}"
                for row in data["scouts"]
                if row.get("reported", 0) > 0
            ),
            *_render_triage(data["triage"]),
            *_render_maintenance(data["maintenance"]),
        ]
    )
