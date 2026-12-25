"""Lay out and draw before/after pictures from checked structure notes."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from math import ceil, hypot
from typing import TYPE_CHECKING

from helmraiser.loop.architecture_html import _text_width, _wrap_text
from helmraiser.loop.progress_style import _text

if TYPE_CHECKING:
    from helmraiser.loop.structure_note import Arrow, Box, Picture, StructureNote

_BOX_WIDTH = 144
_COLUMN_PITCH = 280
_VIEW_PADDING = 24
_BOX_PADDING = 10
_NAME_SIZE, _DETAIL_SIZE, _LABEL_SIZE = 15, 13, 13
_NAME_LINE, _DETAIL_LINE = 19, 16
_LABEL_HEIGHT = 22
_TRACK_OFFSET = 5
_HEAD_LENGTH = 9
_HEAD_HALF_WIDTH = 4


@dataclass(frozen=True)
class _Point:
    x: float
    y: float

    def along(self, vector: _Point, distance: float) -> _Point:
        return _Point(self.x + distance * vector.x, self.y + distance * vector.y)


@dataclass(frozen=True)
class _Rect:
    left: float
    top: float
    width: float
    height: float

    @property
    def right(self) -> float:
        return self.left + self.width

    @property
    def bottom(self) -> float:
        return self.top + self.height

    @property
    def center(self) -> _Point:
        return _Point(self.left + self.width / 2, self.top + self.height / 2)

    def padded(self, pad: float) -> _Rect:
        return _Rect(self.left - pad, self.top - pad, self.width + 2 * pad, self.height + 2 * pad)

    def contains(self, other: _Rect) -> bool:
        return (
            self.left <= other.left <= other.right <= self.right
            and self.top <= other.top <= other.bottom <= self.bottom
        )

    def intersects(self, other: _Rect) -> bool:
        return (
            self.left <= other.right
            and self.right >= other.left
            and self.top <= other.bottom
            and self.bottom >= other.top
        )


@dataclass(frozen=True)
class _BoxLayout:
    box: Box
    bounds: _Rect
    name: list[str]
    detail: list[str]


@dataclass(frozen=True)
class _Route:
    arrow: Arrow
    start: _Point
    tip: _Point
    direction: _Point
    normal: _Point

    @property
    def head(self) -> tuple[_Point, _Point, _Point]:
        base = self.tip.along(self.direction, -_HEAD_LENGTH)
        return (
            self.tip,
            base.along(self.normal, _HEAD_HALF_WIDTH),
            base.along(self.normal, -_HEAD_HALF_WIDTH),
        )

    def crosses(self, rect: _Rect) -> bool:
        # Separate the segment and rectangle on x, y or the segment's normal.
        if (
            max(self.start.x, self.tip.x) < rect.left
            or min(self.start.x, self.tip.x) > rect.right
            or max(self.start.y, self.tip.y) < rect.top
            or min(self.start.y, self.tip.y) > rect.bottom
        ):
            return False
        center = rect.center
        distance = (center.x - self.start.x) * self.normal.x + (
            center.y - self.start.y
        ) * self.normal.y
        half_span = (abs(self.normal.x) * rect.width + abs(self.normal.y) * rect.height) / 2
        return abs(distance) <= half_span


@dataclass(frozen=True)
class _LabelPlacement:
    route: _Route
    text: str
    bounds: _Rect


@dataclass(frozen=True)
class _PictureLayout:
    viewport: _Rect
    column_span: int
    boxes: dict[str, _BoxLayout]
    routes: list[_Route]
    labels: list[_LabelPlacement]
    overflow: list[_Route]


def _intersect_edge(rect: _Rect, origin: _Point, direction: _Point) -> _Point:
    """Exit a rectangle from an interior point in the given direction."""
    distances = []
    if direction.x:
        edge_x = rect.right if direction.x > 0 else rect.left
        distances.append((edge_x - origin.x) / direction.x)
    if direction.y:
        edge_y = rect.bottom if direction.y > 0 else rect.top
        distances.append((edge_y - origin.y) / direction.y)
    return origin.along(direction, min(distances))


def _route_arrow(arrow: Arrow, source: _Rect, target: _Rect, *, reciprocal: bool) -> _Route:
    dx, dy = target.center.x - source.center.x, target.center.y - source.center.y
    length = hypot(dx, dy)
    direction = _Point(dx / length, dy / length)
    normal = _Point(-direction.y, direction.x)
    shift = _TRACK_OFFSET if reciprocal else 0
    return _Route(
        arrow,
        _intersect_edge(source, source.center.along(normal, shift), direction),
        _intersect_edge(
            target, target.center.along(normal, shift), _Point(-direction.x, -direction.y)
        ),
        direction,
        normal,
    )


def _label_text(arrow: Arrow) -> str:
    if arrow["new"]:
        return f'{arrow["label"]} (new)' if arrow["label"] else "new"
    return arrow["label"]


def _place_labels(
    viewport: _Rect, boxes: dict[str, _BoxLayout], routes: list[_Route]
) -> tuple[list[_LabelPlacement], list[_Route]]:
    blocked = [box.bounds.padded(4) for box in boxes.values()]
    placed: list[_LabelPlacement] = []
    overflow: list[_Route] = []
    for route in routes:
        text = _label_text(route.arrow)
        if not text:
            continue
        width = _text_width(text, _LABEL_SIZE) + 10
        other_tracks = [other for other in routes if other is not route]
        bounds = _label_bounds(route, width, viewport, blocked, other_tracks)
        if bounds is None:
            overflow.append(route)
        else:
            placed.append(_LabelPlacement(route, text, bounds))
            blocked.append(bounds)
    return placed, overflow


def _label_bounds(
    route: _Route,
    width: int,
    viewport: _Rect,
    blocked: list[_Rect],
    other_tracks: Sequence[_Route] = (),
) -> _Rect | None:
    reciprocal = any(
        route.arrow["from"] == other.arrow["to"] and route.arrow["to"] == other.arrow["from"]
        for other in other_tracks
    )
    # The directed normal points outward on each reciprocal track. An inside
    # label could be mistaken for the reverse arrow even if it missed the line.
    sides = (1,) if reciprocal else (1, -1)
    half_width, half_height = width / 2, _LABEL_HEIGHT / 2
    # Project the half-extents onto the normal, then leave room for the line/head.
    offset = abs(route.normal.x) * half_width + abs(route.normal.y) * half_height + 7
    middle = hypot(route.tip.x - route.start.x, route.tip.y - route.start.y) / 2
    for step in range(int(middle - _HEAD_LENGTH) + 1):
        for distance in (middle - step, middle + step) if step else (middle,):
            axis = route.start.along(route.direction, distance)
            for side in sides:
                point = axis.along(route.normal, side * offset)
                rect = _Rect(point.x - half_width, point.y - half_height, width, _LABEL_HEIGHT)
                if not viewport.contains(rect) or any(rect.intersects(b) for b in blocked):
                    continue
                clearance = rect.padded(_HEAD_HALF_WIDTH)
                if not any(other.crosses(clearance) for other in other_tracks):
                    return rect
    return None


def _layout_picture(
    picture: Picture, content: list[tuple[list[str], list[str]]], height: int, row_pitch: int
) -> _PictureLayout:
    boxes = {
        box["id"]: _BoxLayout(
            box,
            _Rect(box["at"][0] * _COLUMN_PITCH, box["at"][1] * row_pitch, _BOX_WIDTH, height),
            name,
            detail,
        )
        for box, (name, detail) in zip(picture["boxes"], content, strict=True)
    }
    left = min(box.bounds.left for box in boxes.values())
    right = max(box.bounds.right for box in boxes.values())
    top = min(box.bounds.top for box in boxes.values())
    bottom = max(box.bounds.bottom for box in boxes.values())
    viewport = _Rect(left, top, right - left, bottom - top).padded(_VIEW_PADDING)
    columns = int((right - left - _BOX_WIDTH) / _COLUMN_PITCH) + 1
    pairs = {(arrow["from"], arrow["to"]) for arrow in picture["arrows"]}
    routes = [
        _route_arrow(
            arrow,
            boxes[arrow["from"]].bounds,
            boxes[arrow["to"]].bounds,
            reciprocal=(arrow["to"], arrow["from"]) in pairs,
        )
        for arrow in picture["arrows"]
    ]
    labels, overflow = _place_labels(viewport, boxes, routes)
    return _PictureLayout(viewport, columns, boxes, routes, labels, overflow)


def _layout_pictures(note: StructureNote) -> tuple[_PictureLayout, _PictureLayout]:
    before, after = note["before"], note["after"]
    text_width = _BOX_WIDTH - 2 * _BOX_PADDING

    def wrap(picture: Picture) -> list[tuple[list[str], list[str]]]:
        return [
            (
                _wrap_text(box["name"], text_width, _NAME_SIZE, bold=True),
                _wrap_text(box["detail"], text_width, _DETAIL_SIZE),
            )
            for box in picture["boxes"]
        ]

    older, newer = wrap(before), wrap(after)
    height = (
        2 * _BOX_PADDING
        + _DETAIL_LINE
        + max(len(name) * _NAME_LINE + len(detail) * _DETAIL_LINE for name, detail in older + newer)
    )
    # The pitch leaves room even for a reciprocal track beside a shallow diagonal.
    row_pitch = max(160, ceil(1.8 * height))
    return _layout_picture(before, older, height, row_pitch), _layout_picture(
        after, newer, height, row_pitch
    )


def _svg_rect(rect: _Rect) -> str:
    return f'x="{rect.left:g}" y="{rect.top:g}" width="{rect.width:g}" height="{rect.height:g}"'


def _draw_box(box: _BoxLayout) -> str:
    new = box.box["new"]
    css = " structure-box-new" if new else ""
    bounds = box.bounds
    content = _Rect(
        bounds.left + _BOX_PADDING,
        bounds.top + _BOX_PADDING,
        bounds.width - 2 * _BOX_PADDING,
        bounds.height - 2 * _BOX_PADDING,
    )
    lines = [
        f'<rect class="structure-box{css}" {_svg_rect(bounds)}/>',
        f'<svg {_svg_rect(content)} overflow="hidden">',
    ]
    y = 0
    for values, line_height, size, kind in (
        (box.name, _NAME_LINE, _NAME_SIZE, ' class="structure-name"'),
        (box.detail, _DETAIL_LINE, _DETAIL_SIZE, ""),
        (["new"] if new else [], _DETAIL_LINE, _DETAIL_SIZE, ' class="structure-new-word"'),
    ):
        for value in values:
            lines.append(
                f'<text{kind} x="0" y="{y + size}" font-size="{size}">{_text(value)}</text>'
            )
            y += line_height
    lines.append("</svg>")
    return "".join(lines)


def _draw_arrow(route: _Route) -> str:
    css = " structure-arrow-new" if route.arrow["new"] else ""
    head = " ".join(f"{point.x:g},{point.y:g}" for point in route.head)
    return (
        f'<g class="structure-arrow{css}">'
        f'<line x1="{route.start.x:g}" y1="{route.start.y:g}" '
        f'x2="{route.tip.x:g}" y2="{route.tip.y:g}"/>'
        f'<polygon points="{head}"/></g>'
    )


def _draw_label(label: _LabelPlacement) -> str:
    # A nested SVG clips glyphs to the measured slot without a document-wide ID.
    return (
        f'<svg class="structure-label" {_svg_rect(label.bounds)} overflow="hidden">'
        f'<text x="5" y="15" font-size="{_LABEL_SIZE}">{_text(label.text)}</text></svg>'
    )


def _arrow_description(picture: _PictureLayout, route: _Route) -> str:
    def endpoint(box_id: str) -> str:
        box = picture.boxes[box_id].box
        return f'{box["name"]} (new)' if box["new"] else box["name"]

    arrow = route.arrow
    label = _label_text(arrow)
    return f'{endpoint(arrow["from"])} → {endpoint(arrow["to"])}' + (f": {label}" if label else "")


def _render_picture(heading: str, picture: _PictureLayout) -> str:
    v = picture.viewport
    alternative = "; ".join(_arrow_description(picture, route) for route in picture.routes)
    alt = _text(f'{heading}: {alternative or "No arrows."}')
    chunks = [
        f'<div><h4>{heading}</h4><div class="structure-picture-scroll" tabindex="0" '
        f'role="region" aria-label="{heading} picture viewport">'
        f'<svg class="structure-picture" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="{alt}" '
        f'width="{v.width:g}" height="{v.height:g}" viewBox="{v.left:g} {v.top:g} {v.width:g} {v.height:g}">'
    ]
    chunks.extend(_draw_arrow(route) for route in picture.routes)
    chunks.extend(_draw_box(box) for box in picture.boxes.values())
    chunks.extend(_draw_label(label) for label in picture.labels)
    chunks.append("</svg></div>")
    if picture.overflow:
        chunks.append('<ol class="structure-label-list">')
        chunks.extend(
            f"<li>{_text(_arrow_description(picture, route))}</li>" for route in picture.overflow
        )
        chunks.append("</ol>")
    chunks.append("</div>")
    return "".join(chunks)


def render_structure_pictures(note: StructureNote) -> str:
    """Draw two fixed-size, accessible SVGs using only checked data."""
    before, after = _layout_pictures(note)
    css = (
        " structure-pictures-side-by-side"
        if max(before.column_span, after.column_span) <= 2
        else ""
    )
    return (
        f'<div class="structure-pictures{css}">'
        f'{_render_picture("Before", before)}{_render_picture("After", after)}</div>'
    )
