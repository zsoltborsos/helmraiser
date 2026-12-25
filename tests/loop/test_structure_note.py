from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest

from helmraiser.ledger.db import Ledger
from helmraiser.loop import progress, structure_change, structure_note
from helmraiser.loop.architecture import MAP_PATH
from helmraiser.loop.structure_note import (
    StructureNoteError,
    _build_prompt,
    _eligible_change,
    parse_structure_note,
    validate_structure_note,
)
from tests.loop.test_architecture import PART, SECOND, _commit_map, _put
from tests.loop.test_progress import (
    NOW,
    _commit_at,
    _git,
    _seed_iteration_commits,
    _seed_run,
    _seed_task,
)
from tests.loop.test_structure_change import EMPTY, FIRST, SECOND_REF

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


def _note_run(ledger: Ledger, repo: Path, change: str, **task_fields) -> str:
    before = _commit_map(
        repo,
        PART + SECOND,
        {"src/pkg/a.py": "import src.pkg.sub.b\n", "src/pkg/sub/b.py": "pass\n"},
    )
    if change == "removed-link":
        _put(repo, "src/pkg/a.py", "pass\n")
    elif change == "dependency":
        _put(repo, "pyproject.toml", '[project]\ndependencies = ["Some_Dep"]\n')
    elif change == "file":
        _put(repo, "src/pkg/sub/new.py", "pass\n")
    elif change == "unavailable":
        _put(repo, MAP_PATH, "[[broken")
    elif change == "no-map":
        (repo / MAP_PATH).unlink()
    else:
        raise AssertionError(change)
    after = _commit_at(repo, change, NOW)
    task = _seed_task(ledger, repo, "goal", **task_fields)
    return _seed_run(
        ledger, repo, "landed-note", task, base_commit=before, head_commit=after, cost_usd=1.5
    )


@pytest.mark.parametrize(
    ("change", "facts"),
    [
        ("file", None),
        ("no-map", None),
        ("removed-link", {**EMPTY, "links_removed": [{"from": FIRST, "to": SECOND_REF}]}),
        ("dependency", {**EMPTY, "dependencies_added": ["some-dep"]}),
    ],
)
def test_qualifying_structure(ledger, tmp_project, change, facts):
    run = _note_run(ledger, tmp_project, change)
    eligible = _eligible_change(ledger, run)
    assert (eligible.structure if eligible else None) == facts


def test_refuses_unavailable_range_or_nonlanding(ledger, tmp_project):
    run = _note_run(ledger, tmp_project, "unavailable")
    with pytest.raises(
        StructureNoteError, match="structure unavailable: invalid committed architecture map"
    ):
        _eligible_change(ledger, run)
    task = _seed_task(ledger, tmp_project, "missing-range")
    absent = _seed_run(ledger, tmp_project, "absent", task)
    with pytest.raises(StructureNoteError, match="run commit range is missing"):
        _eligible_change(ledger, absent)
    bad = _seed_run(ledger, tmp_project, "bad", task, base_commit="a" * 40, head_commit="b" * 40)
    with pytest.raises(
        StructureNoteError, match="structure unavailable: cannot read run commit range"
    ):
        _eligible_change(ledger, bad)
    open_run = _seed_run(ledger, tmp_project, "open", task, status="awaiting_approval")
    with pytest.raises(StructureNoteError, match="require a landed run"):
        _eligible_change(ledger, open_run)


def _unpicked_pair(ledger, run_id):
    experiment = ledger.start_experiment("trial", {}, quota_brake=0.9)
    pair = ledger.create_pair(experiment, ledger.get_run(run_id)["task_id"], "x", "y")
    with ledger._write() as conn:
        conn.execute("UPDATE pairs SET run_x = ? WHERE id = ?", (run_id, pair))


def test_unpicked_pair_refused_before_any_git(ledger, tmp_project, monkeypatch):
    run = _note_run(ledger, tmp_project, "dependency")
    _unpicked_pair(ledger, run)
    monkeypatch.setattr(progress, "_git", lambda *_: pytest.fail("unexpected Git read"))
    with pytest.raises(StructureNoteError, match="unpicked pair"):
        _eligible_change(ledger, run)


def test_prompt_uses_the_reviewed_range_and_task_snapshot(ledger, tmp_project):
    run = _note_run(ledger, tmp_project, "removed-link", body="A goal from the ledger.")
    row = ledger.get_run(run)
    _seed_iteration_commits(ledger, run, row["head_commit"])
    _put(tmp_project, "src/pkg/a.py", "# LATER_HEAD\n")
    _put(tmp_project, MAP_PATH, PART.replace("First part", "LATER_MAP") + SECOND)
    later = _commit_at(tmp_project, "Later delivery", NOW)
    with ledger._write() as conn:
        conn.execute("UPDATE runs SET head_commit = ? WHERE run_id = ?", (later, run))
    _put(tmp_project, "goal", "WRONG_TASK")
    _put(tmp_project, MAP_PATH, PART.replace("First part", "INDEX_MAP") + SECOND)
    _put(tmp_project, "src/pkg/a.py", "# INDEX_SOURCE\n")
    _put(tmp_project, ".gitattributes", "*.py -diff\n")
    _git(tmp_project, "add", "--all")
    _put(tmp_project, MAP_PATH, "INVALID_WORKTREE_MAP")
    _put(tmp_project, "src/pkg/a.py", "# WORKTREE_SOURCE\n")
    eligible = _eligible_change(ledger, run)
    assert eligible.endpoints == (row["base_commit"], row["head_commit"])
    old_hash = _git(tmp_project, "rev-parse", "--short=7", f'{row["base_commit"]}:src/pkg/a.py')
    new_hash = _git(tmp_project, "rev-parse", "--short=7", f'{row["head_commit"]}:src/pkg/a.py')
    assert json.loads(_build_prompt(eligible)) == {
        "parts": [{**FIRST, "summary": "First part"}, {**SECOND_REF, "summary": "Second part"}],
        "structure": {**EMPTY, "links_removed": [{"from": FIRST, "to": SECOND_REF}]},
        "task_body": "A goal from the ledger.",
        "diff": f"diff --git a/src/pkg/a.py b/src/pkg/a.py\nindex {old_hash}..{new_hash} 100644\n"
        "--- a/src/pkg/a.py\n+++ b/src/pkg/a.py\n@@ -1 +1 @@\n-import src.pkg.sub.b\n+pass\n",
        "diff_truncated": None,
    }


def test_scope_uses_regular_python_and_manifest_at_exact_paths(tmp_project):
    odd = "src/pkg/a[*]?\\ odd.py"
    before = _commit_map(
        tmp_project,
        PART + SECOND,
        {
            "src/pkg/a.py": "# USED_TO_BE_A_FILE\n",
            "src/pkg/gone.py": "# DELETED_SOURCE\n",
            "src/pkg/sub/untouched.py": "# UNTOUCHED_SOURCE\n",
            odd: "# ODD_OLD\n",
        },
    )
    (tmp_project / "src/pkg/a.py").unlink()
    (tmp_project / "src/pkg/gone.py").unlink()
    (tmp_project / "src/pkg/symlink.py").symlink_to("SYMLINK_TARGET")
    _put(tmp_project, "src/pkg/a.py/misc.txt", "DIRECTORY_DESCENDANT\n")
    _put(tmp_project, "src/pkg/unassigned.py", "# UNPLACED_SOURCE\n")
    _put(tmp_project, "outside/excluded.py", "OUTSIDE_SOURCE\n")
    _put(tmp_project, "src/pkg/a[?]x odd.py.txt", "GLOB_DECOY\n")
    _put(tmp_project, "pyproject.toml", '[project]\ndependencies = ["MANIFEST_DEP"]\n')
    _put(tmp_project, "outside/pyproject.toml", "OUTSIDE_MANIFEST\n")
    _put(tmp_project, odd, "# ODD_NEW\n")
    after = _commit_at(tmp_project, "Scope changes", NOW)
    _, patch = structure_change.structure_note_material(tmp_project, before, after)
    for present in (
        b"USED_TO_BE_A_FILE",
        b"DELETED_SOURCE",
        b"UNPLACED_SOURCE",
        b"ODD_OLD",
        b"ODD_NEW",
        b"MANIFEST_DEP",
    ):
        assert present in patch
    for absent in (
        b"DIRECTORY_DESCENDANT",
        b"SYMLINK_TARGET",
        b"OUTSIDE_SOURCE",
        b"GLOB_DECOY",
        b"OUTSIDE_MANIFEST",
        b"UNTOUCHED_SOURCE",
    ):
        assert absent not in patch
    assert structure_change.structure_note_material(tmp_project, after, after)[1] == b""


@pytest.mark.parametrize("extra", [0, 1])
def test_redacts_before_cutting_decoded_patch(ledger, tmp_project, monkeypatch, extra):
    short, long = "secret-token", "secret-token--suffix"
    monkeypatch.setenv("EXPANDED_TOKEN", long)
    run = _note_run(
        ledger,
        tmp_project,
        "dependency",
        body=f"{long} {short}",
        env={"LONG": "$EXPANDED_TOKEN", "SHORT": short},
    )
    eligible = _eligible_change(ledger, run)
    prefix = "<redacted:LONG> <redacted:SHORT> "
    tail = "é" * (60000 - len(prefix) + extra)
    monkeypatch.setattr(
        structure_change,
        "structure_note_material",
        lambda *_: ([], f"{long} {short} {tail}".encode()),
    )
    prompt = json.loads(structure_note._build_prompt(eligible))
    assert prompt["task_body"] == prefix.rstrip()
    assert prompt["diff"] == (prefix + tail)[:60000]
    assert prompt["diff_truncated"] == ("Diff cut at 60,000 characters." if extra else None)
