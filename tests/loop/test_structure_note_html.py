from __future__ import annotations

import json
from itertools import combinations, product
from xml.etree import ElementTree as ET

import pytest

from helmraiser.loop.progress_style import _STYLE
from helmraiser.loop.structure_note import parse_structure_note, validate_structure_note
from helmraiser.loop.structure_note_html import (
    _label_bounds,
    _layout_pictures,
    render_structure_pictures,
)
from tests.loop.test_structure_note import SAMPLE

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
        if third in (first, second) or all(
            2 * c == a + b for c, a, b in zip(third, first, second, strict=True)
        ):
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


@pytest.mark.parametrize("reverse_order", [False, True])
def test_unequal_reciprocal_labels_stay_on_their_own_side(reverse_order):
    arrows = [(0, 1, "Sends data"), (1, 0, "Replies")]
    if reverse_order:
        arrows.reverse()
    note = _note([(0, 0), (0, 1)], arrows)
    layout, _ = _layout_pictures(note)
    sends = next(route for route in layout.routes if route.arrow["from"] == "0")
    replies = next(route for route in layout.routes if route.arrow["from"] == "1")
    assert layout.overflow == [sends]
    assert len(layout.labels) == 1
    [label] = layout.labels
    assert label.text == "Replies" and label.route == replies
    assert label.bounds.left > replies.start.x > sends.start.x
    assert "<li>Box 0 → Box 1: Sends data</li>" in render_structure_pictures(note)


def test_label_does_not_cross_an_unlabelled_track():
    layout, _ = _layout_pictures(_note([(0, 0), (1, 0), (2, 1)], [(1, 2, "Label"), (0, 2, "")]))
    [label] = layout.labels
    assert label.route is layout.routes[0]
    assert not _crosses_rect(layout.routes[1].start, layout.routes[1].tip, label.bounds.padded(4))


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


_SVG = "{http://www.w3.org/2000/svg}"


def _svg_nodes(page):
    return page.findall(f'.//{_SVG}svg[@class="structure-picture"]')


def test_render_picture_at_accepted_lengths():
    narrow_label, wide_label = "i" * 27, "語" * 27
    picture = {
        "boxes": [
            {"id": str(i), "name": char * 33, "detail": char * 42, "at": [i, 0], "new": False}
            for i, char in enumerate("漢界")
        ],
        "arrows": [
            {"from": "0", "to": "1", "label": narrow_label, "new": False},
            {"from": "1", "to": "0", "label": wide_label, "new": False},
        ],
    }
    note = validate_structure_note({**SAMPLE, "before": picture, "after": picture})
    page = ET.fromstring(render_structure_pictures(note))
    before, after = page
    fallback = f"{picture['boxes'][1]['name']} → {picture['boxes'][0]['name']}: {wide_label}"
    for panel, layout in zip((before, after), _layout_pictures(note), strict=True):
        [svg] = _svg_nodes(panel)
        labels = svg.findall(f'.//{_SVG}svg[@class="structure-label"]/{_SVG}text')
        assert [label.text for label in labels] == [narrow_label]
        [label_list] = panel.findall('./ol[@class="structure-label-list"]')
        assert [item.text for item in label_list.findall("li")] == [fallback]
        _assert_label_clearance(layout)


def test_render_trial_picture():
    note = parse_structure_note(json.dumps(SAMPLE))
    html = render_structure_pictures(note)
    page = ET.fromstring(html)
    assert page.attrib == {"class": "structure-pictures"}
    assert [h.text for h in page.findall(".//h4")] == ["Before", "After"]
    assert len(page.findall('.//div[@class="structure-picture-scroll"]')) == 2
    before, after = _svg_nodes(page)
    for svg, picture in [(before, note["before"]), (after, note["after"])]:
        width, height = svg.attrib["viewBox"].split()[2:]
        assert (svg.attrib["width"], svg.attrib["height"]) == (width, height)
        assert svg.attrib["role"] == "img"
        boxes = {box["id"]: box["name"] for box in picture["boxes"]}
        alt = svg.attrib["aria-label"]
        for arrow in picture["arrows"]:
            assert (
                boxes[arrow["from"]] in alt and boxes[arrow["to"]] in alt and arrow["label"] in alt
            )
        assert alt.count("→") == len(picture["arrows"])
        assert len(svg.findall(f".//{_SVG}line")) == len(picture["arrows"])
        assert len(svg.findall(f".//{_SVG}polygon")) == len(picture["arrows"])
    assert "Scout → Scout ledger: Start and result" in before.attrib["aria-label"]
    assert "Scout → Scout lock (new): Holds while active (new)" in after.attrib["aria-label"]
    assert html.count('class="structure-box structure-box-new"') == 2
    assert html.count('class="structure-arrow structure-arrow-new"') == 4
    assert "Holds while active (new)</text>" in html
    assert "new</text>" in html and "Released when" in html
    labels = ["Startup and hourly", "Checks if released"]
    rendered = after.findall(f'.//{_SVG}svg[@class="structure-label"]/{_SVG}text')
    assert all(f"{label} (new)" in [item.text for item in rendered] for label in labels)
    assert not page.findall('.//ol[@class="structure-label-list"]')
    _, layout = _layout_pictures(note)
    _assert_label_clearance(layout)
    for label, endpoints in zip(
        labels, [("worker", "recovery"), ("recovery", "lock")], strict=True
    ):
        placed = next(item for item in layout.labels if item.text == f"{label} (new)")
        assert (placed.route.arrow["from"], placed.route.arrow["to"]) == endpoints
        assert placed.route.start.y == pytest.approx(placed.route.tip.y)
    assert "textLength" not in html and "transform=" not in html


def test_side_by_side_rule_and_mobile_override():
    stacked = _note([(0, 0), (1, 0)], [])
    short = render_structure_pictures(stacked)
    assert 'class="structure-pictures structure-pictures-side-by-side"' in short
    svgs = _svg_nodes(ET.fromstring(short))
    assert [svg.attrib["width"] for svg in svgs] == ["532", "532"]
    assert [svg.attrib["aria-label"] for svg in svgs] == [
        "Before: No arrows.",
        "After: No arrows.",
    ]
    stacked["after"] = {
        **stacked["after"],
        "boxes": [
            *stacked["after"]["boxes"],
            {"id": "extra", "name": "Third", "detail": "", "at": [2, 1], "new": True},
        ],
    }
    assert 'class="structure-pictures"' in render_structure_pictures(
        validate_structure_note(stacked)
    )
    assert ".structure-pictures-side-by-side { grid-template-columns: repeat(2," in _STYLE
    stack_rule = ".structure-pictures-side-by-side { grid-template-columns: minmax(0, 1fr); }"
    narrow, breakpoint, mobile = _STYLE.split("@media (max-width: 1220px)")[1].partition(
        "@media (max-width: 760px)"
    )
    assert narrow.strip() == f"{{\n    {stack_rule}\n  }}"
    assert breakpoint and stack_rule not in mobile
    assert ".structure-picture-scroll { overflow-x: auto; }" in _STYLE
    assert ".structure-box-new { stroke: var(--link); stroke-width: 3; }" in _STYLE
    assert ".structure-arrow-new line { stroke: var(--link); stroke-width: 3; }" in _STYLE


def test_model_strings_are_only_text_and_alt_text():
    picture = {
        "boxes": [
            {
                "id": '"DOM_ONLY<svg id="',
                "name": '<img onerror="x">',
                "detail": "</text><a href='bad'>",
                "at": [0, 0],
                "new": False,
            },
            {
                "id": "javascript:DOM_ONLY'",
                "name": "<&'\">",
                "detail": '<script>"y"</script>',
                "at": [1, 0],
                "new": False,
            },
        ],
        "arrows": [
            {
                "from": '"DOM_ONLY<svg id="',
                "to": "javascript:DOM_ONLY'",
                "label": '<svg onload="x">',
                "new": False,
            },
            {
                "to": '"DOM_ONLY<svg id="',
                "from": "javascript:DOM_ONLY'",
                "label": "<&'\">",
                "new": False,
            },
        ],
    }
    note = validate_structure_note(
        {
            "title": '<img onerror="x">',
            "text": '<script>"x"</script>',
            "before": picture,
            "after": picture,
        }
    )
    html = render_structure_pictures(note)
    assert "DOM_ONLY" not in html
    assert "&lt;img onerror=&quot;x&quot;&gt;" in html
    assert "&lt;svg onload=&quot;x&quot;&gt;" in html
    assert "&lt;&amp;&#x27;&quot;&gt;" in html
    page = ET.fromstring(html)
    assert {node.tag.split("}")[-1] for node in page.iter()} <= {
        "div",
        "h4",
        "svg",
        "g",
        "line",
        "polygon",
        "rect",
        "text",
        "ol",
        "li",
    }
    for node in page.iter():
        assert (
            not {"id", "style", "href", "src", "onload", "onerror", "textLength"}
            & node.attrib.keys()
        )
    for svg in _svg_nodes(page):
        assert '<img onerror="x"> → <&\'">: <svg onload="x">' in svg.attrib["aria-label"]
