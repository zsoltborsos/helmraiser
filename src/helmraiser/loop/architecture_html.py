"""Render the architecture data as a standalone map and part inventory."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from itertools import pairwise
from textwrap import wrap
from typing import Literal

from helmraiser.loop.architecture import Architecture, Flow, Part
from helmraiser.loop.progress_style import _text, document, text_with_inline_code

_BOX = 246
_GUTTER = 28
_MARGIN = 8
_GRID_RIGHT = _MARGIN + 4 * _BOX + 3 * _GUTTER
_TRACK = 28
_RAIL = 14


@dataclass(frozen=True)
class _Box:
    x: int
    y: int
    width: int
    height: int
    name: list[str]
    summary: list[str]


@dataclass(frozen=True)
class _Route:
    flow: Flow
    # Each endpoint has a band (the space below that row) and a track within it.
    source: tuple[int, int]
    target: tuple[int, int]
    rail: int | None


def _route_flows(data: Architecture, rows: dict[str, int]) -> tuple[list[_Route], dict[int, int]]:
    tracks: dict[int, int] = defaultdict(int)
    routes = []
    rails = 0

    def reserve(band: int) -> tuple[int, int]:
        slot = tracks[band]
        tracks[band] += 1
        return band, slot

    for flow in data["flows"]:
        start, end = flow["from"], flow["to"]
        if data["parts"][start]["shared"] or data["parts"][end]["shared"]:
            continue
        s, t = rows[start], rows[end]
        source = reserve(s - int(t < s))
        if abs(s - t) <= 1:
            routes.append(_Route(flow, source, source, None))
        else:
            target = reserve(t - int(s < t))
            rails += 1
            routes.append(_Route(flow, source, target, _GRID_RIGHT + rails * _RAIL))
    return routes, tracks


def _layout(
    data: Architecture, rows: dict[str, int], tracks: dict[int, int]
) -> tuple[dict[str, _Box], dict[int, int], int | None, int]:
    boxes = {}
    bottoms = {}
    shared_y = None
    y = _MARGIN
    for row in sorted(set(rows.values())):
        ids = [part_id for part_id in rows if rows[part_id] == row]
        if shared_y is None and data["parts"][ids[0]]["shared"]:
            shared_y = y + 13
            y += 26
        height = 80
        row_boxes = []
        for part_id in ids:
            part = data["parts"][part_id]
            col, _, span = part["at"]
            width = span * _BOX + (span - 1) * _GUTTER
            name = wrap(part["name"], (width - 28) // 10)
            summary = wrap(part["summary"], (width - 28) // 8)
            height = max(height, 40 + 21 * len(name) + 17 * len(summary))
            row_boxes.append((part_id, _MARGIN + col * (_BOX + _GUTTER), width, name, summary))
        for part_id, x, width, name, summary in row_boxes:
            boxes[part_id] = _Box(x, y, width, height, name, summary)
        bottoms[row] = y + height
        y += height + 18 + tracks.get(row, 0) * _TRACK
    return boxes, bottoms, shared_y, y


def _svg_text(css: str, x: int, y: int, value: str, width: int, *, font: int) -> str:
    # Normal labels keep their natural size. Set a maximum length for unusual, wide text.
    fit = (
        f' textLength="{width}" lengthAdjust="spacingAndGlyphs"'
        if len(value) * font > width
        else ""
    )
    return f'<text class="{css}" x="{x}" y="{y}"{fit}>{_text(value)}</text>'


def _busy(part: Part, available: bool) -> str:
    if not available:
        return "Activity unavailable"
    count = part["busy"]
    return f"{count} landed {'run' if count == 1 else 'runs'} in 7 days"


def _file_count(part: Part) -> str:
    count = len(part["files"])
    return f"{count} {'file' if count == 1 else 'files'}"


def _render_box(box: _Box, part: Part, *, peak: int, available: bool) -> str:
    heat = 12 + 30 * part["busy"] // peak if available and part["busy"] else 0
    pieces = [
        f'<g class="architecture-box" style="--heat:{heat}%">',
        f'<title>{_text(part["name"])} — {_text(part["summary"])}</title>',
        f'<rect x="{box.x}" y="{box.y}" width="{box.width}" height="{box.height}" rx="6"/>',
    ]
    x, y = box.x + 14, box.y + 24
    for line in box.name:
        pieces.append(_svg_text("architecture-name", x, y, line, box.width - 28, font=15))
        y += 21
    for line in box.summary:
        pieces.append(_svg_text("architecture-summary", x, y, line, box.width - 28, font=12))
        y += 17
    count = f"{_file_count(part)} · {_busy(part, available)}"
    pieces.append(f'<text x="{x}" y="{box.y + box.height - 13}">{_text(count)}</text></g>')
    return "".join(pieces)


def _describe_flow(flow: Flow, parts: dict[str, Part]) -> str:
    pair = f'{parts[flow["from"]]["name"]} → {parts[flow["to"]]["name"]}'
    return f'{pair}: {flow["label"]}' if flow["label"] else pair


def _render_map(data: Architecture, project: str) -> str:
    parts = data["parts"]
    ordered_rows = sorted({(part["shared"], part["at"][1]) for part in parts.values()})
    rows = {key: ordered_rows.index((part["shared"], part["at"][1])) for key, part in parts.items()}
    routes, tracks = _route_flows(data, rows)
    boxes, bottoms, shared_y, height = _layout(data, rows, tracks)
    width = max((route.rail or _GRID_RIGHT for route in routes), default=_GRID_RIGHT) + _MARGIN

    # Both edges of a band share vertical tracks. Split the widest free interval
    # on the box edge, but let a single flow go straight between adjacent rows.
    used: dict[int, list[int]] = defaultdict(list)

    def port(
        part_id: str, band: int, *, incoming: bool = False, align: int | None = None
    ) -> tuple[int, int]:
        bottom = band == rows[part_id]
        box = boxes[part_id]
        left, right = box.x + 14, box.x + box.width - 14
        if align is not None and left <= align <= right:
            x = align
        else:
            inside = sorted(x for x in used[band] if left < x < right)
            a, b = max(pairwise([left, *inside, right]), key=lambda gap: gap[1] - gap[0])
            x = (a + b) // 2
            used[band].append(x)
        y = box.y + box.height if bottom else box.y
        return x, y + ((4 if bottom else -4) if incoming else 0)

    paths, labels = [], []
    for route in routes:
        source, slot = route.source
        target, target_slot = route.target
        start, end = route.flow["from"], route.flow["to"]
        sx, sy = port(start, source)
        align = sx if abs(rows[start] - rows[end]) == 1 else None
        tx, ty = port(end, target, incoming=True, align=align)
        y1 = bottoms[source] + _TRACK * (slot + 1)
        y2 = bottoms[target] + _TRACK * (target_slot + 1)
        points = [(sx, sy), (sx, y1)]
        if route.rail is not None:
            points.extend([(route.rail, y1), (route.rail, y2)])
        points.extend([(tx, y2), (tx, ty)])
        d = "M" + " L".join(f"{x} {y}" for x, y in points)
        paths.append(
            f'<path class="architecture-arrow" d="{d}" marker-end="url(#architecture-head)"><title>{_text(_describe_flow(route.flow, parts))}</title></path>'
        )
        if label := route.flow["label"]:
            other_x = route.rail if route.rail is not None else tx
            label_width = min(320, max(180, abs(sx - other_x) - 12))
            center = (sx + other_x) // 2
            if abs(sx - other_x) < 30:
                center += label_width // 2 + 8
            center = max(
                label_width // 2 + _MARGIN, min(width - label_width // 2 - _MARGIN, center)
            )
            labels.append(
                _svg_text("architecture-label", center, y1 - 7, label, label_width, font=14)
            )

    description = "; ".join(_describe_flow(route.flow, parts) for route in routes)
    shared = (
        f'<text class="architecture-label" x="{_GRID_RIGHT // 2}" y="{shared_y}">Shared parts · '
        "connections listed below</text>"
        if shared_y is not None
        else ""
    )
    peak = max((part["busy"] for part in parts.values()), default=0) or 1
    shapes = "".join(
        _render_box(box, parts[key], peak=peak, available=data["activity"] is not None)
        for key, box in boxes.items()
    )
    return f"""<div class="architecture-scroll" role="region" tabindex="0" aria-label="Scrollable architecture map">
<svg class="architecture-map" viewBox="0 0 {width} {height}" role="img"
 aria-label="Architecture map of {_text(project)}" aria-describedby="architecture-flows">
<desc id="architecture-flows">{_text(description or 'No flows drawn.')}</desc>
<defs><marker id="architecture-head" viewBox="0 0 10 10" refX="9" refY="5"
 markerWidth="6" markerHeight="6" orient="auto"><path d="M0 0L10 5L0 10Z"/></marker></defs>
{"".join(paths)}{shapes}{"".join(labels)}{shared}</svg></div>"""


def _display_path(path: str) -> str:
    return _text(path if path.isprintable() else repr(path))


def _render_part(data: Architecture, part_id: str) -> str:
    parts = data["parts"]
    part = parts[part_id]

    def links(here: Literal["from", "to"], there: Literal["from", "to"]) -> str:
        return (
            ", ".join(
                f'{_text(parts[link[there]]["name"])} ({link["count"]})'
                for link in data["imports"]
                if link[here] == part_id
            )
            or "None"
        )

    files = ", ".join(f"<code>{_display_path(path)}</code>" for path in part["files"]) or "None"
    return f"""<details class="architecture-part"><summary><strong>{_text(part["name"])}</strong>
 <span class="mute">{text_with_inline_code(part["summary"])}</span>
 <em>{_text(_file_count(part))} · {_text(_busy(part, data["activity"] is not None))}</em></summary>
<div><p><b>Imports:</b> {links("from", "to")}</p><p><b>Imported by:</b> {links("to", "from")}</p>
<p><b>Files:</b> {files}</p></div></details>"""


def render_architecture_html(data: Architecture, *, project: str) -> str:
    """Draw declared flows and show measured connections from the data alone."""
    project = project.encode("utf-8", errors="backslashreplace").decode("utf-8")
    order = sorted(data["parts"], key=lambda part_id: (-data["parts"][part_id]["busy"], part_id))
    diagnostics = []
    for title, entries in (
        ("Unplaced files", data["unplaced"]),
        ("Stale patterns", data["stale"]),
        ("Could not parse", data["unparsed"]),
    ):
        if entries:
            items = "".join(f"<li><code>{_display_path(path)}</code></li>" for path in entries)
            diagnostics.append(f'<section><h3>{title}</h3><ul class="list">{items}</ul></section>')
    activity = data["activity"]
    if activity is None:
        note = "Landed-run activity is unavailable."
    else:
        note = (
            f'Stronger colour means more of the {activity["landed_runs"]} runs landed in the seven days '
            f'ending {_text(activity["to"])} touched that part.'
        )
        if unavailable := activity["unavailable_runs"]:
            note += f" Git ranges were unavailable for {unavailable} of those runs."
    return document(
        f"{project} architecture",
        f"""<header class="band top"><div class="in">
<p class="date">Committed code · <code>{_text(data["revision"])}</code></p>
<h1>How {_text(project)} fits together</h1></div></header>
<main><section class="band"><div class="in"><h2>Architecture map</h2>
{_render_map(data, project)}<p class="note">{note}</p></div></section>
<section class="band soft"><div class="in"><h2>Parts, busiest first</h2>
<p class="mute">Open a part for its files and import links. Each link counts distinct pairs of files.</p>
{"".join(_render_part(data, key) for key in order)}{"".join(diagnostics)}</div></section></main>
<footer class="band"><p class="in note">Names, summaries, positions and arrows are declared in
<code>docs/architecture/map.toml</code>. Files and import counts come from committed Python code.
Activity counts come from landed runs' own Git ranges.</p></footer>""",
    )
