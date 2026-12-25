from __future__ import annotations

import json
from copy import deepcopy

import pytest

from helmraiser.loop.structure_note import (
    StructureNoteError,
    parse_structure_note,
    validate_structure_note,
)

SAMPLE = json.loads("""
{"title":"The worker now clears stuck scout records","text":"If a scout stopped without reporting a result, it stayed marked as running, misleading the status page and blocking automatic scouting for that project. Now the worker checks at startup and hourly for locks released when scouts exit. It marks those scouts as failed only if they’re still listed as running, keeps their drafts, and refreshes the status page. Older records without a lock get a 24-hour grace period.","before":{"boxes":[{"id":"scout","name":"Scout","detail":"Records its own result","at":[0,0],"new":false},{"id":"ledger","name":"Scout ledger","detail":"Keeps scout outcomes","at":[1,0],"new":false},{"id":"status","name":"Status page","detail":"Shows recorded outcomes","at":[2,0],"new":false},{"id":"worker","name":"Worker","detail":"Schedules idle scouting","at":[2,1],"new":false}],"arrows":[{"from":"scout","to":"ledger","label":"Start and result","new":false},{"from":"ledger","to":"status","label":"Scout outcomes","new":false},{"from":"ledger","to":"worker","label":"Projects to skip","new":false}]},"after":{"boxes":[{"id":"scout","name":"Scout","detail":"Records its own result","at":[0,0],"new":false},{"id":"ledger","name":"Scout ledger","detail":"Keeps scout outcomes","at":[1,0],"new":false},{"id":"status","name":"Status page","detail":"Shows recorded outcomes","at":[2,0],"new":false},{"id":"worker","name":"Worker","detail":"Schedules idle scouting","at":[2,1],"new":false},{"id":"lock","name":"Scout lock","detail":"Released when scout exits","at":[0,1],"new":true},{"id":"recovery","name":"Scout recovery","detail":"Leaves live scouts alone","at":[1,1],"new":true}],"arrows":[{"from":"scout","to":"ledger","label":"Start and result","new":false},{"from":"ledger","to":"status","label":"Scout outcomes","new":false},{"from":"ledger","to":"worker","label":"Projects to skip","new":false},{"from":"scout","to":"lock","label":"Holds while active","new":true},{"from":"worker","to":"recovery","label":"Startup and hourly","new":true},{"from":"recovery","to":"lock","label":"Checks if released","new":true},{"from":"recovery","to":"ledger","label":"Marks failed","new":true}]}}
""")


def test_trial_reply_round_trips():
    reply = json.dumps(SAMPLE, ensure_ascii=False)
    assert parse_structure_note(reply) == SAMPLE
    assert parse_structure_note(f" \r\n```json\r\n{reply}\r\n```\r\n") == SAMPLE
    assert validate_structure_note(SAMPLE) is SAMPLE


@pytest.mark.parametrize(
    ("path", "value", "error"),
    [
        ("extra", True, "note: expected an object"),
        ("title", ..., "note: expected an object"),
        ("title", 7, "title: expected a string"),
        ("title", "X" * 61, "title: at most 60"),
        ("text", "X" * 451, "text: at most 450"),
        ("text", "\ud800", "text: control character or unpaired surrogate"),
        ("before.extra", "private", "before: expected an object"),
        ("before.boxes", False, "before.boxes: expected 2 to 6"),
        ("before.boxes", SAMPLE["before"]["boxes"][:1], "before.boxes: expected 2 to 6"),
        ("after.boxes", SAMPLE["after"]["boxes"] + [{}], "after.boxes: expected 2 to 6"),
        ("before.boxes.0.detail", ..., "before.boxes[0]: expected an object"),
        ("before.boxes.0.extra", 1, "before.boxes[0]: expected an object"),
        ("before.boxes.0.id", [], "before.boxes[0].id: expected a string"),
        ("before.boxes.0.id", "a\x7fb", "before.boxes[0].id: control character"),
        ("before.boxes.1.id", "scout", "before.boxes[1].id: duplicate box ID"),
        ("before.boxes.0.name", "X" * 23, "before.boxes[0].name: at most 22"),
        ("before.boxes.0.detail", "X" * 29, "before.boxes[0].detail: at most 28"),
        ("before.boxes.1.at", [0, 0], "before.boxes[1].at: duplicate cell"),
        ("before.boxes.1.at", [-1, 0], "before.boxes[1].at: expected two integers"),
        ("before.boxes.1.at", [0, 3], "before.boxes[1].at: expected two integers"),
        ("before.boxes.1.at", [True, 0], "before.boxes[1].at: expected two integers"),
        ("before.boxes.1.at", [1.0, 0], "before.boxes[1].at: expected two integers"),
        ("before.boxes.1.at", [1], "before.boxes[1].at: expected two integers"),
        ("after.boxes.0.at", [0, 2], "after.boxes[0].at: shared box moved"),
        ("before.boxes.0.new", 1, "before.boxes[0].new: expected a Boolean"),
        ("before.boxes.0.new", True, "before.boxes[0].new: new is only allowed in after"),
        ("before.arrows", None, "before.arrows: expected at most 7"),
        ("after.arrows", SAMPLE["after"]["arrows"] + [{}], "after.arrows: expected at most 7"),
        ("before.arrows.0.label", ..., "before.arrows[0]: expected an object"),
        ("before.arrows.0.extra", 1, "before.arrows[0]: expected an object"),
        ("before.arrows.0.from", "private", "before.arrows[0].from: unknown box"),
        ("before.arrows.0.to", "private", "before.arrows[0].to: unknown box"),
        ("before.arrows.0.to", "scout", "before.arrows[0]: endpoints must differ"),
        ("before.arrows.0.to", "led\u202eger", "before.arrows[0].to: control character"),
        ("before.arrows.0.label", "X" * 19, "before.arrows[0].label: at most 18"),
        ("before.arrows.0.label", "private\n", "before.arrows[0].label: control character"),
        ("before.arrows.0.new", True, "before.arrows[0].new: new is only allowed in after"),
        ("before.arrows.1", SAMPLE["before"]["arrows"][0], "before.arrows[1]: repeated direction"),
    ],
)
def test_invalid_reply(path, value, error):
    note = deepcopy(SAMPLE)
    *parents, field = [int(p) if p.isdigit() else p for p in path.split(".")]
    obj = note
    for parent in parents:
        obj = obj[parent]
    if value is ...:
        del obj[field]
    else:
        obj[field] = value
    with pytest.raises(StructureNoteError) as caught:
        parse_structure_note(json.dumps(note))
    assert str(caught.value).startswith(error)
    assert "private" not in str(caught.value)


@pytest.mark.parametrize("end", [(0, 2), (2, 0), (2, 2)])
def test_arrow_cannot_pass_through_another_box(end):
    note = deepcopy(SAMPLE)
    first, middle, last = note["before"]["boxes"][:3]
    middle["at"] = [n // 2 for n in end]
    last["at"] = list(end)
    note["before"]["boxes"] = [first, middle, last]
    note["before"]["arrows"] = [{"from": first["id"], "to": last["id"], "label": "", "new": False}]
    with pytest.raises(StructureNoteError, match="arrow passes through a third box"):
        validate_structure_note(note)


def test_reciprocal_arrows_empty_arrow_list_and_abbreviations():
    note = deepcopy(SAMPLE)
    note["after"]["arrows"] = [
        {"from": "scout", "to": "ledger", "label": "Writes", "new": False},
        {"from": "ledger", "to": "scout", "label": "Reads", "new": True},
    ]
    note["before"]["arrows"] = []
    note["before"]["boxes"] = note["before"]["boxes"][:2]
    note["text"] = "It used to be stuck, e.g. after a reboot. Now it recovers."
    assert validate_structure_note(note) == note


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        ("private {}", "invalid JSON"),
        ("{} private", "invalid JSON"),
        ("{} {}", "invalid JSON"),
        ("```\n{}\n```", "one surrounding JSON fence"),
        ("```json\n{} ```", "one surrounding JSON fence"),
        ("```json\n```json\n{}\n```\n```", "invalid JSON"),
        ('{"before":{"boxes":[{"private":1,"private":2}]}}', "duplicate JSON key"),
        ('{"private": NaN}', "non-JSON constant"),
        ("[" * 2000, "invalid JSON"),
        ("[]", "note: expected an object"),
    ],
)
def test_reply_envelope(reply, error):
    with pytest.raises(StructureNoteError, match=error) as caught:
        parse_structure_note(reply)
    assert "private" not in str(caught.value)
