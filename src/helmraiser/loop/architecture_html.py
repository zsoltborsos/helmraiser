"""Render the architecture data as a standalone map and part inventory."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise
from math import ceil
from typing import Literal
from unicodedata import category

from helmraiser.loop.architecture import Architecture, Flow, Part
from helmraiser.loop.progress_style import _text, document, full_date, text_with_inline_code

_BOX = 246
_GUTTER = 56
_MARGIN = 8
_GRID_RIGHT = _MARGIN + 4 * _BOX + 3 * _GUTTER
_TRACK = 28
_RAIL = 14
_NAME_SIZE, _SUMMARY_SIZE, _LABEL_SIZE = 17, 14, 13
_LABEL_GAP = 8

# Largest regular advance across Noto Sans, DejaVu Sans and Liberation Sans,
# in hundredths of an em rounded up. Group printable ASCII glyphs by advance.
_REGULAR_GLYPH_WIDTHS = {
    char: width / 100
    for width, glyphs in {
        28: "'ijl",
        32: " ,.",
        34: ":;I",
        36: "f",
        37: "-",
        38: "/\\",
        40: "()[]t",
        41: "!",
        42: "r",
        46: '"',
        50: "J`",
        53: "sz",
        55: "c",
        56: "*?L_|",
        58: "k",
        60: "vxy",
        62: "FTaeo",
        64: "$0123456789bdghnpqu{}",
        67: "EKPSY",
        69: "ABVXZ",
        73: "CR",
        74: "U",
        76: "HN",
        78: "&DG",
        79: "OQ",
        82: "w",
        84: "#+<=>^~",
        91: "M",
        96: "%",
        98: "m",
        99: "W",
        102: "@",
    }.items()
    for char in glyphs
}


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
    # Each endpoint has a band below a row and a track within it. No bands means
    # a straight arrow through a gutter, offset from the middle for a return flow.
    bands: tuple[tuple[int, int], tuple[int, int]] | None
    rail: int | None = None
    offset: int = 0


def _base_glyph_width(char: str) -> float:
    if char in " ilIj!.,:;|`'":
        return 0.30
    if char in 'frt()[]{}"':
        return 0.37
    if char in "cksuvxyz":
        return 0.52
    if char == "w":
        return 0.80
    if char == "m":
        return 0.87
    if char in "MW@%":
        return 1.0
    if char.isascii():
        return 0.73 if char.isupper() else 0.55
    return 0.0 if category(char) in {"Mn", "Me", "Cf"} else 1.25


def _glyph_width(char: str, *, bold: bool = False) -> float:
    base = _base_glyph_width(char)
    return base if bold else max(base, _REGULAR_GLYPH_WIDTHS.get(char, 0.0))


def _text_width(value: str, size: int) -> int:
    # Approximate system-ui advances in em, with room for wide fallback glyphs.
    return ceil(sum(map(_glyph_width, value)) * size)


def _wrap_text(value: str, width: int, size: int, *, bold: bool = False) -> list[str]:
    lines = []
    remaining = " ".join(value.split())
    while remaining:
        advance = 0.0
        end = 0
        for char in remaining:
            em = _glyph_width(char, bold=bold)
            if bold and em:
                # Box names use weight 700. Even narrow glyphs such as ! need more room.
                em = max(0.47, 1.32 * em)
            advance += em * size
            if advance > width:
                break
            end += 1
        if end < len(remaining):
            # Prefer a word boundary, but also wrap a long unbroken name or summary.
            space = remaining.rfind(" ", 0, end + 1)
            end = space if space > 0 else max(1, end)
        lines.append(remaining[:end])
        remaining = remaining[end:].lstrip()
    return lines


def _gutter_offsets(data: Architecture, rows: dict[str, int]) -> dict[int, int]:
    parts = data["parts"]
    gaps: dict[frozenset[str], int] = {}
    for row in set(rows.values()):
        columns = sorted(
            (parts[key]["at"][0], parts[key]["at"][2], key)
            for key, r in rows.items()
            if r == row and not parts[key]["shared"]
        )
        for (col, span, left), (next_col, _, right) in pairwise(columns):
            gaps[frozenset((left, right))] = _GUTTER + (next_col - col - span) * (_BOX + _GUTTER)

    groups: dict[frozenset[str], list[int]] = defaultdict(list)
    for i, flow in enumerate(data["flows"]):
        pair = frozenset((flow["from"], flow["to"]))
        if pair in gaps and _text_width(flow["label"], _LABEL_SIZE) + 4 <= gaps[pair]:
            if len(groups[pair]) < 2:  # Further parallel arrows use the band below.
                groups[pair].append(i)
    return {
        index: (2 * slot - len(group) + 1) * (_TRACK // 2)
        for group in groups.values()
        for slot, index in enumerate(group)
    }


def _route_flows(data: Architecture, rows: dict[str, int]) -> tuple[list[_Route], dict[int, int]]:
    tracks: dict[int, int] = defaultdict(int)
    routes = []
    rails = 0

    def reserve(band: int) -> tuple[int, int]:
        slot = tracks[band]
        tracks[band] += 1
        return band, slot

    offsets = _gutter_offsets(data, rows)
    for i, flow in enumerate(data["flows"]):
        start, end = flow["from"], flow["to"]
        if data["parts"][start]["shared"] or data["parts"][end]["shared"]:
            continue
        if i in offsets:
            routes.append(_Route(flow, None, offset=offsets[i]))
            continue
        s, t = rows[start], rows[end]
        source = reserve(s - int(t < s))
        if abs(s - t) <= 1:
            routes.append(_Route(flow, (source, source)))
        else:
            target = reserve(t - int(s < t))
            rails += 1
            routes.append(_Route(flow, (source, target), _GRID_RIGHT + rails * _RAIL))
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
            name = _wrap_text(part["name"], width - 28, _NAME_SIZE, bold=True)
            summary = _wrap_text(part["summary"], width - 28, _SUMMARY_SIZE)
            height = max(height, 40 + 21 * len(name) + 17 * len(summary))
            row_boxes.append((part_id, _MARGIN + col * (_BOX + _GUTTER), width, name, summary))
        for part_id, x, width, name, summary in row_boxes:
            boxes[part_id] = _Box(x, y, width, height, name, summary)
        bottoms[row] = y + height
        y += height + 18 + tracks.get(row, 0) * _TRACK
    return boxes, bottoms, shared_y, y


def _label(
    index: int,
    value: str,
    x: int,
    y: int,
    left: int,
    right: int,
    *,
    anchor: Literal["middle", "start", "end"] = "middle",
) -> tuple[str, str]:
    # An explicit slot keeps even fallback font glyphs out of boxes and other slots.
    key = f"architecture-label-{index}"
    clip = (
        f'<clipPath id="{key}"><rect x="{left}" y="{y - 17}" '
        f'width="{right - left}" height="22"/></clipPath>'
    )
    text = (
        f'<text class="architecture-label" x="{x}" y="{y}" text-anchor="{anchor}" '
        f'clip-path="url(#{key})">{_text(value)}</text>'
    )
    return clip, text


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
        pieces.append(f'<text class="architecture-name" x="{x}" y="{y}">{_text(line)}</text>')
        y += 21
    for line in box.summary:
        pieces.append(f'<text class="architecture-summary" x="{x}" y="{y}">{_text(line)}</text>')
        y += 17
    count = f"{_file_count(part)} · {_busy(part, available)}"
    pieces.append(f'<text x="{x}" y="{box.y + box.height - 13}">{_text(count)}</text></g>')
    return "".join(pieces)


def _describe_flow(flow: Flow, parts: dict[str, Part]) -> str:
    pair = f'{parts[flow["from"]]["name"]} → {parts[flow["to"]]["name"]}'
    return f'{pair}: {flow["label"]}' if flow["label"] else pair


def _draw_routes(
    routes: list[_Route],
    parts: dict[str, Part],
    boxes: dict[str, _Box],
    rows: dict[str, int],
    bottoms: dict[int, int],
    width: int,
) -> tuple[str, str, str]:
    # Both edges of a band share vertical tracks; split the widest free interval.
    used: dict[int, list[int]] = defaultdict(list)

    def free_x(band: int, left: int, right: int) -> int:
        inside = sorted(x for x in used[band] if left < x < right)
        a, b = max(pairwise([left, *inside, right]), key=lambda gap: gap[1] - gap[0])
        return (a + b) // 2

    def port(
        part_id: str, band: int, *, incoming: bool = False, align: int | None = None
    ) -> tuple[int, int]:
        bottom = band == rows[part_id]
        box = boxes[part_id]
        x = align if align is not None else free_x(band, box.x + 14, box.x + box.width - 14)
        if align is None:
            used[band].append(x)
        y = box.y + box.height if bottom else box.y
        return x, y + ((4 if bottom else -4) if incoming else 0)

    paths, labels, clips = [], [], []
    for i, route in enumerate(routes):
        start, end = route.flow["from"], route.flow["to"]
        a, b = boxes[start], boxes[end]
        label = route.flow["label"]
        label_width = _text_width(label, _LABEL_SIZE)
        anchor: Literal["middle", "start", "end"] = "middle"
        left, right = _MARGIN, width - _MARGIN
        if route.bands is None:
            y = a.y + a.height // 2 + route.offset
            if a.x < b.x:
                sx, tx = a.x + a.width, b.x - 4
                left, right = sx + 2, b.x - 2
            else:
                sx, tx = a.x, b.x + b.width + 4
                left, right = b.x + b.width + 2, sx - 2
            points = [(sx, y), (tx, y)]
            label_x, label_y = (left + right) // 2, y - 7
        else:
            (source, slot), (target, target_slot) = route.bands
            align = None
            overlap_left = max(a.x, b.x) + 14
            overlap_right = min(a.x + a.width, b.x + b.width) - 14
            if abs(rows[start] - rows[end]) == 1 and overlap_left < overlap_right:
                x = free_x(source, overlap_left, overlap_right)
                if x + _LABEL_GAP + label_width <= right:
                    align, anchor, label_x, left = x, "start", x + _LABEL_GAP, x + 2
                elif x - _LABEL_GAP - label_width >= left:
                    align, anchor, label_x, right = x, "end", x - _LABEL_GAP, x - 2
                if align is not None:
                    used[source].append(align)
            sx, sy = port(start, source, align=align)
            tx, ty = port(end, target, incoming=True, align=align)
            y1 = bottoms[source] + _TRACK * (slot + 1)
            label_y = y1 - 7
            if align is not None:
                points = [(sx, sy), (tx, ty)]
            else:
                y2 = bottoms[target] + _TRACK * (target_slot + 1)
                points = [(sx, sy), (sx, y1)]
                if route.rail is not None:
                    points.extend([(route.rail, y1), (route.rail, y2)])
                points.extend([(tx, y2), (tx, ty)])
                other_x = route.rail if route.rail is not None else tx
                half = (label_width + 1) // 2
                label_x = max(left + half, min(right - half, (sx + other_x) // 2))
        d = "M" + " L".join(f"{x} {y}" for x, y in points)
        paths.append(
            f'<path class="architecture-arrow" d="{d}" marker-end="url(#architecture-head)"><title>{_text(_describe_flow(route.flow, parts))}</title></path>'
        )
        if label:
            clip, text = _label(i, label, label_x, label_y, left, right, anchor=anchor)
            clips.append(clip)
            labels.append(text)
    return "".join(paths), "".join(labels), "".join(clips)


def _render_map(data: Architecture, project: str) -> str:
    parts = data["parts"]
    ordered_rows = sorted({(part["shared"], part["at"][1]) for part in parts.values()})
    rows = {key: ordered_rows.index((part["shared"], part["at"][1])) for key, part in parts.items()}
    routes, tracks = _route_flows(data, rows)
    boxes, bottoms, shared_y, height = _layout(data, rows, tracks)
    width = max((route.rail or _GRID_RIGHT for route in routes), default=_GRID_RIGHT) + _MARGIN
    paths, labels, clips = _draw_routes(routes, parts, boxes, rows, bottoms, width)
    description = "; ".join(_describe_flow(route.flow, parts) for route in routes)
    if shared_y is not None:
        clip, text = _label(
            len(routes),
            "Shared parts · connections listed below",
            _GRID_RIGHT // 2,
            shared_y,
            _MARGIN,
            width - _MARGIN,
        )
        clips += clip
        labels += text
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
 markerWidth="6" markerHeight="6" orient="auto"><path d="M0 0L10 5L0 10Z"/></marker>{clips}</defs>
{paths}{shapes}{labels}</svg></div>"""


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
        end = datetime.fromisoformat(activity["to"]).astimezone(UTC)
        end_label = f"{full_date(end.date())} at {end:%H:%M} UTC"
        note = (
            f'Stronger colour means more of the {activity["landed_runs"]} runs that landed in the seven days '
            f"ending {_text(end_label)} touched that part."
        )
        if unavailable := activity["unavailable_runs"]:
            note += f" Git ranges were unavailable for {unavailable} of those runs."
    revision = data["revision"]
    return document(
        f"{project} architecture",
        f"""<header class="band top"><div class="in">
<p class="date">Committed code · <code title="{_text(revision)}">{_text(revision[:12])}</code></p>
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
