"""Shared, self-contained HTML elements for written progress pages."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from html import escape
from typing import Any
from urllib.parse import urlsplit

from helmraiser.loop.progress import _SCOUT_SOURCES, landed_cost_text, proved_line, structure_lines

_STYLE = """
  :root {
    color-scheme: light dark;
    --bg: #fff; --ink: #121a2f; --mute: #55607a; --rule: #d9dee8;
    --navy: #16213e; --scout: #06b6d4; --manual: #8393b8;
    --call: #fff1cf; --callink: #4a3300; --soft: #eef2f7; --link: #075e8a;
    --top-ink: #fff; --top-mute: #c3cde4; --top-rule: #44537a;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #0d1117; --ink: #e4e9ef; --mute: #9aa6b5; --rule: #2a3342;
      --navy: #111a33; --manual: #7f8fb3;
      --call: #3a2c0b; --callink: #ffdf9a; --soft: #161d29; --link: #67d4ea;
    }
  }
  * { box-sizing: border-box; min-width: 0; }
  body {
    margin: 0; background: var(--bg); color: var(--ink);
    font: 16px/1.5 system-ui, sans-serif; overflow-wrap: anywhere;
  }
  .band { padding: 36px max(5vw, 16px); }
  .in { max-width: 1160px; margin: auto; }
  .top { background: var(--navy); color: var(--top-ink); }
  .hero, .two { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 40px; }
  .hero { align-items: end; }
  h1 {
    font-size: clamp(30px, 4vw, 46px); line-height: 1.08; margin: 8px 0 22px;
    letter-spacing: -.02em; text-wrap: balance;
  }
  h2 { font-size: 24px; line-height: 1.2; margin: 0 0 14px; }
  h3 { font-size: 17px; margin: 24px 0 4px; }
  p { margin: 0 0 8px; }
  a { color: var(--link); }
  .top .date, .top .key, .top .note, .nums dt { color: var(--top-mute); }
  .nums { display: flex; flex-wrap: wrap; gap: 12px 32px; margin: 0; }
  .nums div { display: flex; flex-direction: column-reverse; }
  .nums dt, .key { font-size: 14px; }
  .nums dd { margin: 0; font-size: 30px; font-weight: 700; line-height: 1.1; }
  .bars { display: block; width: 100%; height: auto; }
  .bars text { font: 13px system-ui, sans-serif; fill: var(--mute); text-anchor: middle; }
  .bars .v { font-size: 15px; font-weight: 700; fill: var(--ink); }
  .top .bars text { fill: var(--top-mute); }
  .top .bars .v { fill: var(--top-ink); }
  .s { fill: var(--scout); }
  .m { fill: var(--manual); }
  .z { fill: var(--rule); }
  .top .z { fill: var(--top-rule); }
  .key { margin: 8px 0 0; color: var(--mute); }
  .key i { display: inline-block; width: 11px; height: 11px; margin: 0 5px 0 10px; }
  .key i:first-child { margin-left: 0; }
  .key .s, .tag.s { background: var(--scout); color: #04252c; }
  .key .m { background: var(--manual); }
  .call { background: var(--call); color: var(--callink); }
  .call ul {
    margin: 0; padding: 0; list-style: none; display: grid; gap: 20px 40px;
    grid-template-columns: repeat(auto-fit, minmax(min(100%, 320px), 1fr));
  }
  .call li b { display: block; font-size: 18px; line-height: 1.3; margin-bottom: 4px; }
  .proj {
    display: grid; grid-template-columns: minmax(0, 1.2fr) 130px minmax(0, 2fr) 90px;
    gap: 24px; align-items: center; padding: 14px 0; border-top: 1px solid var(--rule);
    color: inherit; text-decoration: none;
  }
  a.proj:hover, a.proj:focus-visible { background: var(--soft); }
  .proj strong { font-size: 18px; }
  a.proj strong { color: var(--link); text-decoration: underline; }
  .proj > :nth-child(4) { text-align: right; font-variant-numeric: tabular-nums; }
  .proj .error { grid-column: 2 / -1; }
  .head { color: var(--mute); font-size: 14px; border: 0; padding: 0 0 8px; }
  .mute, .note { color: var(--mute); font-size: 15px; }
  details > summary { cursor: pointer; }
  details > summary:hover { text-decoration: underline; }
  .day { border-top: 1px solid var(--rule); }
  .day > summary { padding: 11px 0; font-weight: 600; }
  .run { border-top: 1px solid var(--rule); }
  .run summary {
    display: grid; grid-template-columns: 56px minmax(0, 1fr) auto; gap: 12px;
    padding: 11px 0; cursor: pointer; list-style: none; align-items: baseline;
  }
  .run summary span::before { content: '▸ '; }
  .run[open] summary span::before { content: '▾ '; }
  .run em { font-style: normal; color: var(--mute); font-variant-numeric: tabular-nums; }
  .run div { padding: 0 0 12px 68px; max-width: 80ch; font-size: 15px; }
  .tag { font-size: 13px; font-weight: 600; padding: 1px 0; text-align: center; }
  .tag.m { background: var(--soft); }
  .stack { display: flex; flex-wrap: wrap; gap: 2px; margin: 0 0 10px; }
  .stack div {
    padding: 10px 12px; background: var(--bg); font-size: 14px; min-width: min(100%, 6.5rem);
  }
  .stack b { display: block; font-size: 22px; }
  .stack div:nth-child(1) { background: var(--scout); color: #04252c; }
  .stack div:nth-child(2) { background: var(--navy); color: var(--top-ink); }
  .soft { background: var(--soft); }
  .list { margin: 0; padding: 0; list-style: none; }
  .list li { border-top: 1px solid var(--rule); padding: 9px 0; }
  .trend { overflow-x: auto; }
  .trend table { border-collapse: collapse; min-width: 46rem; font-size: 0.9rem; }
  .trend th, .trend td { padding: 0.4rem; border-bottom: 1px solid var(--rule); text-align: right; }
  .trend th:first-child, .trend td:first-child { text-align: left; white-space: nowrap; }
  .architecture-link a { color: inherit; }
  .architecture-scroll { overflow-x: auto; margin-bottom: 12px; }
  .architecture-map { display: block; width: 100%; min-width: 900px; height: auto; }
  .architecture-map text { fill: var(--ink); font: 13px system-ui, sans-serif; }
  .architecture-map .architecture-name { font-size: 17px; font-weight: 700; }
  .architecture-map .architecture-summary { font-size: 14px; }
  .architecture-box rect {
    fill: var(--bg); fill: color-mix(in srgb, var(--scout) var(--heat), var(--bg));
    stroke: var(--rule); stroke-width: 1.5;
  }
  .architecture-arrow { fill: none; stroke: var(--mute); stroke-width: 1.6; }
  #architecture-head { fill: var(--mute); }
  .architecture-map .architecture-label {
    paint-order: stroke; stroke: var(--bg); stroke-width: 4px;
    stroke-linejoin: round;
  }
  .architecture-part { border-top: 1px solid var(--rule); }
  .architecture-part summary { padding: 11px 0; }
  .architecture-part summary em { font-style: normal; color: var(--mute); float: right; }
  .architecture-part summary .mute { margin-inline: 8px; }
  .architecture-part div { padding: 0 0 12px 20px; font-size: 15px; }
  .structure-note { margin: 0 0 12px; }
  .structure-note-title { font-weight: 700; }
  .structure-note-text { max-width: 80ch; }
  .structure-pictures { display: grid; grid-template-columns: minmax(0, 1fr); gap: 12px 24px; }
  .structure-pictures-side-by-side { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .structure-pictures h4 { margin: 8px 0 4px; }
  .structure-picture-scroll { overflow-x: auto; }
  .structure-picture { display: block; background: var(--bg); }
  .structure-picture text { fill: var(--ink); }
  .structure-picture .structure-name, .structure-picture .structure-new-word { font-weight: 700; }
  .structure-picture .structure-box { fill: var(--soft); stroke: var(--mute); stroke-width: 1.5; }
  .structure-picture .structure-box-new { stroke: var(--link); stroke-width: 3; }
  .structure-picture .structure-arrow line { stroke: var(--mute); stroke-width: 1.5; }
  .structure-picture .structure-arrow polygon { fill: var(--mute); }
  .structure-picture .structure-arrow-new line { stroke: var(--link); stroke-width: 3; }
  .structure-picture .structure-arrow-new polygon { fill: var(--link); }
  .structure-label-list { margin: 4px 0 0; padding-inline-start: 1.75em; font-size: 0.9rem; }
  @media (max-width: 1220px) {
    .structure-pictures-side-by-side { grid-template-columns: minmax(0, 1fr); }
  }
  @media (max-width: 760px) {
    .architecture-part summary em { display: block; float: none; }
    .hero, .two { grid-template-columns: minmax(0, 1fr); }
    .proj { grid-template-columns: minmax(0, 1fr) 90px; gap: 4px 16px; }
    .proj > :nth-child(3), .proj .error { grid-column: 1; grid-row: 2; }
    .proj > :nth-child(4) { grid-column: 2; grid-row: 2; }
    .head { display: none; }
    .run div { padding-left: 0; }
  }
  @media print {
    :root {
      color-scheme: light;
      --bg: #fff; --ink: #000; --mute: #333; --rule: #888;
      --navy: #fff; --top-ink: #000; --top-mute: #333; --top-rule: #888;
      --call: #fff; --callink: #000; --soft: #fff; --link: #000;
    }
    .band { padding: 12px 0; }
    h1, h2, h3 { break-after: avoid; }
    .proj, .run, .call li { break-inside: avoid; }
  }
"""


def _text(value: object) -> str:
    return escape(str(value), quote=True)


def text_with_inline_code(value: object) -> str:
    """Escape text before rendering matched single-backtick spans as code."""
    return re.sub(r"(?<!`)`([^`]+)`(?!`)", r"<code>\1</code>", _text(value))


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


def document(title: str, body: str) -> str:
    """Wrap already-rendered HTML in a standalone page."""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_text(title)}</title>
<style>{_STYLE}</style>
</head>
<body>
{body}
</body>
</html>"""


def full_date(day: date) -> str:
    return f"{day:%A} {day.day} {day:%B %Y}"


@dataclass(frozen=True)
class LandedDay:
    day: date
    scout: int
    manual: int


def day_bars(days: Sequence[LandedDay], *, compact: bool = False) -> str:
    """Render a week of stacked bars, with a text alternative for both counts."""
    width, height, baseline, max_bar = (130, 38, 36, 34) if compact else (520, 230, 208, 188)
    slot = width / 7
    bar = slot * (0.7 if compact else 0.62)
    peak = max((row.scout + row.manual for row in days), default=0) or 1
    alternative = "Landed per day: " + "; ".join(
        f"{full_date(row.day)}: {row.scout} scout, {row.manual} manual" for row in days
    )
    parts = [
        f'<svg class="bars" viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="{_text(alternative)}">'
    ]
    for i, row in enumerate(days):
        center = (i + 0.5) * slot
        x = center - bar / 2
        top = float(baseline)
        total = row.scout + row.manual
        for count, css in ((row.manual, "m"), (row.scout, "s")):
            if count:
                size = count / peak * max_bar
                top -= size
                parts.append(
                    f'<rect class="{css}" x="{x:.2f}" y="{top:.2f}" '
                    f'width="{bar:.2f}" height="{size:.2f}"/>'
                )
        if not total:
            parts.append(
                f'<rect class="z" x="{x:.2f}" y="{baseline - 2}" width="{bar:.2f}" height="2"/>'
            )
        if not compact:
            parts.append(f'<text class="v" x="{center:.2f}" y="{top - 6:.2f}">{total}</text>')
            parts.append(
                f'<text x="{center:.2f}" y="226">{_text(f"{row.day:%a} {row.day.day}")}</text>'
            )
    parts.append("</svg>")
    return "".join(parts)


def landed_item(run: dict[str, Any], *, pictures: bool = True) -> str:
    css = "s" if run["source"] in _SCOUT_SOURCES else "m"
    diff = (
        f"{run['files_changed']} files, +{run['insertions']} −{run['deletions']}"
        if run["files_changed"] is not None
        else "diff unavailable"
    )
    details = _text(f"{landed_cost_text(run)} · Review rounds: {run['review_rounds']} · {diff}")
    reason = text_with_inline_code(run["why"])
    why = f"<p>Why: {reason}</p>" if reason else ""
    pr = f" · PR: {_pr_link(run['pr_url'])}" if run["pr_url"] else ""
    item = (
        f'<details class="run"><summary><b class="tag {css}">{_text(run["source"])}</b>'
        f'<span>{_text(run["title"])}</span><em>${run["cost_usd"]:.2f}</em></summary>'
        f'<div>{why}<p class="mute">{details} · run <code>{_text(run["run_id"])}</code>'
        f"{pr}</p></div></details>"
    )
    if proof := proved_line(run):
        item += f"<p>{_text(proof)}</p>"
    note_html = ""
    if note := run.get("structure_note"):
        drawings = ""
        if pictures:
            from helmraiser.loop.structure_note_html import render_structure_pictures

            drawings = render_structure_pictures(note)
        note_html = (
            f'<div class="structure-note"><p class="structure-note-title">{_text(note["title"])}</p>'
            f'<p class="structure-note-text">{_text(note["text"])}</p>{drawings}</div>'
        )
    facts = ""
    if lines := structure_lines(run):
        style = ' class="mute"' if "unavailable" in run["structure"] else ""
        facts = f'<p{style}>{"<br>".join(_text(line) for line in lines)}</p>'
    if note_html or facts:
        return f'<div class="landing-with-structure">{item}{note_html}{facts}</div>'
    return item
