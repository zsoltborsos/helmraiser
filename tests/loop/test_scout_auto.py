import copy
import subprocess
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from helmraiser.config import DEFAULT_CONFIG
from helmraiser.ledger import db
from helmraiser.ledger.db import Ledger
from helmraiser.loop import scout_auto
from helmraiser.task.loader import parse_task
from helmraiser.utils.markdown import parse_frontmatter, serialize_frontmatter
from tests.loop.test_scout_triage import seed_scout, verdict

TEST = "tests/test_widget.py"
DOC = "docs/guide.md"
CITED = "widget.py"
PROOF = {
    "name": "mutant",
    "run": "./check-mutant",
    "red_on_base": True,
    "red_output": "MUTANT SURVIVED: wrong widget",
}
FILES = (
    TEST,
    DOC,
    CITED,
    "tests/conftest.py",
    "tests/mocks/fake_pi.py",
    "tests/test_dir.py/test_git.py",
    "docs/AGENTS.md",
    "docs/Skills/usage.md",
    "docs/.claude/usage.md",
    "docs/.github/usage.md",
    "docs/Current_State.md",
)
NOW = 2_000_000_000.0


def git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, check=True, text=True
    ).stdout.strip()


@dataclass
class Case:
    repo: Path
    ledger: Ledger
    config: dict
    clock: SimpleNamespace
    commit: str
    data_dir: Path
    notes: Path
    scout: str
    task_id: str = ""
    session: str = "triage"

    @property
    def scout_config(self):
        return self.config["routing"]["scout"]

    @property
    def settings(self):
        return self.scout_config["auto_queue"]

    @property
    def path(self):
        return Path(self.row["source_path"])

    @property
    def row(self):
        return self.ledger.get_task(self.task_id)

    def new_draft(self, slug, lens="tests"):
        test = lens != "docs"
        path = self.repo / "drafts" / f"{slug}.md"
        path.parent.mkdir(exist_ok=True)
        fm = {
            "id": slug,
            "project": str(self.repo),
            "status": "draft",
            "size": "S",
            "risk": "normal",
            "title": f"False picture: {slug}" if test else f"Wrong instructions: {slug}",
            "paths": [TEST if test else DOC],
            "policy": "approve-plan-first",
            "priority": "high",
            "origin": {"kind": "fo", "session": "scout-origin"},
            "verify": [PROOF if test else {**PROOF, "red_output": "outdated instructions"}],
        }
        text = serialize_frontmatter(fm, "Repair the proof.\n")
        path.write_text(text)
        task_id = self.ledger.upsert_task(parse_task(text, path, self.config), text)
        self.ledger.create_scout_draft(
            task_id, self.scout, {"files": fm["paths"], "evidence": [f"{CITED}:1"]}
        )
        return task_id

    def amend(self, **fields):
        path = self.path
        parsed = parse_frontmatter(self.row["snapshot"])
        fm = parsed["frontmatter"]
        for key, value in fields.items():
            if value is None:
                fm.pop(key, None)
            else:
                fm[key] = value
        text = serialize_frontmatter(fm, parsed["body"])
        path.write_text(text)
        self.ledger.upsert_task(parse_task(text, path, self.config), text)

    def start_session(self, *, session=None, outcome="succeeded"):
        self.ledger.create_triage_session(
            {
                "id": session or self.session,
                "scout_id": self.scout,
                "project": str(self.repo),
                "model": "p/review",
                "outcome": outcome,
                "started_at": NOW - 1,
            }
        )

    def vote(self, decision="queue", *, session=None, task_id=None):
        self.ledger.record_triage_decisions(
            session or self.session,
            [
                verdict(
                    task_id or self.task_id,
                    decision=decision,
                    reason="private triage reason",
                    decided_at=NOW,
                )
            ],
        )

    def commit_change(self, path):
        (self.repo / path).write_text("changed\n")
        git(self.repo, "add", path)
        git(self.repo, "commit", "-qm", "change")


@pytest.fixture
def eligible_draft(tmp_path, monkeypatch, request):
    clock = SimpleNamespace(now=NOW - 2)
    monkeypatch.setattr(db, "time", SimpleNamespace(time=lambda: clock.now))
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    for name in FILES:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("original\n")
    notes = repo / ".helmraiser" / "notes.md"
    notes.parent.mkdir()
    notes.write_text("## Direction (today)\n\nUseful tests and documents.\n")
    (repo / "tests/test_link.py").symlink_to("test_widget.py")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "original")
    commit = git(repo, "rev-parse", "HEAD")
    config = copy.deepcopy(DEFAULT_CONFIG)
    data_dir = tmp_path / "data"
    lens = getattr(request, "param", "tests")
    with Ledger(data_dir / "helmraiser.db") as ledger:
        scout = seed_scout(ledger, repo, lens=lens, head_commit=commit, outcome="succeeded")
        case = Case(repo, ledger, config, clock, commit, data_dir, notes, scout)
        case.scout_config.update(triage=True, focus_projects=[str(repo)])
        case.settings["projects"] = [str(repo)]
        if lens == "docs":
            case.settings["kinds"].append("docs")
        case.task_id = case.new_draft("draft", lens)
        case.start_session()
        case.vote()
        yield case


def cheap_checks(case):
    settings = scout_auto._project_check(case.repo, case.ledger, case.config)
    draft = scout_auto._read_draft(case.repo, case.ledger, case.config, case.task_id, case.scout)
    scout_auto._kind_check(draft, settings)
    scout_auto._path_check(case.repo, draft.lens, draft.commit, draft.spec.paths)
    scout_auto._size_risk_check(draft.spec)
    scout_auto._staleness_check(
        case.ledger, draft, scout_auto._base_commit(draft.spec), draft.spec.paths
    )
    scout_auto._triage_check(case.ledger, draft, case.scout, case.session)


@pytest.mark.parametrize(
    "scenario, reason",
    [
        ("opt-in", "project is not enabled"),
        ("triage-off", "triage is off"),
        ("focus", "project is not a focus project"),
        ("paused", "project scouting is paused"),
        ("queue-paused", "queue is paused"),
        *(
            (case, "no readable Direction heading")
            for case in (
                "notes-missing",
                "paragraph",
                "fence",
                "notes-link",
                "truncated",
                "invalid-notes",
            )
        ),
        *(
            (case, "left for a person")
            for case in ("report", "drop", "no-verdict", "other-session", "session-failed")
        ),
        ("edited", "draft changed since triage started"),
        ("file-only", "draft file does not match the ledger snapshot"),
        ("source-link", "draft source is not a regular file"),
        ("gap", "test draft is not labelled False picture:"),
        *(
            (case, "test draft scope contains a non-test file")
            for case in ("production", "conftest", "mock")
        ),
        ("glob", "scope must contain only literal file paths"),
        ("size", "draft is not size S"),
        ("risk-high", "draft does not explicitly have normal risk"),
        ("risk-missing", "draft does not explicitly have normal risk"),
        *(
            (case, "not a regular file at the scout commit")
            for case in ("missing", "directory", "symlink")
        ),
        *(
            (case, "draft files changed since the scout")
            for case in ("citation", "declared", "named-base")
        ),
        ("unavailable-commit", "could not verify files at the scout commit"),
    ],
)
def test_cheap_draft_gates(eligible_draft, scenario, reason):
    c = eligible_draft
    cheap_checks(c)
    if scenario == "opt-in":
        c.settings["projects"] = []
    elif scenario == "triage-off":
        c.scout_config["triage"] = False
    elif scenario == "focus":
        c.scout_config["focus_projects"] = []
    elif scenario == "paused":
        c.scout_config["paused_projects"] = [str(c.repo)]
    elif scenario == "queue-paused":
        c.ledger.pause_queue("paused by owner")
    elif scenario == "notes-missing":
        c.notes.unlink()
    elif scenario in {"paragraph", "fence", "truncated", "invalid-notes"}:
        c.notes.write_bytes(
            {
                "paragraph": b"Direction is not a heading.\n",
                "fence": b"~~~~md\n## Direction\n~~~~\n",
                "truncated": b"# Direction\n" + b"x" * 8192,
                "invalid-notes": b"# Direction\n\xff",
            }[scenario]
        )
    elif scenario == "notes-link":
        target = c.notes.with_suffix(".old")
        c.notes.rename(target)
        c.notes.symlink_to(target)
    elif scenario in {"report", "drop"}:
        c.vote(scenario)
    elif scenario in {"no-verdict", "other-session", "session-failed"}:
        c.start_session(
            session="other", outcome="failed" if scenario == "session-failed" else "succeeded"
        )
        if scenario != "no-verdict":
            c.vote(session="other")
        if scenario != "other-session":
            c.session = "other"
    elif scenario == "edited":
        c.clock.now = NOW
        c.amend(title="False picture: rewritten")
    elif scenario == "file-only":
        c.path.write_text(c.row["snapshot"] + "file only\n")
    elif scenario == "source-link":
        target = c.path.with_suffix(".old")
        c.path.rename(target)
        c.path.symlink_to(target)
    elif scenario == "gap":
        c.amend(title="Gap: no test")
    elif scenario == "size":
        c.amend(size="M")
    elif scenario.startswith("risk-"):
        c.amend(risk="high" if scenario == "risk-high" else None)
    elif scenario in {"citation", "declared", "named-base"}:
        c.commit_change(CITED if scenario == "citation" else TEST)
        if scenario == "named-base":
            git(c.repo, "branch", "other-base")
            git(c.repo, "reset", "--hard", c.commit)
            c.amend(base="other-base")
        elif scenario == "declared":
            # This path was added to the draft, not in the scout's original candidate.
            with c.ledger._write() as conn:
                conn.execute(
                    "UPDATE scout_drafts SET candidate = ? WHERE task_id = ?",
                    ('{"files":["docs/guide.md"],"evidence":["widget.py:1"]}', c.task_id),
                )
    elif scenario == "unavailable-commit":
        with c.ledger._write() as conn:
            conn.execute("UPDATE scouts SET head_commit = ? WHERE id = ?", ("a" * 40, c.scout))
    else:
        path = {
            "production": CITED,
            "conftest": "tests/conftest.py",
            "mock": "tests/mocks/fake_pi.py",
            "glob": "tests/test_*.py",
            "missing": "tests/test_missing.py",
            "directory": "tests/test_dir.py",
            "symlink": "tests/test_link.py",
        }[scenario]
        c.amend(paths=[TEST, path])
    before = c.path.read_bytes(), c.row
    with pytest.raises(scout_auto._Ineligible, match=reason):
        cheap_checks(c)
    assert (c.path.read_bytes(), c.row) == before


@pytest.mark.parametrize("eligible_draft", ["docs"], indirect=True)
@pytest.mark.parametrize("path", [*FILES[6:], None])
def test_document_scope_and_opt_in(eligible_draft, path):
    c = eligible_draft
    cheap_checks(c)
    if path:
        c.amend(paths=[DOC, path])
        reason = "document draft scope contains an ineligible file"
    else:
        c.settings["kinds"] = ["tests"]
        reason = "draft kind is not enabled"
    before = c.path.read_bytes(), c.row
    with pytest.raises(scout_auto._Ineligible, match=reason):
        cheap_checks(c)
    assert (c.path.read_bytes(), c.row) == before
