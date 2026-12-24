"""Render a project progress report as a standalone HTML document."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from html import escape
from typing import Any
from urllib.parse import urlsplit

_STYLE = """
  :root {
    color-scheme: light dark;
    --paper: #fafafa;
    --ink: #20252b;
    --muted: #4d5864;
    --rule: #cbd2d9;
    --link: #0759a5;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --paper: #171a1f;
      --ink: #e7ecf1;
      --muted: #b8c4d0;
      --rule: #55616d;
      --link: #91caff;
    }
  }
  body {
    max-width: 74ch;
    margin: 2rem auto;
    padding: 0 1rem;
    font: 1rem/1.5 system-ui, sans-serif;
    background: var(--paper);
    color: var(--ink);
    overflow-wrap: anywhere;
  }
  header { padding-bottom: 1rem; border-bottom: 1px solid var(--rule); }
  h1, h2 { line-height: 1.2; }
  h1 { margin: 0 0 0.5rem; }
  h2 { margin: 1.5rem 0 0.5rem; }
  p { margin: 0.35rem 0; }
  .window, .detail { color: var(--muted); }
  ul { margin: 0; padding-inline-start: 1.4rem; }
  li + li { margin-top: 0.65rem; }
  a { color: var(--link); }
  .trend { overflow-x: auto; }
  table { border-collapse: collapse; min-width: 46rem; font-size: 0.9rem; }
  th, td { padding: 0.4rem; border-bottom: 1px solid var(--rule); text-align: right; }
  th:first-child, td:first-child { text-align: left; white-space: nowrap; }
  @media print {
    :root { color-scheme: light; }
    body { max-width: none; margin: 0; padding: 0; background: #fff; }
    body, .window, .detail, a { color: #000; }
    h1, h2 { break-after: avoid; }
  }
"""


def _text(value: object) -> str:
    return escape(str(value), quote=True)


def _minute(timestamp: str) -> str:
    return datetime.fromisoformat(timestamp).astimezone(UTC).strftime("%Y-%m-%d %H:%M")


def _pr_link(url: str) -> str:
    if not any(ch.isspace() or ord(ch) < 32 or ch in "\x7f\\" for ch in url):
        try:
            parsed = urlsplit(url)
            _ = parsed.port  # urlsplit defers port validation to attribute access.
            if parsed.scheme in {"http", "https"} and parsed.hostname:
                return f'<a href="{_text(url)}">{_text(url)}</a>'
        except ValueError:
            pass
    return _text(url)


def _headline(data: dict[str, Any]) -> str:
    h = data["headline"]
    window = data["window"]
    spend = ", ".join(f"{source} ${cost:.4f}" for source, cost in h["cost_by_source_usd"].items())
    in_flight = f", {_text(h['runs_in_flight'])} in flight" if "runs_in_flight" in h else ""
    return f"""<header>
<h1>Project progress</h1>
<p><strong>{_text(data['project'])}</strong></p>
<p class="window">{_text(window['since'])}: {_minute(window['from'])} to {_minute(window['to'])} (UTC)</p>
<p>Drafts: {_text(h['drafts_proposed'])} proposed, {_text(h['drafts_queued_by_hand'])} queued by hand,
{_text(h['drafts_reported'])} reported, {_text(h['drafts_dropped'])} dropped,
{_text(h['drafts_auto_closed'])} closed automatically</p>
<p>Runs: {_text(h['runs_landed'])} landed{in_flight}</p>
<p>Run spend: {_text(spend)}</p>
<p>Triage: {_text(h['triage_sessions'])} sessions, ${_text(f"{h['triage_cost_usd']:.4f}")}</p>
</header>"""


def _section(title: str, rows: Iterable[str]) -> str:
    items = "\n".join(f"<li>{row}</li>" for row in rows)
    if not items:
        return ""
    return f"<section>\n<h2>{_text(title)}</h2>\n<ul>\n{items}\n</ul>\n</section>"


def _run_title(run: dict[str, Any]) -> str:
    return (
        f"[{_text(run['source'])}] <strong>{_text(run['title'])}</strong> "
        f"(<code>{_text(run['run_id'])}</code>)"
    )


def _landed(run: dict[str, Any]) -> str:
    diff = (
        f"files changed: {run['files_changed']}, +{run['insertions']}/-{run['deletions']}"
        if run["files_changed"] is not None
        else "diff unavailable"
    )
    summary = f"${run['cost_usd']:.4f}, review rounds: {run['review_rounds']}, {diff}"
    row = f'{_run_title(run)}<p class="detail">{_text(summary)}</p>'
    if run["why"]:
        why = re.sub(r"(?<!`)`([^`]+)`(?!`)", r"<code>\1</code>", _text(run["why"]))
        row += f"<p>Why: {why}</p>"
    if run["pr_url"]:
        row += f"<p>PR: {_pr_link(run['pr_url'])}</p>"
    return row


def _in_flight(run: dict[str, Any]) -> str:
    pending = f"; pending {run['pending']} approval" if run["pending"] else ""
    return f"{_run_title(run)} — {_text(run['status'])}{_text(pending)}"


def _reported(draft: dict[str, Any]) -> str:
    return (
        f"<strong>{_text(draft['title'])}</strong> — {_text(draft['reason'])}"
        f"<p><code>{_text(draft['promote_command'])}</code></p>"
    )


def _dropped(draft: dict[str, Any]) -> str:
    label = f" ({_text(draft['class'])})" if draft["class"] else ""
    if draft["auto_closed"]:
        label += " (closed automatically)"
    return f"<strong>{_text(draft['title'])}</strong>{label} — {_text(draft['reason'])}"


def _plan_items(plan: dict[str, Any]) -> Iterator[str]:
    tasks = plan.get("tasks", {})
    for change in ("added", "removed"):
        for task in tasks.get(change, []):
            yield _text(f"{change}: {task['id']} {task['title']}")
    issues = plan.get("known_issues", {})
    for issue in issues.get("opened", []):
        yield _text(f"opened: {issue['id']} {issue['title']} ({issue['status']})")
    for issue in issues.get("status_changed", []):
        yield _text(
            f"{issue['id']} {issue['title']}: {issue['old_status']} -> {issue['new_status']}"
        )


def _triage(triage: dict[str, Any] | None) -> str:
    if triage is None:
        return ""
    rate = "n/a" if triage["agreement_rate"] is None else f"{triage['agreement_rate']:.1%}"
    summary = (
        f"Triage agreement to date: {triage['agreed']}/{triage['decided']} ({rate}); "
        f"gate held: {triage['gate_held']}; queue on wrong: {triage['queue_on_wrong']}"
    )
    return f"<section>\n<h2>Triage</h2>\n<p>{_text(summary)}</p>\n</section>"


@dataclass(frozen=True)
class ProgressTrendDay:
    day: date
    runs_landed: int
    run_cost_usd: float
    scout_runs_landed: int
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
            row.drafts_queued_by_hand,
            row.drafts_reported,
            row.drafts_dropped,
            row.drafts_auto_closed,
            "" if share is None else f"{share:.1%}",
        )
        rows.append("<tr>" + "".join(f"<td>{_text(value)}</td>" for value in cells) + "</tr>")
    body = "\n".join(rows)
    return f"""<section>
<h2>Weekly trend</h2>
<div class="trend">
<table>
<thead><tr>{headers}</tr></thead>
<tbody>
{body}
</tbody>
</table>
</div>
</section>"""


def render_progress_html(
    data: dict[str, Any], *, trend: Sequence[ProgressTrendDay] | None = None
) -> str:
    """Render the data returned by build_progress, without reading or writing files."""
    activity = "\n".join(
        section
        for section in (
            _section("Landed", map(_landed, data["landed"])),
            _section("In flight", map(_in_flight, data.get("in_flight", []))),
            _section("Reported", map(_reported, data["drafts"]["reported"])),
            _section("Dropped", map(_dropped, data["drafts"]["dropped"])),
            _section(
                "Other commits",
                (
                    f"<code>{_text(commit['sha'][:12])}</code> {_text(commit['subject'])}"
                    f" — {_minute(commit['committed_at'])} UTC"
                    for commit in data["other_commits"]
                ),
            ),
            _section("Plan", _plan_items(data["plan"])),
        )
        if section
    )
    content = "\n".join(
        part
        for part in (
            activity or "<p>Nothing moved in the window.</p>",
            _triage(data["triage"]),
            _trend_table(trend) if trend is not None else "",
        )
        if part
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Project progress — {_text(data['project'])}</title>
<style>{_STYLE}</style>
</head>
<body>
<main>
{_headline(data)}
{content}
</main>
</body>
</html>"""
