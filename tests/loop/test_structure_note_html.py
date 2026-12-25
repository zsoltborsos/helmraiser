from __future__ import annotations

from itertools import combinations, product

import pytest

from helmraiser.loop.structure_note import validate_structure_note
from helmraiser.loop.structure_note_html import _label_bounds, _layout_pictures

_GRID = tuple(product(range(3), repeat=2))


def _note(cells, arrows, *, wide=False):
    picture = {
        "boxes": [
            {
                "id": str(i),
                "name": "漢" * 22 if wide else f"Box {i}",
                "detail": "漢" * 28 if wide else "Details",
                "at": list(cell),
                "new": False,
            }
            for i, cell in enumerate(cells)
        ],
        "arrows": [
            {"from": str(source), "to": str(target), "label": label, "new": False}
            for source, target, label in arrows
        ],
    }
    return validate_structure_note(
        {
            "title": "A change",
            "text": "It works differently now.",
            "before": picture,
            "after": picture,
        }
    )


def _on_perimeter(point, rect):
    assert rect.left - 1e-8 <= point.x <= rect.right + 1e-8
    assert rect.top - 1e-8 <= point.y <= rect.bottom + 1e-8
    return (
        min(
            abs(point.x - rect.left),
            abs(point.x - rect.right),
            abs(point.y - rect.top),
            abs(point.y - rect.bottom),
        )
        < 1e-8
    )


def _crosses_rect(start, end, rect):
    # Independent slab test: the x and y intervals each allow a range of t on
    # the segment; the segment touches the rectangle iff those ranges intersect.
    low, high = 0.0, 1.0
    for a, b, near, far in [
        (start.x, end.x, rect.left, rect.right),
        (start.y, end.y, rect.top, rect.bottom),
    ]:
        if a == b:
            if not near <= a <= far:
                return False
        else:
            lo, hi = sorted(((near - a) / (b - a), (far - a) / (b - a)))
            low, high = max(low, lo), min(high, hi)
    return low <= high


def _normal_distance(point, axis_point, normal):
    return (point.x - axis_point.x) * normal.x + (point.y - axis_point.y) * normal.y


@pytest.mark.parametrize("first,second", list(combinations(_GRID, 2)))
def test_every_cell_pair_and_both_directions(first, second):
    one, two = (0, 1, "out"), (1, 0, "back")
    for arrows in ([one], [two], [one, two]):
        picture, _ = _layout_pictures(_note([first, second], arrows))
        assert len(picture.routes) == len(arrows)
        for route, (source_index, target_index, _) in zip(picture.routes, arrows, strict=True):
            source = picture.boxes[str(source_index)].bounds
            target = picture.boxes[str(target_index)].bounds
            assert _on_perimeter(route.start, source)
            assert _on_perimeter(route.tip, target)
            dx, dy = route.tip.x - route.start.x, route.tip.y - route.start.y
            assert dx * route.direction.x + dy * route.direction.y > 0
            assert dx * route.normal.x + dy * route.normal.y == pytest.approx(0, abs=1e-8)
            assert (target.center.x - source.center.x) * route.direction.x + (
                target.center.y - source.center.y
            ) * route.direction.y > 0
            assert _normal_distance(route.start, source.center, route.normal) == pytest.approx(
                5 if len(arrows) == 2 else 0, abs=1e-8
            )
            tip, *wings = route.head
            assert tip == route.tip
            assert all(
                (tip.x - p.x) * route.direction.x + (tip.y - p.y) * route.direction.y > 0
                for p in wings
            )
        if len(arrows) == 2:
            out, back = picture.routes
            assert _normal_distance(back.start, out.start, out.normal) == pytest.approx(-10)
            assert _normal_distance(back.tip, out.start, out.normal) == pytest.approx(-10)

    for third in _GRID:
        if third in (first, second) or all(2 * c == a + b for c, a, b in zip(third, first, second)):
            continue
        for wide in (False, True):
            picture, _ = _layout_pictures(_note([first, second, third], [one, two], wide=wide))
            third_box = picture.boxes["2"].bounds
            for route in picture.routes:
                assert not _crosses_rect(route.start, route.tip, third_box.padded(2))
                assert not any(
                    _crosses_rect(a, b, third_box) for a, b in combinations(route.head, 2)
                )


def test_common_pitch_height_and_column_span_with_gaps():
    note = _note([(0, 0), (2, 0)], [])
    after_boxes = [dict(box) for box in note["after"]["boxes"]]
    after_boxes[0]["detail"] = "漢" * 28
    after_boxes[1]["name"] = "漢" * 22
    after_boxes.append({**after_boxes[1], "id": "extra", "at": [2, 2], "new": True})
    note["after"] = {"boxes": after_boxes, "arrows": []}
    before, after = _layout_pictures(validate_structure_note(note))
    assert before.column_span == after.column_span == 3
    assert before.viewport.width == after.viewport.width
    assert before.boxes["0"].bounds == after.boxes["0"].bounds
    assert before.boxes["1"].bounds == after.boxes["1"].bounds
    reference = after.boxes["1"].bounds
    assert (after.boxes["extra"].bounds.top - reference.top) / 2 >= max(160, 1.8 * reference.height)
    assert len(after.boxes["0"].detail) > 1 and len(after.boxes["1"].name) > 1
    assert before.viewport.height < after.viewport.height


def _assert_label_clearance(picture):
    for placed in picture.labels:
        label = placed.bounds
        assert picture.viewport.contains(label)
        assert not any(label.intersects(box.bounds.padded(4)) for box in picture.boxes.values())
        assert not _crosses_rect(placed.route.start, placed.route.tip, label.padded(3))
    assert not any(a.bounds.intersects(b.bounds) for a, b in combinations(picture.labels, 2))


def test_labels_in_shortest_gaps_and_along_a_blocked_midpoint():
    layout, _ = _layout_pictures(
        _note(
            [(0, 0), (1, 0), (1, 1)], [(0, 1, "out"), (1, 0, "back"), (1, 2, "down"), (2, 1, "up")]
        )
    )
    assert [item.text for item in layout.labels] == ["out", "back", "down", "up"]
    assert not layout.overflow
    _assert_label_clearance(layout)

    layout, _ = _layout_pictures(_note([(0, 0), (2, 0)], [(0, 1, "first")]))
    route = layout.routes[0]
    boxes = [box.bounds.padded(4) for box in layout.boxes.values()]
    first = _label_bounds(route, 45, layout.viewport, boxes)
    other = _label_bounds(route, 45, layout.viewport, [*boxes, first])
    assert first.left == other.left and first.top != other.top
    moved = _label_bounds(route, 45, layout.viewport, [*boxes, first, other])
    assert moved is not None and moved.left != first.left
    assert not moved.intersects(first) and not moved.intersects(other)


def test_crowding_falls_back_in_input_order():
    arrows = [
        (0, 1, "漢" * 18),
        (1, 0, "first"),
        (1, 2, "界" * 18),
        (2, 1, "second"),
        (0, 3, "down"),
        (3, 0, "up"),
        (3, 4, "across"),
    ]
    layout, _ = _layout_pictures(
        _note([(0, 0), (1, 0), (2, 0), (0, 1), (1, 1), (2, 1)], arrows, wide=True)
    )
    assert [route.arrow["label"] for route in layout.overflow] == ["漢" * 18, "界" * 18]
    assert [item.text for item in layout.labels] == ["first", "second", "down", "up", "across"]
    _assert_label_clearance(layout)
