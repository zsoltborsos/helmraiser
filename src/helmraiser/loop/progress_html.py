"""Render a project progress report as a standalone HTML document."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from string import punctuation, whitespace
from typing import Any

from helmraiser.loop.progress import _SCOUT_SOURCES, drafts_without_landings
from helmraiser.loop.progress_style import (
    LandedDay,
    _text,
    day_bars,
    document,
    full_date,
    landed_item,
    text_with_inline_code,
)


def _minute(timestamp: str) -> str:
    return datetime.fromisoformat(timestamp).astimezone(UTC).strftime("%Y-%m-%d %H:%M")


def _headline(
    data: dict[str, Any], trend: Sequence[ProgressTrendDay], *, weekly: bool, has_architecture: bool
) -> str:
    h = data["headline"]
    window = data["window"]
    project = data["project"]
    by_source = h["cost_by_source_usd"]
    spend = ", ".join(f"{source} ${cost:.4f}" for source, cost in by_source.items())
    in_flight = (
        f'<p class="note">{_text(h["runs_in_flight"])} in flight</p>'
        if "runs_in_flight" in h
        else ""
    )
    figures = f"<div><dt>Run spend in the window</dt><dd>${sum(by_source.values()):.2f}</dd></div>"
    chart = ""
    if trend:
        days = [
            LandedDay(row.day, row.scout_runs_landed, row.runs_landed - row.scout_runs_landed)
            for row in trend
        ]
        if not weekly:
            figures += (
                f"<div><dt>Landed in 7 days</dt><dd>{sum(row.runs_landed for row in trend)}</dd></div>"
                f"<div><dt>Run spend in 7 days</dt><dd>${sum(row.run_cost_usd for row in trend):.2f}</dd></div>"
            )
        chart = f"""<div>{day_bars(days)}<p class="key"><i class="s" aria-hidden="true"></i>Scout
<i class="m" aria-hidden="true"></i>Manual</p></div>"""
    layout = "in hero" if chart else "in"
    architecture_link = (
        '\n<p class="architecture-link"><a href="architecture.html">Architecture map</a></p>'
        if has_architecture
        else ""
    )
    return f"""<header class="band top"><div class="{layout}"><div>
<p class="date">{_text(window['since'])}: {_minute(window['from'])} to {_minute(window['to'])} (UTC)</p>
<p class="note">{_text(project)}</p>
<h1>{_text(Path(project).name or project)}: {_text(h['runs_landed'])} landed</h1>{architecture_link}
<dl class="nums">{figures}</dl>
<p class="note">Run spend: {_text(spend)}</p>
<p class="note">Drafts: {_text(h['drafts_proposed'])} proposed, {_text(h['drafts_queued_by_hand'])} queued by hand,
{_text(h['drafts_queued_automatically'])} queued automatically,
{_text(h['drafts_reported'])} reported, {_text(h['drafts_dropped'])} dropped,
{_text(h['drafts_auto_closed'])} closed automatically</p>
{in_flight}
<p class="note">Triage: {_text(h['triage_sessions'])} sessions, ${h['triage_cost_usd']:.4f}</p>
</div>{chart}</div></header>"""


def _band(content: str, *, soft: bool = False) -> str:
    css = "band soft" if soft else "band"
    return f'<div class="{css}"><div class="in">{content}</div></div>' if content else ""


def _section(title: str, content: str) -> str:
    return f"<section><h2>{_text(title)}</h2>\n{content}</section>" if content else ""


def _list(rows: Iterable[str]) -> str:
    items = "\n".join(f"<li>{row}</li>" for row in rows)
    return f'<ul class="list">\n{items}\n</ul>' if items else ""


def _fold(title: str, content: str) -> str:
    return f"<details><summary>{_text(title)}</summary>\n{content}</details>" if content else ""


def _landed_section(runs: list[dict[str, Any]], *, weekly: bool) -> str:
    if not weekly:
        return _section("What landed", "\n".join(map(landed_item, runs)))
    groups: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for run in runs:
        day = datetime.fromisoformat(run["landed_at"]).astimezone(UTC).date()
        groups[day].append(run)
    rows = []
    for day in sorted(groups, reverse=True):
        group = groups[day]
        cost = sum(run["cost_usd"] for run in group)
        items = "\n".join(map(landed_item, group))
        rows.append(
            f'<details class="day"><summary>{_text(full_date(day))}: {len(group)} landed, '
            f"${cost:.2f}</summary>\n{items}</details>"
        )
    return _section("What landed", "\n".join(rows))


def _in_flight(run: dict[str, Any]) -> str:
    css = "s" if run["source"] in _SCOUT_SOURCES else "m"
    pending = f"; pending {run['pending']} approval" if run["pending"] else ""
    return (
        f'<details class="run"><summary><b class="tag {css}">{_text(run["source"])}</b>'
        f"<span>{_text(run['title'])} — {_text(run['status'])}{_text(pending)}</span></summary>"
        f'<div><p class="mute">run <code>{_text(run["run_id"])}</code></p></div></details>'
    )


def _reported(draft: dict[str, Any]) -> str:
    promote = _fold("Promote this draft", f"<p><code>{_text(draft['promote_command'])}</code></p>")
    return f"<strong>{_text(draft['title'])}</strong> — {_text(draft['reason'])}{promote}"


def _dropped(draft: dict[str, Any]) -> str:
    label = f" ({_text(draft['class'])})" if draft["class"] else ""
    if draft["auto_closed"]:
        label += " (closed automatically)"
    return f"<strong>{_text(draft['title'])}</strong>{label} — {_text(draft['reason'])}"


def _draft_sections(data: dict[str, Any]) -> str:
    drafts = drafts_without_landings(data)
    reported = _section("Kept for later", _list(map(_reported, drafts["reported"])))
    dropped = _section("Dropped", _list(map(_dropped, drafts["dropped"])))
    if reported and dropped:
        decisions = f'<div class="band"><div class="in two">{reported}{dropped}</div></div>'
    else:
        decisions = _band(reported or dropped)
    for key, heading in (
        ("waiting_for_a_turn", "Waiting for its turn"),
        ("left_for_a_person", "Left for a person"),
    ):
        rows = _list(
            f"<strong>{_text(draft['title'])}</strong> — {_text(draft['reason'])}"
            for draft in data["drafts"].get(key, [])
        )
        decisions += _band(_section(heading, rows))
    return decisions


def _status_label(status: str) -> tuple[str, bool]:
    """Return the leading word and whether the full status needs its own fold."""
    plain = status.strip(whitespace + punctuation + "—–“”‘’")
    word = re.match(r"[^\W_]+(?:[-'][^\W_]+)*", plain)
    if word is None:
        return "Status", bool(status.strip())
    return word[0].capitalize(), word.end() != len(plain)


def _plan_items(plan: dict[str, Any]) -> Iterator[str]:
    issues = plan.get("known_issues", {})
    for issue in issues.get("opened", []):
        label, longer = _status_label(issue["status"])
        details = _fold("Full status", f"<p>{_text(issue['status'])}</p>") if longer else ""
        yield (
            f"<strong>{_text(label)}</strong> · {text_with_inline_code(issue['title'])} "
            f'<span class="mute">({_text(issue["id"])}, new)</span>{details}'
        )
    for issue in issues.get("status_changed", []):
        old, old_longer = _status_label(issue["old_status"])
        new, new_longer = _status_label(issue["new_status"])
        label = new if old == new else f"{old} → {new}"
        details = (
            _fold(
                "Full status",
                f"<p>Previous: {_text(issue['old_status'])}</p>"
                f"<p>Current: {_text(issue['new_status'])}</p>",
            )
            if old_longer or new_longer or old == new
            else ""
        )
        yield (
            f"<strong>{_text(label)}</strong> · {text_with_inline_code(issue['title'])} "
            f'<span class="mute">({_text(issue["id"])}, updated)</span>{details}'
        )
    tasks = plan.get("tasks", {})
    for change in ("added", "removed"):
        for task in tasks.get(change, []):
            yield (
                f"<strong>Task {change}</strong> · {text_with_inline_code(task['title'])} "
                f'<span class="mute">({_text(task["id"])})</span>'
            )


def _triage(triage: dict[str, Any] | None) -> str:
    if triage is None:
        return ""
    rate = "n/a" if triage["agreement_rate"] is None else f"{triage['agreement_rate']:.1%}"
    summary = (
        f"Triage agreement to date: {triage['agreed']}/{triage['decided']} ({rate}); "
        f"gate held: {triage['gate_held']}; queue on wrong: {triage['queue_on_wrong']}"
    )
    return _fold("Triage agreement", f"<p>{_text(summary)}</p>")


@dataclass(frozen=True)
class ProgressTrendDay:
    day: date
    runs_landed: int
    run_cost_usd: float
    scout_runs_landed: int
    auto_runs_landed: int
    drafts_queued_by_hand: int
    drafts_reported: int
    drafts_dropped: int
    drafts_auto_closed: int
    share_worth_queueing: float | None


def _trend_table(trend: Sequence[ProgressTrendDay]) -> str:
    columns = (
        "UTC date",
        "Runs landed",
        "Run cost",
        "Scout runs landed",
        "Started automatically",
        "Drafts queued by hand",
        "Reported",
        "Dropped by the owner",
        "Closed automatically",
        "Share worth queueing",
    )
    headers = "".join(f'<th scope="col">{column}</th>' for column in columns)
    rows = []
    for row in trend:
        share = row.share_worth_queueing
        cells = (
            row.day.isoformat(),
            row.runs_landed,
            f"${row.run_cost_usd:.4f}",
            row.scout_runs_landed,
            row.auto_runs_landed,
            row.drafts_queued_by_hand,
            row.drafts_reported,
            row.drafts_dropped,
            row.drafts_auto_closed,
            "" if share is None else f"{share:.1%}",
        )
        rows.append("<tr>" + "".join(f"<td>{_text(value)}</td>" for value in cells) + "</tr>")
    body = "\n".join(rows)
    return _fold(
        "Weekly trend",
        f"""<div class="trend">
<table>
<thead><tr>{headers}</tr></thead>
<tbody>
{body}
</tbody>
</table>
</div>""",
    )


def render_progress_html(
    data: dict[str, Any],
    *,
    trend: Sequence[ProgressTrendDay] | None = None,
    has_architecture: bool = False,
) -> str:
    """Render the data returned by build_progress, without reading or writing files."""
    weekly = "in_flight" not in data and data["window"]["since"] == "7d"
    activity = "\n".join(
        filter(
            None,
            (
                _band(_landed_section(data["landed"], weekly=weekly)),
                _band(_section("In flight", "\n".join(map(_in_flight, data.get("in_flight", []))))),
                _band(
                    _section("Issues and tasks that changed", _list(_plan_items(data["plan"]))),
                    soft=True,
                ),
                _draft_sections(data),
                _band(
                    _fold(
                        "Other commits",
                        _list(
                            f"<code>{_text(commit['sha'][:12])}</code> {_text(commit['subject'])}"
                            f" — {_minute(commit['committed_at'])} UTC"
                            for commit in data["other_commits"]
                        ),
                    ),
                    soft=True,
                ),
            ),
        )
    )
    content = "\n".join(
        filter(
            None,
            (
                activity or _band("<p>Nothing moved in the window.</p>"),
                _band(_triage(data["triage"])),
                _band(_trend_table(trend)) if weekly and trend else "",
            ),
        )
    )
    return document(
        f"Project progress — {data['project']}",
        f"<main>\n{_headline(data, trend or (), weekly=weekly, has_architecture=has_architecture)}"
        f"\n{content}\n</main>",
    )
