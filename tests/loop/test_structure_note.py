from __future__ import annotations

import fcntl
import json
import os
import signal
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from uuid import UUID

import pytest

from helmraiser.ledger.db import Ledger, ProjectScope
from helmraiser.loop import progress, spend, structure_change, structure_note
from helmraiser.loop.architecture import MAP_PATH
from helmraiser.loop.budget import PAUSE_SECONDS
from helmraiser.loop.intake import IntakeSandboxError
from helmraiser.loop.progress import ProgressProjectError
from helmraiser.loop.structure_note import (
    StructureNoteError,
    _build_prompt,
    _eligible_change,
    _pending_candidates,
    generate_pending_structure_notes,
    generate_structure_note,
    latest_structure_note,
    parse_structure_note,
    validate_structure_note,
)
from helmraiser.pi.directives import STRUCTURE_NOTE_DIRECTIVE
from helmraiser.pi.protocol import PiEvent, Usage
from tests.loop.test_architecture import PART, SECOND, _commit_map, _put
from tests.loop.test_progress import (
    NOW,
    _append_event_at,
    _commit_at,
    _git,
    _seed_iteration_commits,
    _seed_run,
    _seed_task,
)
from tests.loop.test_structure_change import EMPTY, FIRST, SECOND_REF
from tests.mocks.scripted_pi_adapter import PiScript, ScriptedPiAdapter

SAMPLE = json.loads("""
{"title":"The worker now clears stuck scout records","text":"If a scout stopped without reporting a result, it stayed marked as running, misleading the status page and blocking automatic scouting for that project. Now the worker checks at startup and hourly for locks released when scouts exit. It marks those scouts as failed only if they’re still listed as running, keeps their drafts, and refreshes the status page. Older records without a lock get a 24-hour grace period.","before":{"boxes":[{"id":"scout","name":"Scout","detail":"Records its own result","at":[0,0],"new":false},{"id":"ledger","name":"Scout ledger","detail":"Keeps scout outcomes","at":[1,0],"new":false},{"id":"status","name":"Status page","detail":"Shows recorded outcomes","at":[2,0],"new":false},{"id":"worker","name":"Worker","detail":"Schedules idle scouting","at":[2,1],"new":false}],"arrows":[{"from":"scout","to":"ledger","label":"Start and result","new":false},{"from":"ledger","to":"status","label":"Scout outcomes","new":false},{"from":"ledger","to":"worker","label":"Projects to skip","new":false}]},"after":{"boxes":[{"id":"scout","name":"Scout","detail":"Records its own result","at":[0,0],"new":false},{"id":"ledger","name":"Scout ledger","detail":"Keeps scout outcomes","at":[1,0],"new":false},{"id":"status","name":"Status page","detail":"Shows recorded outcomes","at":[2,0],"new":false},{"id":"worker","name":"Worker","detail":"Schedules idle scouting","at":[2,1],"new":false},{"id":"lock","name":"Scout lock","detail":"Released when scout exits","at":[0,1],"new":true},{"id":"recovery","name":"Scout recovery","detail":"Leaves live scouts alone","at":[1,1],"new":true}],"arrows":[{"from":"scout","to":"ledger","label":"Start and result","new":false},{"from":"ledger","to":"status","label":"Scout outcomes","new":false},{"from":"ledger","to":"worker","label":"Projects to skip","new":false},{"from":"scout","to":"lock","label":"Holds while active","new":true},{"from":"worker","to":"recovery","label":"Startup and hourly","new":true},{"from":"recovery","to":"lock","label":"Checks if released","new":true},{"from":"recovery","to":"ledger","label":"Marks failed","new":true}]}}
""")


def test_trial_reply_round_trips():
    reply = json.dumps(SAMPLE, ensure_ascii=False)
    assert parse_structure_note(reply) == SAMPLE
    assert parse_structure_note(f" \r\n```json\r\n{reply}\r\n```\r\n") == SAMPLE
    assert validate_structure_note(SAMPLE) is SAMPLE


@pytest.mark.parametrize(
    ("path", "limit"),
    [
        ("title", 90),
        ("text", 675),
        ("before.boxes.0.name", 33),
        ("before.boxes.0.detail", 42),
        ("before.arrows.0.label", 27),
    ],
)
def test_accepts_text_at_length_limit(path, limit):
    note = deepcopy(SAMPLE)
    *parents, field = [int(p) if p.isdigit() else p for p in path.split(".")]
    obj = note
    for parent in parents:
        obj = obj[parent]
    obj[field] = "字" * limit
    assert parse_structure_note(json.dumps(note, ensure_ascii=False)) == note


@pytest.mark.parametrize(
    ("path", "value", "error"),
    [
        ("extra", True, "note: expected an object"),
        ("title", ..., "note: expected an object"),
        ("title", 7, "title: expected a string"),
        ("title", "X" * 91, "title: at most 90 characters, got 91"),
        ("text", "X" * 676, "text: at most 675 characters, got 676"),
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
        ("before.boxes.0.name", "X" * 34, "before.boxes[0].name: at most 33 characters, got 34"),
        (
            "before.boxes.0.detail",
            "X" * 43,
            "before.boxes[0].detail: at most 42 characters, got 43",
        ),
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
        (
            "before.arrows.0.label",
            "X" * 28,
            "before.arrows[0].label: at most 27 characters, got 28",
        ),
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
    if " characters, got " in error:
        assert str(caught.value) == error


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


def _note_run(ledger: Ledger, repo: Path, change: str, *, run_fields=None, **task_fields) -> str:
    files = {"src/pkg/a.py": "import src.pkg.sub.b\n", "src/pkg/sub/b.py": "pass\n"}
    if change == "removed-file":
        files["src/pkg/unplaced.py"] = "pass\n"
    before = _commit_map(repo, PART + SECOND, files)
    if change == "removed-link":
        _put(repo, "src/pkg/a.py", "pass\n")
    elif change == "dependency":
        _put(repo, "pyproject.toml", '[project]\ndependencies = ["Some_Dep"]\n')
    elif change == "file":
        _put(repo, "src/pkg/sub/new.py", "pass\n")
    elif change == "removed-file":
        (repo / "src/pkg/unplaced.py").unlink()
    elif change == "unavailable":
        _put(repo, MAP_PATH, "[[broken")
    elif change == "no-map":
        (repo / MAP_PATH).unlink()
    else:
        raise AssertionError(change)
    after = _commit_at(repo, change, NOW)
    task = _seed_task(ledger, repo, "goal", **task_fields)
    return _seed_run(
        ledger,
        repo,
        "landed-note",
        task,
        base_commit=before,
        head_commit=after,
        cost_usd=1.5,
        **(run_fields or {}),
    )


@pytest.mark.parametrize(
    ("change", "facts"),
    [
        ("file", {**EMPTY, "files_added": [{"path": "src/pkg/sub/new.py", "part": SECOND_REF}]}),
        (
            "removed-file",
            {**EMPTY, "files_removed": [{"path": "src/pkg/unplaced.py", "part": None}]},
        ),
        ("no-map", None),
        ("removed-link", {**EMPTY, "links_removed": [{"from": FIRST, "to": SECOND_REF}]}),
        ("dependency", {**EMPTY, "dependencies_added": ["some-dep"]}),
    ],
)
def test_qualifying_structure(ledger, tmp_project, change, facts):
    run = _note_run(ledger, tmp_project, change)
    eligible = _eligible_change(ledger, run)
    assert (eligible.structure if eligible else None) == facts


def test_refuses_unavailable_range_or_nonlanding(ledger, tmp_project, monkeypatch):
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
    pr = _seed_run(ledger, tmp_project, "opened-pr", task, delivery="pr", ended_at=NOW)
    ledger.append_event(pr, "helmraiser", "delivered", {})
    monkeypatch.setattr(progress, "_git", lambda *_: pytest.fail("unexpected Git read"))
    with pytest.raises(StructureNoteError, match="pull request is not merged yet"):
        _eligible_change(ledger, pr)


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


def test_prompt_uses_the_reviewed_range_and_task_snapshot(ledger, tmp_path, git_init, monkeypatch):
    # The exact patch below assumes Git's default diff prefixes and blob abbreviations.
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    monkeypatch.delenv("GIT_CONFIG_PARAMETERS", raising=False)
    tmp_project = tmp_path / "isolated-project"
    tmp_project.mkdir()
    git_init(tmp_project)
    _git(tmp_project, "config", "core.abbrev", "7")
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


@pytest.mark.parametrize("unsupported", [False, True])
def test_note_patch_git_failure_diagnostic(ledger, tmp_project, monkeypatch, unsupported):
    run = _note_run(ledger, tmp_project, "removed-link")
    eligible = _eligible_change(ledger, run)
    assert eligible is not None

    def fail_patch(repo, *args):
        option = f"--attr-source={eligible.endpoints[1]}"
        assert repo == tmp_project and args[:2] == (option, "diff")
        stderr = (
            f"unknown option: {option}\n".encode() if unsupported else b"fatal: invalid object\n"
        )
        raise subprocess.CalledProcessError(
            129 if unsupported else 128, ["git", *args], stderr=stderr
        )

    monkeypatch.setattr(structure_change, "_run_git", fail_patch)
    message = (
        r"upgrade Git to a version that supports --attr-source"
        if unsupported
        else r"^cannot read run patch$"
    )
    with pytest.raises(ProgressProjectError, match=message):
        _build_prompt(eligible)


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


def test_scope_includes_scripts_and_manifests_at_exact_paths(tmp_project):
    route = "src/pkg/sub/[route].tsx"
    retired = "src/pkg/sub/[retired]"
    before = _commit_map(
        tmp_project,
        PART + SECOND,
        {
            route: "// OLD_ROUTE\n",
            "package.json": "{}\n",
            f"{retired}/worker.py": "pass\n",
            f"{retired}/pyproject.toml": '[project]\ndependencies = ["DELETED_MANIFEST_DEP"]\n',
        },
    )
    (tmp_project / retired / "worker.py").unlink()
    (tmp_project / retired / "pyproject.toml").unlink()
    (tmp_project / "src/pkg/sub/r.tsx").symlink_to("GLOB_DECOY")
    _put(tmp_project, route, "// NEW_ROUTE\n")
    _put(tmp_project, "package.json", '{"dependencies":{"ROOT_DEP":"1"}}\n')
    _put(tmp_project, "src/pkg/sub/package.json", '{"name":"NESTED_PACKAGE"}\n')
    _put(tmp_project, "package-lock.json", '"LOCK_FILE"\n')
    _put(tmp_project, "src/pkg/sub/package-lock.json", '"NESTED_LOCK"\n')
    _put(tmp_project, "src/pkg/sub/view.test.tsx", "// TEST_CODE\n")
    _put(tmp_project, "src/pkg/sub/view.d.ts", "// DECLARATION_CODE\n")
    _put(tmp_project, "src/pkg/sub/tsconfig.app.json", '{"extends":"CONFIG_FILE"}\n')
    after = _commit_at(tmp_project, "Change script source and metadata", NOW)
    _, patch = structure_change.structure_note_material(tmp_project, before, after)
    for present in (
        b"OLD_ROUTE",
        b"NEW_ROUTE",
        b"ROOT_DEP",
        b"NESTED_PACKAGE",
        b"DELETED_MANIFEST_DEP",
    ):
        assert present in patch
    for absent in (
        b"GLOB_DECOY",
        b"LOCK_FILE",
        b"NESTED_LOCK",
        b"TEST_CODE",
        b"DECLARATION_CODE",
        b"CONFIG_FILE",
    ):
        assert absent not in patch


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


@pytest.mark.parametrize("env", [None, {"PIN": 12345678}])
def test_prompt_matches_task_loader_environment(ledger, tmp_project, env):
    body = "A declared value: 12345678"
    run = _note_run(ledger, tmp_project, "dependency", body=body, env=env)
    eligible = _eligible_change(ledger, run)
    assert eligible is not None
    prompt = json.loads(_build_prompt(eligible))
    assert prompt["task_body"] == (body.replace("12345678", "<redacted:PIN>") if env else body)


_PROVIDER = "sample"
_MODEL = "sample/configured:high"
_NOTE_CONFIG = {"profiles": {"review": _MODEL}, "subscriptions": {_PROVIDER: {"stop_at": 0.8}}}
_USAGE_EVENT = PiEvent(
    "message_end",
    {
        "message": {
            "role": "assistant",
            "usage": {
                "input": 7,
                "cacheRead": 3,
                "output": 8,
                "cost": {"total": 0.08},
            },
        }
    },
)


@pytest.fixture
def note_usage(monkeypatch):
    monkeypatch.setattr(spend, "live_for", lambda *_: {})
    monkeypatch.setattr(spend, "usage", lambda *_, **__: {})


def _note_events(ledger, run_id):
    events = ledger.events(run_id, types=("structure_note",))
    assert all(event["source"] == "helmraiser" for event in events)
    return events


@pytest.mark.parametrize("change", ["removed-link", "dependency", "file", "removed-file"])
def test_eligible_run_attempts_one_private_session(ledger, tmp_project, note_usage, change):
    run = _note_run(ledger, tmp_project, change, models={"review": "task/override"})

    class InspectSession(ScriptedPiAdapter):
        async def run(self, req, on_event, run_id):
            assert req.cwd != tmp_project and list(req.cwd.iterdir()) == []
            assert req.cwd.parent.stat().st_mode & 0o777 == 0o700
            assert req.session_dir == req.cwd.parent / "run" / "sessions"
            assert req.session_dir.is_dir()
            assert req.system_prompt_replace.read_text() == STRUCTURE_NOTE_DIRECTIVE
            assert req.system_prompt_path is None
            assert req.env == {}
            assert req.model.render() == _MODEL
            assert req.stage == "structure_note" and req.timeout_s == 300 and not req.rpc
            assert req.tools == () and req.no_session and not req.context_files
            assert req.extra_args == ("--no-skills",)
            assert run_id != run and UUID(run_id).version == 4
            assert req.session_id != run
            return await super().run(req, on_event, run_id)

    adapter = InspectSession(
        {
            "structure_note": PiScript(
                final_text=json.dumps(SAMPLE), usage=Usage(20, 10, 0.02), events=[_USAGE_EVENT]
            )
        }
    )
    result = generate_structure_note(ledger, run, config=_NOTE_CONFIG, adapter=adapter)
    assert result == {
        "outcome": "succeeded",
        "model": _MODEL,
        "cost_usd": 0.02,
        "tokens_in": 20,
        "tokens_out": 10,
        "note": SAMPLE,
    }
    assert len(adapter.calls) == 1 and not adapter.calls[0].cwd.parent.exists()
    assert [event["payload"] for event in _note_events(ledger, run)] == [result]


@pytest.mark.parametrize(
    "gate", ["no-map", "held", "stop_at", "new_hold", "unpicked", "new_pair", "no_model"]
)
def test_refusals_do_not_attempt(ledger, tmp_project, monkeypatch, note_usage, gate):
    run = _note_run(ledger, tmp_project, "no-map" if gate == "no-map" else "dependency")
    adapter = ScriptedPiAdapter()
    config = _NOTE_CONFIG
    if gate == "unpicked":
        _unpicked_pair(ledger, run)
    if gate == "no_model":
        config = {"profiles": {"review": ""}}
    if gate in ("no-map", "held", "unpicked", "no_model"):
        monkeypatch.setattr(spend, "live_for", lambda *_: pytest.fail("unexpected usage lookup"))
    if gate == "no-map":
        from helmraiser import config as config_module

        monkeypatch.setattr(
            config_module, "load_config", lambda: pytest.fail("unexpected config load")
        )
        config = None
    if gate == "held":
        ledger.hold_provider(_PROVIDER, structure_note.time.time() + 300, "held")
    if gate == "stop_at":
        monkeypatch.setattr(
            spend, "usage", lambda *_, **__: {_PROVIDER: {"week": {"fraction": 0.8}}}
        )
    if gate in ("new_hold", "new_pair"):

        def live_usage(*_):
            if gate == "new_hold":
                ledger.hold_provider(_PROVIDER, structure_note.time.time() + 300, "held")
            else:
                _unpicked_pair(ledger, run)
            return {}

        monkeypatch.setattr(spend, "live_for", live_usage)
    if gate in ("unpicked", "new_pair", "no_model"):
        with pytest.raises(
            StructureNoteError,
            match="models not configured" if gate == "no_model" else "unpicked pair",
        ):
            generate_structure_note(ledger, run, config=config, adapter=adapter)
    else:
        result = generate_structure_note(ledger, run, config=config, adapter=adapter)
        reasons = {
            "no-map": "no structure change",
            "held": "is held",
            "stop_at": "at or above stop_at (week)",
            "new_hold": "is held",
        }
        assert result["outcome"] == "skipped" and reasons[gate] in result["reason"]
    assert adapter.calls == [] and _note_events(ledger, run) == []


def test_quota_hold_expires_and_contract_failure_pauses_dispatch(
    ledger, tmp_project, monkeypatch, note_usage
):
    run = _note_run(ledger, tmp_project, "dependency")
    clock = SimpleNamespace(now=NOW)
    monkeypatch.setattr(structure_note, "time", SimpleNamespace(time=lambda: clock.now))
    adapter = ScriptedPiAdapter(
        {
            "structure_note": [
                PiScript(
                    ok=False,
                    error_kind="quota",
                    error_message="quota hit",
                    final_text="unrecorded reply",
                ),
                PiScript(
                    ok=False,
                    error_kind="contract",
                    error_message="unreadable usage",
                    final_text="unrecorded reply",
                ),
            ]
        }
    )
    before = ledger.get_run(run)
    quota = generate_structure_note(ledger, run, config=_NOTE_CONFIG, adapter=adapter)
    assert quota["outcome"] == "failed" and "quota" in quota["error"]
    assert quota["failure_kind"] == "quota"
    assert ledger.provider_holds(NOW, prune_expired=False)[_PROVIDER] == {
        "until": NOW + PAUSE_SECONDS,
        "detail": "quota hit",
        "manual": False,
    }
    skipped = generate_structure_note(ledger, run, config=_NOTE_CONFIG, adapter=adapter)
    assert skipped["outcome"] == "skipped"
    clock.now += PAUSE_SECONDS
    contract = generate_structure_note(ledger, run, config=_NOTE_CONFIG, adapter=adapter)
    assert contract["outcome"] == "failed" and contract["error"].startswith("pi_contract:")
    assert "failure_kind" not in contract
    assert "JSON usage contract" in ledger.is_paused()["reason"]
    assert [event["payload"] for event in _note_events(ledger, run)] == [quota, contract]
    assert len(adapter.calls) == 2 and ledger.get_run(run) == before
    assert all(not call.cwd.parent.exists() for call in adapter.calls)


@pytest.mark.parametrize("failure", ["timeout", "raised", "term", "aborted", "sandbox"])
def test_failure_cleans_private_files_and_records_usage(ledger, tmp_project, note_usage, failure):
    run = _note_run(ledger, tmp_project, "removed-link")
    previous_handler = signal.getsignal(signal.SIGTERM)

    sandbox_message = "Install srt, or set isolation.intake_unsandboxed: true"

    def fail(_):
        if failure == "sandbox":
            raise IntakeSandboxError(sandbox_message)
        if failure == "raised":
            raise RuntimeError("private reply")
        if failure == "term":
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

    adapter = ScriptedPiAdapter(
        {
            "structure_note": PiScript(
                ok=False,
                error_kind="aborted" if failure == "aborted" else "timeout",
                error_message="private reply",
                usage=Usage(5, 6, 0.04),
                events=[_USAGE_EVENT],
                action=fail,
                files=[("spill", "private")],
            )
        }
    )
    result = generate_structure_note(ledger, run, config=_NOTE_CONFIG, adapter=adapter)
    assert result["outcome"] == "failed"
    assert (
        result["error"]
        == {
            "timeout": "pi structure note timed out",
            "raised": "pi structure note session failed",
            "term": "interrupted",
            "aborted": "interrupted",
            "sandbox": sandbox_message,
        }[failure]
    )
    if failure in {"term", "aborted"}:
        assert result["failure_kind"] == "interrupted"
    else:
        assert "failure_kind" not in result
    assert (result["tokens_in"], result["tokens_out"], result["cost_usd"]) == (
        (5, 6, 0.04) if failure in {"timeout", "aborted"} else (10, 8, 0.08)
    )
    assert signal.getsignal(signal.SIGTERM) is previous_handler
    assert len(adapter.calls) == 1 and not adapter.calls[0].cwd.parent.exists()
    assert [event["payload"] for event in _note_events(ledger, run)] == [result]


def test_latest_checked_success_and_unchanged_run(ledger, tmp_project, note_usage):
    run = _note_run(ledger, tmp_project, "dependency")
    ledger.append_event(run, "helmraiser", "review_verdict", {"verdict": "accept"})
    ledger.record_approval(run, "merge", "approved")
    before = ledger.get_run(run), ledger.events(run), ledger.approvals(run)
    second = {**SAMPLE, "title": "A clearer explanation"}
    adapter = ScriptedPiAdapter(
        {
            "structure_note": [
                PiScript(final_text=json.dumps(SAMPLE)),
                PiScript(final_text="private reply"),
                PiScript(final_text=json.dumps(second)),
            ]
        }
    )
    assert latest_structure_note([]) is None
    for expected in [SAMPLE, SAMPLE, second]:
        result = generate_structure_note(ledger, run, config=_NOTE_CONFIG, adapter=adapter)
        assert _note_events(ledger, run)[-1]["payload"] == result
        assert latest_structure_note(ledger.events(run)) == expected
    assert len(set(adapter.run_ids)) == len(adapter.calls) == 3
    events = _note_events(ledger, run)
    assert [event["payload"]["outcome"] for event in events] == ["succeeded", "failed", "succeeded"]
    assert (
        events[1]["payload"]["error"] == "reply: invalid JSON"
        and "note" not in events[1]["payload"]
    )
    ledger.append_event(
        run, "helmraiser", "structure_note", {"outcome": "succeeded", "note": {"title": "invalid"}}
    )
    ledger.append_event(run, "helmraiser", "structure_note", None)
    assert latest_structure_note(ledger.events(run)) == second
    assert (
        ledger.get_run(run),
        ledger.events(run, types=("review_verdict",)),
        ledger.approvals(run),
    ) == before


def test_pending_candidates_use_landing_time_and_project_registration(
    ledger, tmp_project, tmp_path, monkeypatch
):
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_project, target_is_directory=True)
    missing = tmp_path / "missing"
    unregistered = tmp_path / "unregistered"
    unregistered.mkdir()
    cutoff = NOW - 8 * 86400
    task = _seed_task(ledger, tmp_project, "work")
    alias_task = _seed_task(ledger, alias, "work")
    missing_task = _seed_task(ledger, missing, "work")
    with ledger._write() as conn:
        conn.execute("UPDATE tasks SET updated_at = ?", (NOW - 90 * 86400,))
    for key, ts, kwargs in [
        ("cutoff", cutoff, {}),
        ("old", cutoff - 1, {}),
        ("future", NOW + 1, {}),
        ("tie-z", NOW - 2, {}),
        ("tie-a", NOW - 2, {}),
        ("open", NOW, {"delivery": "pr"}),
        ("draft", NOW, {"status": "awaiting_approval"}),
        ("merged", cutoff - 1, {"started_at": cutoff - 2, "delivery": "pr"}),
    ]:
        _seed_run(ledger, tmp_project, key, task, ended_at=ts, **kwargs)
    _append_event_at(ledger, "open", NOW, "delivered")
    _append_event_at(ledger, "merged", NOW, "land", result="merged")
    _seed_run(ledger, alias, "aliased", alias_task, ended_at=NOW - 1)
    _seed_run(ledger, missing, "missing", missing_task, ended_at=NOW)
    _seed_run(ledger, unregistered, "unregistered", task, ended_at=NOW)
    pair_task = _seed_task(ledger, tmp_project, "pair")
    _unpicked_pair(ledger, _seed_run(ledger, tmp_project, "blinded", pair_task, ended_at=NOW))
    monkeypatch.setattr(progress, "_git", lambda *_: pytest.fail("unexpected Git read"))
    monkeypatch.setattr(ScriptedPiAdapter, "run", lambda *_: pytest.fail("unexpected adapter call"))

    def ids(scope):
        return [candidate.run_id for candidate in _pending_candidates(ledger, scope, now=NOW)]

    assert ids(ProjectScope.of()) == ["merged", "aliased", "tie-a", "tie-z", "cutoff"]
    assert ids(ProjectScope.of([alias])) == ["aliased"]
    assert ids(ProjectScope.of(exclude=[alias])) == ["merged", "tie-a", "tie-z", "cutoff"]
    assert not ledger._get_conn().in_transaction


def test_pending_candidates_use_only_current_notes_and_failures(ledger, tmp_project):
    task = _seed_task(ledger, tmp_project, "work")
    success = {"outcome": "succeeded", "note": SAMPLE}
    failed = {"outcome": "failed", "error": "interrupted"}  # Old, unclassified failure counts.
    quota = {"outcome": "failed", "failure_kind": "quota", "error": "arbitrary text"}
    interrupted = {**quota, "failure_kind": "interrupted"}
    boundary = None
    for run, history in [
        ("already-noted", [success, failed]),
        ("one-failure", [failed, quota, interrupted]),
        ("two-failures", [failed, failed, quota, interrupted]),
        ("transient", [quota, quota, interrupted]),
        ("reworked", [success, boundary, success, failed, failed, boundary, failed]),
        ("failed-since-rework", [success, boundary, failed, failed]),
    ]:
        _seed_run(ledger, tmp_project, run, task, ended_at=NOW)
        for entry in history:
            if entry is boundary:
                _append_event_at(ledger, run, NOW, "rework_requested")
            else:
                _append_event_at(ledger, run, NOW, "structure_note", **entry)

    candidates = _pending_candidates(ledger, ProjectScope.of(), now=NOW)
    assert [candidate.run_id for candidate in candidates] == [
        "one-failure",
        "reworked",
        "transient",
    ]


@pytest.fixture
def pending_clock(monkeypatch):
    clock = SimpleNamespace(now=NOW, monotonic=time.monotonic, sleep=time.sleep)
    clock.time = lambda: clock.now
    monkeypatch.setattr(structure_note, "time", clock)
    return clock


def _pending_template(ledger, project, change):
    return ledger.get_run(
        _note_run(ledger, project, change, run_fields={"ended_at": NOW - 9 * 86400})
    )


def _pending_run(ledger, project, name, template, offset=0, **overrides):
    task = _seed_task(ledger, project, name, body=f"Explain {name}.")
    return _seed_run(
        ledger,
        project,
        name,
        task,
        **{
            "base_commit": template["base_commit"],
            "head_commit": template["head_commit"],
            "ended_at": NOW + offset,
            **overrides,
        },
    )


def _pending(ledger, adapter, config=_NOTE_CONFIG):
    return generate_pending_structure_notes(
        ledger, config=config, scope=ProjectScope.of(), adapter=adapter
    )


def test_pending_retries_only_once_and_continues_after_bad_runs(
    ledger, tmp_project, note_usage, pending_clock, monkeypatch
):
    template = _pending_template(ledger, tmp_project, "dependency")
    good = _pending_run(ledger, tmp_project, "good", template, -4)
    broken = _pending_run(ledger, tmp_project, "broken", template, -3, base_commit=None)
    timeout = _pending_run(ledger, tmp_project, "timeout", template, -2)
    no_change = _pending_run(
        ledger, tmp_project, "no-change", template, -1, base_commit=template["head_commit"]
    )
    bad = _pending_run(ledger, tmp_project, "bad", template)
    compare = structure_change.compare_structure

    def compare_without_snapshot(*args):
        if ledger._get_conn().in_transaction:
            pytest.fail("Git comparison inside a transaction")
        return compare(*args)

    monkeypatch.setattr(structure_change, "compare_structure", compare_without_snapshot)

    def check_adapter(_):
        if ledger._get_conn().in_transaction:
            pytest.fail("adapter call inside a transaction")

    adapter = ScriptedPiAdapter(
        prompts={
            "Explain bad.": PiScript(final_text="private reply", action=check_adapter),
            "Explain timeout.": PiScript(ok=False, error_kind="timeout", action=check_adapter),
            "Explain good.": PiScript(final_text=json.dumps(SAMPLE), action=check_adapter),
        }
    )
    first, interrupted = _pending(ledger, adapter)
    assert not interrupted
    assert [row["run_id"] for row in first] == [bad, timeout, broken, good]
    assert first[0]["error"] == "reply: invalid JSON"
    assert first[1]["error"] == "pi structure note timed out"
    assert first[2] == {
        "run_id": broken,
        "project": str(tmp_project),
        "error": "run commit range is missing",
    }
    assert first[3]["note"] == SAMPLE
    assert _pending(ledger, adapter) == (first[:3], False)
    assert _pending(ledger, adapter) == ([], False)
    assert len(adapter.calls) == 5
    assert _note_events(ledger, no_change) == []
    assert [event["payload"] for event in _note_events(ledger, broken)] == [
        {"outcome": "failed", "error": "run commit range is missing"}
    ] * 2


@pytest.mark.parametrize("update", ["success", "counted-failure"])
@pytest.mark.parametrize("when", ["earlier-run", "during-preparation"])
def test_pending_rechecks_note_and_retry_limit(
    ledger, tmp_project, pending_clock, note_usage, monkeypatch, update, when
):
    template = _pending_template(ledger, tmp_project, "file")
    first = _pending_run(ledger, tmp_project, "first", template)
    changed = _pending_run(ledger, tmp_project, "changed", template, -1)
    last = _pending_run(ledger, tmp_project, "last", template, -2)
    failed = {"outcome": "failed", "error": "reply: invalid JSON"}
    if update == "counted-failure":
        ledger.append_event(changed, "helmraiser", "structure_note", failed)
    new_event = {"outcome": "succeeded", "note": SAMPLE} if update == "success" else failed

    def complete_manual_note(_):
        with Ledger(ledger.db_path) as manual:
            manual.append_event(changed, "helmraiser", "structure_note", new_event)

    if when == "during-preparation":
        build = structure_note._build_prompt

        def build_prompt(eligible):
            if "Explain changed." in eligible.task_snapshot:
                complete_manual_note(None)
            return build(eligible)

        monkeypatch.setattr(structure_note, "_build_prompt", build_prompt)
    adapter = ScriptedPiAdapter(
        {"structure_note": PiScript(final_text=json.dumps(SAMPLE))},
        prompts={
            "Explain first.": PiScript(
                final_text=json.dumps(SAMPLE),
                action=complete_manual_note if when == "earlier-run" else None,
            )
        },
    )
    notes, interrupted = _pending(ledger, adapter)
    assert not interrupted and [row["run_id"] for row in notes] == [first, last]
    assert len(adapter.calls) == 2 and all(
        "Explain changed." not in req.prompt for req in adapter.calls
    )
    assert [event["payload"] for event in _note_events(ledger, changed)] == (
        [new_event] if update == "success" else [failed, failed]
    )


def test_pending_isolates_corrupt_event_histories(ledger, tmp_project, pending_clock, note_usage):
    template = _pending_template(ledger, tmp_project, "file")
    unreadable_landing = _pending_run(ledger, tmp_project, "old-pr", template, delivery="pr")
    outside_window = _pending_run(ledger, tmp_project, "old-notes", template, -9 * 86400)
    unreadable_notes = _pending_run(ledger, tmp_project, "broken-history", template, -1)
    good = _pending_run(ledger, tmp_project, "good", template, -2)
    _append_event_at(ledger, unreadable_landing, NOW - 9 * 86400, "land", result="merged")
    for run in (outside_window, unreadable_notes, good):
        ledger.append_event(run, "helmraiser", "structure_note", {"outcome": "failed"})
    corrupt = "PRIVATE CORRUPT DATA"
    with ledger._write() as conn:
        conn.execute(
            "UPDATE run_events SET payload = ? WHERE run_id IN (?, ?, ?, ?)",
            (corrupt, unreadable_landing, outside_window, unreadable_notes, good),
        )
    ledger.append_event(good, "helmraiser", "rework_requested", {})

    adapter = ScriptedPiAdapter({"structure_note": PiScript(final_text=json.dumps(SAMPLE))})
    [error, success], interrupted = _pending(ledger, adapter)
    assert not interrupted and len(adapter.calls) == 1
    assert error == {
        "run_id": unreadable_notes,
        "project": str(tmp_project),
        "error": "cannot read the run's structure note history",
    }
    assert success["run_id"] == good and success["note"] == SAMPLE
    # The two new, readable failures still count even though an older row is unreadable.
    assert _pending(ledger, adapter) == ([error], False)
    assert _pending(ledger, adapter) == ([], False)
    assert len(adapter.calls) == 1


def test_pending_quota_and_interruption_do_not_spend_retries(
    ledger, tmp_project, pending_clock, note_usage
):
    run = _note_run(ledger, tmp_project, "file")
    adapter = ScriptedPiAdapter(
        {
            "structure_note": [
                PiScript(ok=False, error_kind="quota"),
                PiScript(ok=False, error_kind="aborted"),
                PiScript(final_text="invalid reply"),
                PiScript(ok=False, error_kind="timeout"),
            ]
        }
    )
    for kind in ("quota", "interrupted", None, None):
        notes, interrupted = _pending(ledger, adapter)
        [row] = notes
        assert row["run_id"] == run and row["outcome"] == "failed"
        assert row.get("failure_kind") == kind and interrupted == (kind == "interrupted")
        if kind == "quota":
            [skipped], interrupted = _pending(ledger, adapter)
            assert not interrupted and skipped["outcome"] == "skipped"
            pending_clock.now += PAUSE_SECONDS
    assert _pending(ledger, adapter) == ([], False)
    assert len(adapter.calls) == len(_note_events(ledger, run)) == 4


def test_pending_provider_skips_and_ten_call_limit(
    ledger, tmp_project, tmp_path, git_init, pending_clock, note_usage, monkeypatch
):
    template = _pending_template(ledger, tmp_project, "file")
    for i in range(11):
        _pending_run(ledger, tmp_project, f"call-{i:02}", template, -1)
    skips = []
    for provider, reason in [("at-limit", "is at or above stop_at (week)"), ("held", "is held")]:
        project = tmp_path / provider
        project.mkdir()
        git_init(project)
        base = _commit_map(project, PART, {"src/pkg/a.py": "pass\n"})
        _put(project, "src/pkg/new.py", "pass\n")
        head = _commit_at(project, "Add file", NOW)
        _pending_run(ledger, project, provider, {"base_commit": base, "head_commit": head})
        _put(project, ".helmraiser/project.toml", f'[models]\nreview = "{provider}/reviewer"\n')
        skips.append(
            {
                "run_id": provider,
                "project": str(project),
                "outcome": "skipped",
                "reason": f"review provider {provider} {reason}",
            }
        )
    ledger.hold_provider("held", NOW + 100, "manual")
    monkeypatch.setattr(spend, "usage", lambda *_, **__: {"at-limit": {"week": {"fraction": 0.8}}})
    config = {**_NOTE_CONFIG, "subscriptions": {"at-limit": {"stop_at": 0.8}}}
    adapter = ScriptedPiAdapter({"structure_note": PiScript(final_text=json.dumps(SAMPLE))})
    append = ledger.append_event
    write_errors = []

    def fail_tenth_write(run, *args, **kwargs):
        if run == "call-09":
            write_errors.append(run)
            raise sqlite3.OperationalError("write failed")
        return append(run, *args, **kwargs)

    monkeypatch.setattr(ledger, "append_event", fail_tenth_write)
    notes, interrupted = _pending(ledger, adapter, config)
    assert not interrupted
    assert notes[:2] == skips
    assert [row["run_id"] for row in notes[2:]] == [f"call-{i:02}" for i in range(10)]
    assert len(adapter.calls) == 10
    assert write_errors == ["call-09"]
    assert notes[-1]["error"] == "could not finish the structure note attempt"
    assert all(call.model.render() == _MODEL for call in adapter.calls)
    for run in ("call-09", "call-10", "held", "at-limit"):
        assert _note_events(ledger, run) == []


def test_pending_continues_if_preparation_failure_cannot_be_saved(
    ledger, tmp_project, pending_clock, note_usage, monkeypatch
):
    template = _pending_template(ledger, tmp_project, "dependency")
    broken = _pending_run(ledger, tmp_project, "broken", template, base_commit=None)
    good = _pending_run(ledger, tmp_project, "good", template, -1)
    append = ledger.append_event

    def fail_write(run, *args, **kwargs):
        if run == broken:
            raise sqlite3.OperationalError("not saved")
        return append(run, *args, **kwargs)

    monkeypatch.setattr(ledger, "append_event", fail_write)
    adapter = ScriptedPiAdapter({"structure_note": PiScript(final_text=json.dumps(SAMPLE))})
    [failure, success], interrupted = _pending(ledger, adapter)
    assert not interrupted and len(adapter.calls) == 1
    assert failure == {
        "run_id": broken,
        "project": str(tmp_project),
        "error": "could not record the structure note failure",
    }
    assert success["run_id"] == good and success["note"] == SAMPLE
    assert _note_events(ledger, broken) == []


@pytest.mark.parametrize("after_commit", [False, True], ids=["before-commit", "after-commit"])
def test_pending_recovers_interrupted_preparation_failure(
    ledger, tmp_project, pending_clock, note_usage, monkeypatch, after_commit
):
    template = _pending_template(ledger, tmp_project, "file")
    broken = _pending_run(ledger, tmp_project, "broken", template, base_commit=None)
    later = _pending_run(ledger, tmp_project, "later", template, -1)
    write = ledger._write

    @contextmanager
    def interrupt_first_write():
        monkeypatch.setattr(ledger, "_write", write)
        with write() as conn:
            yield conn
            assert conn.in_transaction
            if not after_commit:
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        raise KeyboardInterrupt

    monkeypatch.setattr(ledger, "_write", interrupt_first_write)
    adapter = ScriptedPiAdapter()
    rows, interrupted = _pending(ledger, adapter)
    assert interrupted and not ledger._get_conn().in_transaction
    assert adapter.calls == [] and _note_events(ledger, later) == []
    if after_commit:
        result = {"error": "run commit range is missing"}
    else:
        result = {"outcome": "failed", "error": "interrupted", "failure_kind": "interrupted"}
    assert rows == [{"run_id": broken, "project": str(tmp_project), **result}]
    [event] = _note_events(ledger, broken)
    assert event["payload"] == {"outcome": "failed", **result}


@pytest.mark.parametrize("interrupt", ["term", "ctrl-c", "before-adapter", "write-error"])
def test_pending_interrupt_records_current_run_and_stops(
    ledger, tmp_project, pending_clock, note_usage, monkeypatch, interrupt
):
    template = _pending_template(ledger, tmp_project, "file")
    first = _pending_run(ledger, tmp_project, "first", template)
    middle = _pending_run(ledger, tmp_project, "middle", template, -1)
    last = _pending_run(ledger, tmp_project, "later", template, -2)
    previous_handler = signal.getsignal(signal.SIGTERM)

    def stop(_):
        if interrupt == "term":
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        else:
            raise KeyboardInterrupt

    if interrupt == "write-error":
        append = ledger.append_event

        def fail_write(run, *args, **kwargs):
            if run == middle:
                raise sqlite3.OperationalError("not saved")
            return append(run, *args, **kwargs)

        monkeypatch.setattr(ledger, "append_event", fail_write)
    if interrupt == "before-adapter":
        build = structure_note._build_prompt

        def interrupt_prompt(eligible):
            if "Explain middle." in eligible.task_snapshot:
                raise KeyboardInterrupt
            return build(eligible)

        monkeypatch.setattr(structure_note, "_build_prompt", interrupt_prompt)
    adapter = ScriptedPiAdapter(
        {
            "structure_note": [
                PiScript(final_text=json.dumps(SAMPLE)),
                PiScript(action=stop, files=[("spill", "private")], events=[_USAGE_EVENT]),
            ]
        }
    )
    rows, interrupted = _pending(ledger, adapter)
    assert interrupted and [row["run_id"] for row in rows] == [first, middle]
    assert rows[0]["outcome"] == "succeeded"
    failure = {"outcome": "failed", "error": "interrupted", "failure_kind": "interrupted"}
    if interrupt != "before-adapter":
        failure.update(model=_MODEL, cost_usd=0.08, tokens_in=10, tokens_out=8)
    if interrupt == "write-error":
        failure["error"] = "interrupted; could not record the structure note failure"
    assert rows[1] == {"run_id": middle, "project": str(tmp_project), **failure}
    assert [event["payload"] for event in _note_events(ledger, middle)] == (
        [] if interrupt == "write-error" else [failure]
    )
    assert _note_events(ledger, last) == []
    assert len(adapter.calls) == (1 if interrupt == "before-adapter" else 2)
    assert all(not call.cwd.parent.exists() for call in adapter.calls)
    assert signal.getsignal(signal.SIGTERM) is previous_handler


@pytest.mark.parametrize(
    "boundary", ["provider-hold", "before-write", "before-commit", "after-commit"]
)
def test_pending_recovers_interrupted_event_write(
    ledger, tmp_project, pending_clock, note_usage, monkeypatch, boundary
):
    template = _pending_template(ledger, tmp_project, "file")
    current = _pending_run(ledger, tmp_project, "current", template)
    later = _pending_run(ledger, tmp_project, "later", template, -1)
    adapter = ScriptedPiAdapter(
        {
            "structure_note": PiScript(
                final_text=json.dumps(SAMPLE),
                usage=Usage(4, 5, 0.06),
                ok=boundary != "provider-hold",
                error_kind="quota" if boundary == "provider-hold" else None,
            )
        }
    )
    append, write = ledger.append_event, ledger._write
    injected = False

    @contextmanager
    def interrupt_before_commit():
        with write() as conn:
            yield conn
            assert conn.in_transaction
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

    def interrupt_once(run, *args, **kwargs):
        nonlocal injected
        if run != current or injected:
            return append(run, *args, **kwargs)
        injected = True
        if boundary == "after-commit":
            append(run, *args, **kwargs)
        elif boundary == "before-commit":
            with monkeypatch.context() as patch:
                patch.setattr(ledger, "_write", interrupt_before_commit)
                append(run, *args, **kwargs)
            pytest.fail("signal did not interrupt the transaction")
        raise KeyboardInterrupt

    if boundary == "provider-hold":
        hold = ledger.hold_provider

        def interrupt_hold(*args):
            nonlocal injected
            injected = True
            with monkeypatch.context() as patch:
                patch.setattr(ledger, "_write", interrupt_before_commit)
                hold(*args)
            pytest.fail("signal did not interrupt the provider hold")

        monkeypatch.setattr(ledger, "hold_provider", interrupt_hold)
    else:
        monkeypatch.setattr(ledger, "append_event", interrupt_once)
    [row], interrupted = _pending(ledger, adapter)
    assert interrupted and injected and len(adapter.calls) == 1
    assert not ledger._get_conn().in_transaction and not adapter.calls[0].cwd.parent.exists()
    assert ledger.provider_holds(NOW, prune_expired=False) == {}
    assert _note_events(ledger, later) == []
    payload = {"model": _MODEL, "cost_usd": 0.06, "tokens_in": 4, "tokens_out": 5}
    if boundary == "after-commit":
        payload.update(outcome="succeeded", note=SAMPLE)
    else:
        payload.update(outcome="failed", error="interrupted", failure_kind="interrupted")
    assert row == {"run_id": current, "project": str(tmp_project), **payload}
    [event] = _note_events(ledger, current)
    assert event["payload"] == payload and event["session_id"] == adapter.run_ids[0]


def test_pending_waiter_rechecks_after_first_pass_saves_note(
    ledger, tmp_project, pending_clock, note_usage, monkeypatch
):
    run = _note_run(ledger, tmp_project, "file")
    entered, contended = Event(), Event()
    flock = fcntl.flock

    def observe_contention(*args):
        try:
            return flock(*args)
        except BlockingIOError:
            contended.set()
            raise

    def wait_for_second_pass(_):
        entered.set()
        if not contended.wait(5):
            pytest.fail("second pass did not observe contention")

    monkeypatch.setattr(fcntl, "flock", observe_contention)
    first = ScriptedPiAdapter(
        {"structure_note": PiScript(final_text=json.dumps(SAMPLE), action=wait_for_second_pass)}
    )
    second = ScriptedPiAdapter()
    with Ledger(ledger.db_path) as other, ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(_pending, other, first)
        assert entered.wait(5)
        assert _pending(ledger, second) == ([], False)
        [row], interrupted = future.result(timeout=5)
    assert not interrupted and row["run_id"] == run and row["note"] == SAMPLE
    assert contended.is_set() and second.calls == []
    assert len(first.calls) == len(_note_events(ledger, run)) == 1
    assert (ledger.db_path.parent / "structure-note-pending.lock").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("interrupt", [False, True])
def test_pending_lock_timeout_or_interrupt_does_not_scan(
    ledger, pending_clock, monkeypatch, interrupt
):
    elapsed = 0.0
    scans = []
    original_handler = signal.getsignal(signal.SIGTERM)

    def sleep(delay):
        nonlocal elapsed
        if interrupt:
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        elapsed += delay

    monkeypatch.setattr(pending_clock, "monotonic", lambda: elapsed)
    monkeypatch.setattr(pending_clock, "sleep", sleep)
    monkeypatch.setattr(structure_note, "_PENDING_LOCK_TIMEOUT", 0.3)
    monkeypatch.setattr(
        structure_note, "_pending_candidates", lambda *a, **k: scans.append(k) or []
    )
    path = ledger.db_path.parent / "structure-note-pending.lock"
    adapter = ScriptedPiAdapter()
    with path.open("xb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if interrupt:
            assert _pending(ledger, adapter) == ([], True)
        else:
            with pytest.raises(StructureNoteError, match="timed out waiting for the pending"):
                _pending(ledger, adapter)
            assert elapsed == pytest.approx(0.3)
        assert scans == [] and adapter.calls == []
    assert signal.getsignal(signal.SIGTERM) is original_handler
    assert _pending(ledger, adapter) == ([], False)
    assert scans == [{"now": NOW}]
    assert path.is_file()
