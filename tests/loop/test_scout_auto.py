import copy
import json
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from helmraiser.config import DEFAULT_CONFIG
from helmraiser.ledger import db
from helmraiser.ledger.db import Ledger
from helmraiser.ledger.rundir import RunDir
from helmraiser.loop import intake, scout_auto
from helmraiser.loop.prompts import REBASE_NOTE
from helmraiser.loop.scout import ScoutOutcome
from helmraiser.task.loader import parse_task
from helmraiser.utils.markdown import parse_frontmatter, serialize_frontmatter
from tests.ledger.test_db import run_row
from tests.loop.test_scout_triage import seed_draft, seed_scout, verdict

TEST = "tests/test_widget.py"
BRACKET_TEST = "pages/[id]/widget.spec.ts"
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
    "tsconfig.spec.json",
    ".env.test.local",
    "api.spec.md",
)
EXCLUDED_DOCS = (
    "docs/Tasks.md",
    "docs/Current_State.md",
    "docs/STATUS.md",
    "docs/known-issues.md",
    "docs/AGENTS.md",
    "docs/CLAUDE.md",
    "docs/CLAUDE.local.md",
    "docs/SKILL.md",
    "docs/Skills/usage.md",
    "docs/.claude/usage.md",
    "docs/.pi/usage.md",
    "docs/.helmraiser/usage.md",
    "docs/.github/usage.md",
)
NOW = 2_000_000_000.0
WEEK = 7 * 86400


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
    checks: list = field(default_factory=list)
    checked_commits: list = field(default_factory=list)
    mutate: object = None
    command_results: dict = field(default_factory=dict)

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

    @property
    def record(self):
        return RunDir(self.scout, self.data_dir).path / "auto-queue.json"

    def saved_results(self):
        return json.loads(self.record.read_text(encoding="utf-8"))

    def new_draft(self, slug, lens="tests", *, proof=PROOF):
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
            "verify": [proof if test else {**proof, "red_output": "outdated instructions"}],
        }
        text = serialize_frontmatter(fm, "Repair the proof.\n")
        path.write_text(text)
        task_id = self.ledger.upsert_task(parse_task(text, path, self.config), text)
        self.ledger.create_scout_draft(
            task_id, self.scout, {"files": fm["paths"], "evidence": [f"{CITED}:1"]}
        )
        return task_id

    def amend(self, *, body=None, **fields):
        path = self.path
        parsed = parse_frontmatter(self.row["snapshot"])
        fm = parsed["frontmatter"]
        for key, value in fields.items():
            if value is None:
                fm.pop(key, None)
            else:
                fm[key] = value
        text = serialize_frontmatter(fm, parsed["body"] if body is None else body)
        path.write_text(text)
        self.ledger.upsert_task(parse_task(text, path, self.config), text)

    def start_session(self, *, session=None, outcome="succeeded", started_at=NOW - 1):
        self.ledger.create_triage_session(
            {
                "id": session or self.session,
                "scout_id": self.scout,
                "project": str(self.repo),
                "model": "p/review",
                "outcome": outcome,
                "started_at": started_at,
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

    def preflight(self, repo, steps, *, ref, **kwargs):
        self.checks.append(ref)
        head = git(repo, "rev-parse", ref)
        self.checked_commits.append(head)
        if self.mutate is not None:
            self.mutate()
        commands = []
        for step in steps:
            red = step.red_on_base is True
            commands.append(
                {
                    "name": step.name,
                    "command": step.run,
                    "red_on_base": red,
                    "red_output": step.red_output,
                    "exit_code": int(red),
                    "passed": not red,
                    "output": step.red_output or "",
                    "seconds": 0.1,
                    **self.command_results.get(step.name, {}),
                }
            )
        return {"head": head, "commands": commands}

    def auto_queue(self, *task_ids):
        outcome = ScoutOutcome(
            self.scout, "succeeded", task_ids or (self.task_id,), (), (), (), "", {}
        )
        return scout_auto.auto_queue_drafts(
            self.repo, self.ledger, self.data_dir, outcome, self.session
        )

    def waiting_pass(self):
        return scout_auto.auto_queue_waiting_drafts(self.repo, self.ledger, self.data_dir)

    def new_scout(self, scout_id, session_id, *, started_at=NOW - 1):
        self.scout = seed_scout(
            self.ledger,
            self.repo,
            scout_id,
            lens="tests",
            head_commit=self.commit,
            outcome="succeeded",
        )
        self.session = session_id
        self.record.parent.mkdir(mode=0o700)
        self.start_session(started_at=started_at)

    def commit_change(self, path):
        (self.repo / path).write_text("changed\n")
        git(self.repo, "add", path)
        git(self.repo, "commit", "-qm", "change")


@pytest.fixture
def eligible_draft(tmp_path, monkeypatch, request):
    clock = SimpleNamespace(now=NOW - 2)
    monkeypatch.setattr(db, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(scout_auto, "time", lambda: NOW)
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    for name in (*FILES, *EXCLUDED_DOCS, BRACKET_TEST):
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
        RunDir(scout, data_dir).path.mkdir(mode=0o700, parents=True)
        case = Case(repo, ledger, config, clock, commit, data_dir, notes, scout)
        case.scout_config.update(triage=True, focus_projects=[str(repo)])
        case.settings["projects"] = [str(repo)]
        if lens == "docs":
            case.settings["kinds"].append("docs")
        case.task_id = case.new_draft("draft", lens)
        case.start_session()
        case.vote()
        monkeypatch.setattr(scout_auto, "load_config", lambda: copy.deepcopy(case.config))
        monkeypatch.setattr(intake, "run_preflight_steps", case.preflight)
        yield case


def assert_refused(c, reason, *, checks=()):
    before = c.path.read_bytes(), c.row
    (result,) = c.auto_queue()
    assert result["task_id"] == c.task_id and result["queued"] is False
    assert reason in result["reason"]
    assert list(checks) == c.checks
    assert (c.path.read_bytes(), c.row) == before
    return result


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
                "other-heading",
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
        ("edited-with-unfinished", "draft changed since triage started"),
        ("file-only", "draft file does not match the ledger snapshot"),
        ("source-link", "draft source is not a regular file"),
        ("gap", "test draft is not labelled False picture:"),
        *(
            (case, "test draft paths include a non-test file")
            for case in ("production", "conftest", "mock", "json-spec", "env-test", "markdown-spec")
        ),
        ("glob", "declared paths must contain only literal file paths"),
        ("missing-citation", "a cited path was not a regular file at the scout commit"),
        ("size", "draft is not size S"),
        ("risk-high", "draft does not explicitly have normal risk"),
        ("risk-missing", "draft does not explicitly have normal risk"),
        *(
            (case, "not a regular file at the scout commit")
            for case in ("missing", "directory", "symlink")
        ),
        ("unavailable-commit", "could not verify files at the scout commit"),
    ],
)
def test_cheap_draft_gates(eligible_draft, scenario, reason):
    c = eligible_draft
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
    elif scenario in {"paragraph", "other-heading", "fence", "truncated", "invalid-notes"}:
        c.notes.write_bytes(
            {
                "paragraph": b"Direction is not a heading.\n",
                "other-heading": b"## No Direction yet\n",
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
    elif scenario in {"edited", "edited-with-unfinished"}:
        c.clock.now = NOW
        c.amend(title="False picture: rewritten")
        if scenario == "edited-with-unfinished":
            history_task(c, "already-queued", status="queued")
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
    elif scenario == "missing-citation":
        with c.ledger._write() as conn:
            conn.execute(
                "UPDATE scout_drafts SET candidate = ? WHERE task_id = ?",
                (json.dumps({"files": [TEST], "evidence": ["missing.py:1"]}), c.task_id),
            )
    elif scenario == "unavailable-commit":
        with c.ledger._write() as conn:
            conn.execute("UPDATE scouts SET head_commit = ? WHERE id = ?", ("a" * 40, c.scout))
    else:
        path = {
            "production": CITED,
            "conftest": "tests/conftest.py",
            "mock": "tests/mocks/fake_pi.py",
            "json-spec": "tsconfig.spec.json",
            "env-test": ".env.test.local",
            "markdown-spec": "api.spec.md",
            "glob": "tests/test_*.py",
            "missing": "tests/test_missing.py",
            "directory": "tests/test_dir.py",
            "symlink": "tests/test_link.py",
        }[scenario]
        c.amend(paths=[TEST, path])
    assert_refused(c, reason)


@pytest.mark.parametrize("eligible_draft", ["tests", "docs"], indirect=True)
@pytest.mark.parametrize("scenario", ["citation", "head-citation", "declared", "named-base"])
def test_changed_draft_paths(eligible_draft, scenario):
    c = eligible_draft
    lens = c.ledger.get_scout(c.scout)["lens"]
    declared = TEST if lens == "tests" else DOC
    ref = "HEAD"
    if scenario == "head-citation":
        git(c.repo, "branch", "unchanged-base")
        c.amend(base="unchanged-base")
        ref = "refs/heads/unchanged-base"
    c.commit_change(CITED if scenario in {"citation", "head-citation"} else declared)
    if scenario == "named-base":
        git(c.repo, "branch", "other-base")
        git(c.repo, "reset", "--hard", c.commit)
        c.amend(base="other-base")
        ref = "refs/heads/other-base"
    elif scenario == "declared":
        # This path was added to the draft, not in the scout's original candidate.
        with c.ledger._write() as conn:
            conn.execute(
                "UPDATE scout_drafts SET candidate = ? WHERE task_id = ?",
                (json.dumps({"files": [], "evidence": [f"{CITED}:1"]}), c.task_id),
            )
    if lens == "docs":
        assert_refused(c, "draft files changed since the scout")
    else:
        assert c.auto_queue() == [{"task_id": c.task_id, "queued": True, "reason": "queued"}]
        assert c.checks == [ref]
        assert c.checked_commits == [git(c.repo, "rev-parse", ref)]


@pytest.mark.parametrize("path", [CITED, TEST])
@pytest.mark.parametrize("change", ["deleted", "symlink"])
def test_test_draft_needs_regular_files_at_current_base(eligible_draft, path, change):
    c = eligible_draft
    (c.repo / path).unlink()
    if change == "symlink":
        (c.repo / path).symlink_to(c.repo / DOC)
    git(c.repo, "add", "--", path)
    git(c.repo, "commit", "-qm", change)
    assert_refused(c, "a cited or declared path is not a regular file at the current base")


@pytest.mark.parametrize("eligible_draft", ["docs"], indirect=True)
@pytest.mark.parametrize("path", [*EXCLUDED_DOCS, None])
def test_document_scope_and_opt_in(eligible_draft, path):
    c = eligible_draft
    if path:
        c.amend(paths=[DOC, path])
        reason = "document draft paths include an ineligible file"
    else:
        c.settings["kinds"] = ["tests"]
        reason = "draft kind is not enabled"
    assert_refused(c, reason)


def history_task(c, slug, *, automatic=True, status="landed", project=None):
    task_id = seed_draft(
        c.ledger,
        project or c.repo,
        None,
        slug,
        status="queued",
        metadata="queued_by: helmraiser\n" if automatic else "",
    )
    if status != "queued":
        c.ledger.set_task_status(task_id, status)
    return task_id


def history_run(
    c, task_id, run_id, *, status="landed", cost=0, automatic=True, write=True, approved_at=None
):
    task = c.ledger.get_task(task_id)
    c.ledger.create_run({**run_row(run_id, task_id, task["project"], status), "cost_usd": cost})
    if write:
        snapshot = RunDir(run_id, c.data_dir).task_md
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        markdown = parse_frontmatter(task["snapshot"])
        fm = markdown["frontmatter"]
        if automatic:
            fm["queued_by"] = "helmraiser"
        else:
            fm.pop("queued_by", None)
        if approved_at is not None:
            fm["intake"] = {"approved_at": approved_at}
        snapshot.write_text(serialize_frontmatter(fm, markdown["body"]))
    return run_id


def ledger_check(c):
    before = c.path.read_bytes(), c.row
    scout_auto._ledger_check(c.ledger, str(c.repo), c.data_dir, c.settings)
    assert (c.path.read_bytes(), c.row) == before


@pytest.mark.parametrize(
    "scenario",
    [
        "experiment",
        "queued",
        "running-without-snapshot",
        "manual-queued",
        "manual-running",
        "manual-resuming",
        "manual-awaiting_approval",
        "running",
        "resuming",
        "plan",
        "scope",
        "merge",
    ],
)
def test_experiment_and_unfinished_gates(eligible_draft, scenario):
    c = eligible_draft
    manual = history_task(c, "manual", automatic=False, status="queued")
    history_run(c, manual, "manual-run", status="running", automatic=False)
    other = history_task(c, "other", project=c.repo.parent / "other", status="queued")
    history_run(c, other, "other-run", status="running")
    ledger_check(c)
    if scenario == "experiment":
        c.ledger.start_experiment("trial", {}, quota_brake=0.1, exclude_projects=[str(c.repo)])
        assert_refused(c, "an experiment is active")
    elif scenario == "queued":
        history_task(c, "queued", status="queued")
        assert_refused(c, "another automatic task is unfinished")
    elif scenario == "running-without-snapshot":
        task = history_task(c, "running", status="running")
        history_run(c, task, "started", status="running", write=False)
        assert_refused(c, "another automatic task is unfinished")
    elif scenario.startswith("manual-"):
        status = scenario.removeprefix("manual-")
        task = history_task(c, "hand-requeued", automatic=False, status=status)
        history_run(c, task, "past-automatic", status="failed")
        if status != "queued":
            history_run(c, task, "manual-requeue", status=status, automatic=False)
        assert_refused(c, "another automatic task is unfinished")
    else:
        # The run snapshot, not the current task snapshot, identifies this run.
        task = history_task(c, "older", automatic=False)
        status = "awaiting_approval" if scenario in {"plan", "scope", "merge"} else scenario
        run_id = history_run(c, task, "unfinished", status=status)
        if status == "awaiting_approval":
            c.ledger.record_approval(run_id, scenario, "pending")
        assert_refused(c, "another automatic task is unfinished")


@pytest.mark.parametrize("snapshot", ["missing", "malformed"])
@pytest.mark.parametrize("state", ["terminal-old", "terminal-recent-event", "running"])
def test_unreadable_run_snapshot_only_blocks_relevant_runs(eligible_draft, snapshot, state):
    c = eligible_draft
    c.clock.now = NOW - WEEK - 1
    task = history_task(c, "old-task", automatic=False)
    status = "running" if state == "running" else "failed"
    run = history_run(c, task, "old-run", status=status, write=snapshot != "missing")
    if snapshot == "malformed":
        RunDir(run, c.data_dir).task_md.write_text("---\nid: [\n---\n")
    c.ledger.append_event(run, "helmraiser", "run_start", {})
    if state == "terminal-recent-event":
        c.clock.now = NOW - WEEK
        c.ledger.append_event(run, "helmraiser", "review_verdict", {})
    if state == "terminal-old":
        assert c.auto_queue() == [{"task_id": c.task_id, "queued": True, "reason": "queued"}]
        assert c.checks == ["HEAD"]
    else:
        assert_refused(c, "could not read run task snapshot for weekly limits")


@pytest.mark.parametrize("limit, first, second, under", [(15, 8, 7, 6.9), (0.8, 0.1, 0.7, 0.69)])
def test_weekly_limits(eligible_draft, limit, first, second, under):
    c = eligible_draft
    c.settings["max_cost_usd_per_week"] = limit
    c.clock.now = NOW - WEEK - 1
    old = history_task(c, "expired")
    history_run(c, old, "old", cost=99)
    c.clock.now = NOW + 1
    future = history_task(c, "future")
    history_run(c, future, "future", cost=99)
    c.clock.now = NOW - WEEK
    manual = history_task(c, "manual", automatic=False)
    history_run(c, manual, "manual", cost=99, automatic=False)
    other = history_task(c, "other", project=c.repo.parent / "other")
    history_run(c, other, "other", cost=99)
    history_task(c, "first")
    history_task(c, "second")
    history_task(c, "third")
    # A hand requeue removed its marker from the ledger, not the previous run.
    fourth = history_task(c, "hand-requeued", automatic=False)
    history_run(c, fourth, "first-run", cost=first)
    ledger_check(c)  # The fifth task may queue.
    history_run(c, fourth, "second-run", cost=second, automatic=False)
    assert_refused(c, f"weekly run cost limit reached (${limit:g} of ${limit:g})")
    c.ledger.update_run("second-run", cost_usd=under)
    assert c.auto_queue() == [{"task_id": c.task_id, "queued": True, "reason": "queued"}]
    c.ledger.set_task_status(c.task_id, "landed")
    c.task_id = c.new_draft("sixth")
    c.vote()
    assert_refused(c, "weekly task limit reached (5 of 5)", checks=("HEAD",))


def test_weekly_limit_recovers_queue_time_after_delayed_check(eligible_draft, monkeypatch):
    c = eligible_draft
    c.settings["max_per_week"] = 1
    task = c.new_draft("removed-from-queue")
    c.vote(task_id=task)
    c.clock.now = NOW
    monkeypatch.setattr(scout_auto, "time", lambda: c.clock.now)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(c.clock.now, tz)

    monkeypatch.setattr(intake, "datetime", Clock)

    def delay_check():
        c.clock.now += 60.5

    c.mutate = delay_check
    assert c.auto_queue(task) == [{"task_id": task, "queued": True, "reason": "queued"}]
    assert c.ledger.get_task(task)["queued_at"] == NOW + 60.5
    assert c.ledger.dequeue_task(task)
    assert c.ledger.get_task(task)["queued_at"] is None

    # Preparation is outside the window, but the queue time is still on its boundary.
    c.clock.now += WEEK
    assert_refused(c, "weekly task limit reached (1 of 1)", checks=("HEAD",))
    c.clock.now += 1
    ledger_check(c)

    row = c.ledger.get_task(task)
    spec = parse_task(row["snapshot"], Path(row["source_path"]), c.config)
    proposal = intake.prepare(
        spec, config=c.config, data_dir=c.data_dir, approve=False, adapter=None, model=None
    )
    assert isinstance(proposal, intake.Prepared)
    assert isinstance(intake.queue(proposal, c.ledger, config=c.config), intake.Queued)
    draft = c.ledger.get_task(task)
    assert draft["status"] == "draft" and draft["queued_at"] is None
    assert draft["snapshot"] == spec.source_path.read_text()
    fm = parse_frontmatter(draft["snapshot"])["frontmatter"]
    assert "queued_by" not in fm and "approved_at" not in fm.get("intake", {})
    assert c.auto_queue() == [{"task_id": c.task_id, "queued": True, "reason": "queued"}]


@pytest.mark.parametrize(
    "history, cap, reason",
    [
        ("run", "max_per_week", "weekly task limit reached (1 of 1)"),
        ("run", "max_cost_usd_per_week", "weekly run cost limit reached ($1 of $1)"),
        ("expired", "max_per_week", None),
        ("missing", "max_per_week", "could not establish automatic task queue date"),
        ("malformed", "max_per_week", "could not establish automatic task queue date"),
    ],
)
def test_weekly_limits_recover_cleared_queue_date(eligible_draft, history, cap, reason):
    c = eligible_draft
    c.settings[cap] = 1
    c.clock.now = NOW - WEEK - 1 if history == "expired" else NOW - 60
    stamp = datetime.fromtimestamp(c.clock.now, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    task = history_task(c, "removed-from-queue", status="queued")
    c.clock.now = NOW - 5  # A run can start much later than its task queued.
    approved_at = {"missing": None, "malformed": "not a date"}.get(history, stamp)
    history_run(c, task, "past-run", cost=1, approved_at=approved_at)
    # A proposal cleared the current approval stamp and a manual intake removed the marker.
    doc = parse_frontmatter(c.ledger.get_task(task)["snapshot"])
    doc["frontmatter"].pop("queued_by")
    assert c.ledger.set_task_snapshot(task, serialize_frontmatter(doc["frontmatter"], doc["body"]))
    assert c.ledger.dequeue_task(task)
    assert c.ledger.get_task(task)["queued_at"] is None
    if reason:
        assert_refused(c, reason)
    else:
        assert c.auto_queue() == [{"task_id": c.task_id, "queued": True, "reason": "queued"}]
        assert c.checks == ["HEAD"]


@pytest.mark.parametrize(
    "outcome",
    [
        "failed-then-retried",
        "rejected",
        "rejected-then-requeued",
        "expired-rejection",
        "feedback",
        "rebase",
        "rebase-with-feedback",
        "aborted",
        "expired",
        "future",
        "manual",
    ],
)
def test_bad_run_history(eligible_draft, outcome):
    c = eligible_draft
    # Bad outcomes use event time, not the task's queue date.
    c.clock.now = NOW - WEEK - 10
    task = history_task(c, "old-task", automatic=outcome != "manual")
    first = history_run(c, task, "failed", status="failed")
    second = history_run(c, task, "later", automatic=outcome != "manual")
    c.clock.now = NOW - WEEK
    c.ledger.append_event(first, "helmraiser", "run_end", {"status": "failed"})
    c.ledger.record_approval(first, "merge", "rejected")
    ledger_check(c)  # Two bad signals from one run still leave one slot.
    c.clock.now = (
        NOW
        if outcome not in {"expired", "expired-rejection", "future"}
        else (NOW + 1 if outcome == "future" else NOW - WEEK - 1)
    )
    if outcome in {"rejected", "rejected-then-requeued", "expired-rejection"}:
        c.ledger.record_approval(second, "merge", "rejected")
        if outcome == "rejected-then-requeued":
            row = c.ledger.get_task(task)
            source = Path(row["source_path"])
            doc = parse_frontmatter(row["snapshot"])
            doc["frontmatter"].pop("queued_by")
            text = serialize_frontmatter(doc["frontmatter"], doc["body"])
            source.write_text(text)
            c.ledger.upsert_task(parse_task(text, source, c.config), text)
            c.ledger.set_task_status(task, "landed")
    elif outcome in {"feedback", "rebase", "rebase-with-feedback"}:
        c.ledger.append_event(
            second,
            "helmraiser",
            "rework_requested",
            {
                "approval_id": None,
                "rebase": outcome != "feedback",
                "mechanical": outcome == "rebase",
                "note": REBASE_NOTE if outcome == "rebase" else "Please fix the test.",
            },
        )
    else:
        c.ledger.append_event(
            second,
            "helmraiser",
            "run_end",
            {
                "status": "aborted" if outcome == "aborted" else "failed",
            },
        )
    if outcome in {
        "failed-then-retried",
        "rejected",
        "rejected-then-requeued",
        "feedback",
        "rebase-with-feedback",
    }:
        assert_refused(c, "weekly bad run limit reached (2 of 2)")
    else:
        assert c.auto_queue() == [{"task_id": c.task_id, "queued": True, "reason": "queued"}]
        assert c.checks == ["HEAD"]


@pytest.mark.parametrize("eligible_draft", ["tests", "docs"], indirect=True)
def test_auto_queue_proved_draft(eligible_draft):
    c = eligible_draft
    fm = parse_frontmatter(c.row["snapshot"])["frontmatter"]
    c.amend(verify=[{"name": "unrelated", "run": "true"}, *fm["verify"]])
    if fm["paths"] == [TEST]:
        fm["paths"] = [BRACKET_TEST]
        c.amend(paths=fm["paths"])
        candidate = {"files": [BRACKET_TEST], "evidence": [f"{BRACKET_TEST}:1"]}
        with c.ledger._write() as conn:
            conn.execute(
                "UPDATE scout_drafts SET candidate = ? WHERE task_id = ?",
                (json.dumps(candidate), c.task_id),
            )
    # The named base differs from HEAD in an unrelated file. Proof uses the named base.
    c.commit_change("tests/conftest.py")
    git(c.repo, "branch", "other-base")
    git(c.repo, "reset", "--hard", c.commit)
    c.amend(base="other-base")
    triage = c.ledger.get_triage_session(c.session), c.ledger.triage_decisions()
    scout = c.ledger.get_scout(c.scout), c.ledger.get_scout_draft(c.task_id)

    assert c.auto_queue() == [{"task_id": c.task_id, "queued": True, "reason": "queued"}]

    assert c.checks == ["refs/heads/other-base"]
    assert c.row["status"] == "queued" and c.row["queued_at"] is not None
    assert c.row["snapshot"].encode() == c.path.read_bytes()
    saved = parse_frontmatter(c.row["snapshot"])["frontmatter"]
    assert saved["status"] == "queued"
    assert saved["policy"] == "review"
    assert saved["priority"] == "low"
    assert saved["queued_by"] == "helmraiser"
    assert saved["experiment"] is False
    assert "origin" not in saved
    assert saved["paths"] == fm["paths"]
    assert saved["intake"]["approved_at"].endswith("Z")
    assert c.ledger.list_runs() == []
    assert (c.ledger.get_triage_session(c.session), c.ledger.triage_decisions()) == triage
    assert (c.ledger.get_scout(c.scout), c.ledger.get_scout_draft(c.task_id)) == scout


@pytest.mark.parametrize(
    "scenario, reason, ran",
    [
        ("no-marker", "no verify step declares red on base with MUTANT SURVIVED:", False),
        ("invalid-own-block", "does not have a valid acceptance block", False),
        ("evidence-only", "no verify step declares red on base", False),
        ("default-only", "no verify step declares red on base", False),
        ("different-output", "acceptance check did not pass", True),
        ("unrelated-fails", "acceptance check did not pass", True),
        ("red-in-wrong-position", "declared verify step did not come back expected red", True),
        ("reordered-results", "acceptance check did not pass", True),
    ],
)
def test_auto_queue_refusals(eligible_draft, scenario, reason, ran):
    c = eligible_draft
    unrelated = {"name": "unrelated", "run": "true"}
    if scenario == "no-marker":
        c.amend(verify=[{**PROOF, "red_output": "other error"}])
    elif scenario == "invalid-own-block":
        c.amend(verify=[])
    elif scenario == "evidence-only":
        c.amend(
            verify=[unrelated],
            evidence=[{**PROOF, "artifacts": ["out.txt"], "criteria": "Logs mutant"}],
        )
    elif scenario == "default-only":
        c.amend(verify=[unrelated])
        c.notes.with_name("project.toml").write_text(
            '[[verify]]\nname = "mutant"\nrun = "./check-mutant"\n'
        )
    elif scenario == "different-output":
        c.command_results["mutant"] = {"output": "private check error"}
    else:
        c.amend(verify=[PROOF, unrelated])
        if scenario == "unrelated-fails":
            c.command_results["unrelated"] = {"passed": False, "exit_code": 1}
        elif scenario == "red-in-wrong-position":
            c.command_results["mutant"] = {"red_on_base": False, "passed": True, "exit_code": 0}
            c.command_results["unrelated"] = {
                "red_on_base": True,
                "passed": False,
                "exit_code": 1,
                "red_output": "other failure",
                "output": "other failure",
            }
        else:
            c.command_results["mutant"] = {"name": "unrelated"}
            c.command_results["unrelated"] = {"name": "mutant"}
    assert_refused(c, reason, checks=("HEAD",) if ran else ())


@pytest.mark.parametrize(
    "eligible_draft, reason",
    [
        ("tests", "the test already catches the fault"),
        ("docs", "the check no longer finds the fault"),
    ],
    indirect=["eligible_draft"],
)
def test_declared_red_step_returns_green(eligible_draft, reason):
    c = eligible_draft
    c.command_results["mutant"] = {"passed": True, "exit_code": 0}
    result = assert_refused(c, reason, checks=("HEAD",))
    assert result["reason"] == reason
    (saved,) = c.saved_results()
    assert saved["reason"] == saved["proof_refusal"]["reason"] == reason


@pytest.mark.parametrize(
    "reason",
    [
        "automatic queueing interrupted",
        "base moved before the acceptance check",
        "base moved during the acceptance check",
    ],
)
def test_acceptance_interruptions_are_temporary(reason):
    assert scout_auto.is_temporary_auto_queue_refusal(reason)


@pytest.mark.parametrize("gate", ["size", "subscription-cap"])
def test_factual_refusal_does_not_reveal_verdict(eligible_draft, gate):
    c = eligible_draft
    if gate == "size":
        c.amend(size="M")
        reason = "draft is not size S"
    else:
        c.amend(models={"implement": "limited/implement"})
        c.config["subscriptions"]["limited"] = {
            "default_monthly_limit_usd": 1,
            "projection_usd": 1,
            "stop_at": 0.5,
        }
        reason = "task cannot start under enforced subscription caps"
    with_queue = assert_refused(c, reason)
    c.vote("report")
    assert (
        assert_refused(c, reason)
        == with_queue
        == {
            "task_id": c.task_id,
            "queued": False,
            "reason": reason,
        }
    )
    if gate == "subscription-cap":
        c.ledger.set_caps_switch("off")
        c.vote()
        assert c.auto_queue() == [{"task_id": c.task_id, "queued": True, "reason": "queued"}]
        assert c.checks == ["HEAD"]


@pytest.mark.parametrize("eligible_draft", ["docs"], indirect=True)
@pytest.mark.parametrize(
    "when, fields",
    [
        ("before-check", {}),
        ("before-check", {"size": "M"}),
        ("before-check", {"risk": "high"}),
        ("before-save", {}),
    ],
)
def test_document_cannot_add_test_through_intake(eligible_draft, monkeypatch, when, fields):
    c = eligible_draft
    if fields:
        c.amend(**fields)

    def add_co_change():
        c.notes.with_name("project.toml").write_text(
            f'[[co_change]]\nwhen = "{DOC}"\nadd = ["{TEST}"]\nmode = "add"\n'
        )

    if when == "before-check":
        add_co_change()
    else:
        real_queue = scout_auto.queue

        def queue_with_new_scope(*args, **kwargs):
            add_co_change()
            return real_queue(*args, **kwargs)

        monkeypatch.setattr(scout_auto, "queue", queue_with_new_scope)
    assert_refused(
        c,
        "document draft paths include an ineligible file",
        checks=("HEAD",) if when == "before-save" else (),
    )


@pytest.mark.parametrize(
    "eligible_draft, scenario, reason",
    [
        ("tests", "base", "base moved during the acceptance check"),
        ("tests", "base-with-error", "base moved during the acceptance check"),
        ("tests", "other-automatic", "another automatic task is unfinished"),
        ("tests", "paused", "queue is paused"),
        ("tests", "experiment", "an experiment is active"),
        ("tests", "weekly", "weekly task limit reached (1 of 1)"),
        ("tests", "edited", "draft changed since triage started"),
        ("tests", "late-edit", "intake could not save the draft"),
        ("tests", "opted-out", "project is not enabled for automatic queueing"),
        ("docs", "docs-disabled", "draft kind is not enabled for automatic queueing"),
        ("tests", "settings-error", "could not read automatic queue settings"),
        ("tests", "overwritten-verdict", "left for a person"),
    ],
    indirect=["eligible_draft"],
)
def test_rechecks_before_save(eligible_draft, monkeypatch, scenario, reason):
    c = eligible_draft
    before = c.path.read_bytes(), c.row
    owner_version = None
    blocker = None
    load_config = scout_auto.load_config
    config = copy.deepcopy(c.config)
    queue = scout_auto.queue
    if scenario == "late-edit":

        def edit_after_guard(*args, auto_queue_guard, **kwargs):
            def guard(spec):
                nonlocal owner_version
                refusal = auto_queue_guard(spec)
                c.path.write_bytes(before[0] + b"\nOwner editing during intake.\n")
                owner_version = c.path.read_bytes(), c.row
                return refusal

            return queue(*args, auto_queue_guard=guard, **kwargs)

        monkeypatch.setattr(scout_auto, "queue", edit_after_guard)
    if scenario == "paused":
        c.record.write_text(
            json.dumps(
                [
                    {
                        "task_id": c.task_id,
                        "queued": False,
                        "reason": "acceptance check did not pass",
                        "proof_refusal": {
                            "base_commit": c.commit,
                            "draft_sha256": sha256(before[0]).hexdigest(),
                            "reason": "acceptance check did not pass",
                            "checked_at": NOW - 86_400,
                            "retry": "after_day",
                        },
                    }
                ]
            )
        )

    def mutate():
        nonlocal owner_version, blocker
        if scenario in {"base", "base-with-error"}:
            c.commit_change(DOC)
            if scenario == "base-with-error":
                raise RuntimeError("private check error")
        elif scenario == "other-automatic":
            blocker = history_task(c, "started-during-preflight", status="queued")
        elif scenario == "paused":
            c.ledger.pause_queue("paused during preflight")
        elif scenario == "experiment":
            blocker = c.ledger.start_experiment("trial", {}, quota_brake=0.1, exclude_projects=[])
        elif scenario == "weekly":
            c.settings["max_per_week"] = 1
            history_task(c, "queued-and-landed-during-preflight")
        elif scenario == "edited":
            c.clock.now = NOW
            c.amend(title="False picture: owner edit")
            owner_version = c.path.read_bytes(), c.row
        elif scenario == "opted-out":
            c.settings["projects"] = []
        elif scenario == "docs-disabled":
            c.settings["kinds"] = ["tests"]
        elif scenario == "settings-error":

            def invalid_config():
                raise ValueError("private config error")

            monkeypatch.setattr(scout_auto, "load_config", invalid_config)
        elif scenario == "overwritten-verdict":
            c.start_session(session="newer")
            c.vote(session="newer")

    c.mutate = mutate
    refused = {"task_id": c.task_id, "queued": False, "reason": reason}
    assert c.auto_queue() == [refused]
    assert c.checks == ["HEAD"]
    assert (c.path.read_bytes(), c.row) == (owner_version or before)
    assert c.saved_results() == [refused]

    c.mutate = None
    c.config = config
    monkeypatch.setattr(scout_auto, "load_config", load_config)
    if scenario == "other-automatic":
        c.ledger.set_task_status(blocker, "landed")
    elif scenario == "paused":
        c.ledger.resume_queue()
    elif scenario == "experiment":
        assert c.ledger.end_experiment(blocker, "completed")
    elif scenario == "edited":
        c.start_session(session="after-edit", started_at=NOW + 1)
        c.vote(session="after-edit")
    elif scenario == "late-edit":
        c.path.write_bytes(before[0])
        monkeypatch.setattr(scout_auto, "queue", queue)
    queued = {"task_id": c.task_id, "queued": True, "reason": "queued"}
    assert c.waiting_pass() == {"project": str(c.repo), "reason": None, "results": [queued]}
    assert c.row["status"] == "queued"
    assert c.saved_results() == [queued]


@pytest.mark.parametrize(
    "change, mixed", [(CITED, False), (TEST, False), ("draft", False), (CITED, True)]
)
def test_green_proof_refusal_is_reused_until_its_inputs_change(
    eligible_draft, monkeypatch, change, mixed
):
    c = eligible_draft
    if mixed:
        c.amend(
            verify=[
                PROOF,
                {**PROOF, "name": "second-mutant", "red_output": "MUTANT SURVIVED: second widget"},
            ]
        )
    calls = []
    check = scout_auto.check_acceptance

    def count_check(*args, **kwargs):
        calls.append(True)
        return check(*args, **kwargs)

    monkeypatch.setattr(scout_auto, "check_acceptance", count_check)
    c.command_results["mutant"] = {"passed": True, "exit_code": 0}
    reason = "the test already catches the fault"
    first = assert_refused(c, reason, checks=("HEAD",))
    (saved,) = c.saved_results()
    assert saved == {
        **first,
        "proof_refusal": {
            "base_commit": c.commit,
            "draft_sha256": sha256(c.path.read_bytes()).hexdigest(),
            "reason": reason,
            "checked_at": NOW,
            "retry": "when_files_change",
        },
    }
    c.commit_change(DOC)  # Advancing the base without changing the proof's premise isn't enough.

    c.settings["projects"] = []
    cheap = assert_refused(c, "project is not enabled", checks=("HEAD",))
    assert c.saved_results() == [{**saved, **cheap}]
    c.settings["projects"] = [str(c.repo)]
    # The mixed result must also retry after a relevant edit within 24 hours.
    monkeypatch.setattr(scout_auto, "time", lambda: NOW + (60 if mixed else 2 * 86_400))
    assert c.waiting_pass() == {"project": str(c.repo), "reason": None, "results": [first]}
    assert c.saved_results() == [saved]
    assert len(calls) == 1

    if change != "draft":
        c.commit_change(change)
    else:
        c.clock.now = NOW
        c.amend(title="False picture: revised")
        c.session = "after-edit"
        c.start_session(started_at=NOW + 1)
        c.vote()
    c.command_results.clear()
    assert c.auto_queue() == [{"task_id": c.task_id, "queued": True, "reason": "queued"}]
    assert len(calls) == 2
    assert c.saved_results() == [{"task_id": c.task_id, "queued": True, "reason": "queued"}]


@pytest.mark.parametrize("record_kind", ["queued", "legacy"])
def test_waiting_pass_ignores_invalid_refusal_metadata(eligible_draft, record_kind):
    c = eligible_draft
    c.command_results["mutant"] = {"passed": True, "exit_code": 0}
    assert_refused(c, "the test already catches the fault", checks=("HEAD",))
    (saved,) = c.saved_results()
    assert saved["proof_refusal"]["retry"] == "when_files_change"
    if record_kind == "queued":
        saved.update(queued=True, reason="queued")
    else:
        saved["proof_refusal"].pop("retry")
        saved["proof_refusal"].update(incomplete=False, reason="queue is paused")
    c.record.write_text(json.dumps([saved]))
    (read,) = scout_auto.read_auto_queue_record(c.data_dir, c.scout)
    assert read == {key: value for key, value in saved.items() if key != "proof_refusal"}
    c.command_results.clear()
    queued = {"task_id": c.task_id, "queued": True, "reason": "queued"}
    assert c.waiting_pass() == {"project": str(c.repo), "reason": None, "results": [queued]}
    assert c.checks == ["HEAD", "HEAD"]
    assert c.saved_results() == [queued]


@pytest.mark.parametrize(
    "error, reason",
    [
        ("returned", "acceptance check did not pass"),
        ("raised", "could not complete automatic queueing"),
        ("failed-step", "acceptance check did not pass"),
        ("timed-out-step", "acceptance check did not pass"),
        ("save-refused", "intake could not save the draft"),
        ("save-error", "could not complete automatic queueing"),
    ],
)
def test_transient_proof_refusal_retry_ignores_base_changes(
    eligible_draft, monkeypatch, error, reason
):
    c = eligible_draft
    if error == "failed-step":
        c.amend(verify=[PROOF, {"name": "unrelated", "run": "true"}])
        c.command_results["mutant"] = {"passed": True, "exit_code": 0}
        c.command_results["unrelated"] = {"exit_code": 1, "passed": False}
    elif error == "timed-out-step":
        c.amend(
            body="Repair the proof in `tests/new_test.py`.\n",
            verify=[PROOF, {"name": "unrelated", "run": "pytest tests/new_test.py"}],
        )
        c.command_results["mutant"] = {"passed": True, "exit_code": 0}
        c.command_results["unrelated"] = {
            "exit_code": None,
            "passed": False,
            "timed_out": True,
            "output": "ERROR: file or directory not found: tests/new_test.py",
        }
    c.clock.now = NOW
    monkeypatch.setattr(scout_auto, "time", lambda: c.clock.now)
    calls = []
    check = scout_auto.check_acceptance

    def failing_check(*args, **kwargs):
        calls.append(c.clock.now)
        if error == "raised":
            raise RuntimeError("private check error")
        if error == "returned":
            return {"error": "private check error"}
        checked = check(*args, **kwargs)
        if error == "timed-out-step":
            # The partial output looks like an implicit red; no exit code means it did not finish.
            step = checked["steps"][1]
            assert (step["class"], step["exit_code"]) == ("expected red", None)
        return checked

    def failing_save(*args, **kwargs):
        if error == "save-error":
            raise OSError("private save error")
        return intake.Refused("private save refusal")

    monkeypatch.setattr(scout_auto, "check_acceptance", failing_check)
    if error.startswith("save-"):
        monkeypatch.setattr(scout_auto, "queue", failing_save)
    checks = () if error in {"returned", "raised"} else ("HEAD",)
    first = assert_refused(c, reason, checks=checks)
    (saved,) = c.saved_results()
    assert saved == {
        **first,
        "proof_refusal": {
            "base_commit": c.commit,
            "draft_sha256": sha256(c.path.read_bytes()).hexdigest(),
            "reason": reason,
            "checked_at": NOW,
            "retry": "after_day",
        },
    }
    c.commit_change(CITED)
    c.clock.now = NOW + 86_400 - 1
    assert assert_refused(c, reason, checks=checks) == first
    assert calls == [NOW]
    assert c.saved_results() == [saved]
    c.clock.now += 1
    assert assert_refused(c, reason, checks=checks * 2) == first
    assert calls == [NOW, NOW + 86_400]
    assert c.saved_results()[0]["proof_refusal"] == {
        **saved["proof_refusal"],
        "base_commit": git(c.repo, "rev-parse", "HEAD"),
        "checked_at": NOW + 86_400,
    }


@pytest.mark.parametrize(
    "scenario", ["cheap-refusal", "check-error", "interrupted", "queued-before-interrupt"]
)
def test_drafts_in_written_order(eligible_draft, monkeypatch, scenario):
    c = eligible_draft
    first = c.new_draft("z-first")
    last = c.new_draft("a-last")
    c.vote(task_id=first)
    c.vote(task_id=last)
    if scenario == "cheap-refusal":
        c.task_id = first
        c.amend(size="M")
        reason = "draft is not size S"

        def see_previous_result():
            # The next check could be killed. The completed draft is already recorded.
            assert c.saved_results() == [{"task_id": first, "queued": False, "reason": reason}]

        c.mutate = see_previous_result
    elif scenario == "queued-before-interrupt":
        upsert = c.ledger.upsert_task

        def stop_after_commit(spec, document):
            upsert(spec, document)
            raise KeyboardInterrupt

        monkeypatch.setattr(c.ledger, "upsert_task", stop_after_commit)
        reason = "queued"
    else:

        def stop_first_check():
            c.mutate = None
            if scenario == "interrupted":
                raise KeyboardInterrupt
            raise RuntimeError("private output")

        c.mutate = stop_first_check
        reason = (
            "automatic queueing interrupted"
            if scenario == "interrupted"
            else ("could not complete automatic queueing")
        )
    results = c.auto_queue(first, last)
    queued = scenario == "queued-before-interrupt"
    assert results[0] == {"task_id": first, "queued": queued, "reason": reason}
    assert c.ledger.get_task(first)["status"] == ("queued" if queued else "draft")
    if queued or scenario == "interrupted":
        assert len(results) == 1
        assert c.ledger.get_task(last)["status"] == "draft"
    else:
        assert results[1:] == [{"task_id": last, "queued": True, "reason": "queued"}]
        assert c.ledger.get_task(last)["status"] == "queued"
    saved = c.saved_results()
    assert [
        {key: value for key, value in row.items() if key != "proof_refusal"} for row in saved
    ] == results
    if scenario == "check-error":
        assert saved[0]["proof_refusal"]["retry"] == "after_day"
    else:
        assert "proof_refusal" not in saved[0]
    if scenario == "interrupted":
        c.vote("report")  # The fixture's original draft is not part of this pass.
        c.vote("report", task_id=last)
        accepted = {"task_id": first, "queued": True, "reason": "queued"}
        assert c.waiting_pass() == {"project": str(c.repo), "reason": None, "results": [accepted]}
        assert c.checks == ["HEAD", "HEAD"]
        assert c.saved_results() == [accepted]


@pytest.mark.parametrize("eligible_draft", ["docs"], indirect=True)
def test_worker_start_check_uses_only_waiting_enabled_kinds(eligible_draft, monkeypatch):
    c = eligible_draft
    history_checks = []
    ledger_check = scout_auto._ledger_check

    def track_history(*args):
        history_checks.append(args[1])
        ledger_check(*args)

    monkeypatch.setattr(scout_auto, "_ledger_check", track_history)

    def can_start():
        return scout_auto.can_start_waiting_draft_pass(c.repo, c.ledger, c.data_dir, c.config)

    assert can_start()
    c.vote("report")
    assert not can_start()
    c.vote()
    c.ledger.set_task_status(c.task_id, "reported")
    assert not can_start()
    c.ledger.set_task_status(c.task_id, "draft")
    c.settings["kinds"] = ["tests"]
    assert not can_start()
    assert history_checks == [str(c.repo)]
    assert c.checks == []
    assert not c.record.exists()
    assert c.row["status"] == "draft"


def test_waiting_pass_queues_second_draft_after_first_lands(eligible_draft):
    c = eligible_draft
    second = c.new_draft("second")
    c.vote(task_id=second)
    results = [
        {"task_id": c.task_id, "queued": True, "reason": "queued"},
        {"task_id": second, "queued": False, "reason": "another automatic task is unfinished"},
    ]
    assert c.auto_queue(c.task_id, second) == results
    assert c.saved_results() == results
    assert c.waiting_pass() == {
        "project": str(c.repo),
        "reason": results[1]["reason"],
        "results": [],
    }
    assert c.checks == ["HEAD"]
    assert c.ledger.get_task(second)["status"] == "draft"

    c.commit_change(TEST)
    c.ledger.set_task_status(c.task_id, "landed")
    queued = {"task_id": second, "queued": True, "reason": "queued"}
    assert c.waiting_pass() == {"project": str(c.repo), "reason": None, "results": [queued]}
    assert c.ledger.get_task(second)["status"] == "queued"
    assert c.checks == ["HEAD", "HEAD"]
    assert c.saved_results() == [results[0], queued]


@pytest.mark.parametrize("order", ["older-first", "tie-by-id", "older-edited"])
def test_waiting_pass_uses_each_scout_and_triage_session(eligible_draft, order):
    c = eligible_draft
    original = c.task_id
    original_record = c.record
    if order != "tie-by-id":
        c.clock.now += 1
    if order == "older-edited":
        c.clock.now += 0.5
        c.amend(title="False picture: edited after its own triage")
    c.new_scout("next-scout", "next-triage", started_at=NOW)
    other = c.new_draft("a-next", proof={**PROOF, "run": "./check-other-mutant"})
    c.vote(task_id=other)
    assert other < original
    older_first = order == "older-first"
    first, second = (original, other) if older_first else (other, original)
    first_record, second_record = (
        (original_record, c.record) if older_first else (c.record, original_record)
    )
    first_result = {"task_id": first, "queued": True, "reason": "queued"}
    expected = [first_result]
    if order == "older-edited":
        refused = {
            "task_id": original,
            "queued": False,
            "reason": "draft changed since triage started",
        }
        expected.insert(0, refused)
    assert c.waiting_pass() == {"project": str(c.repo), "reason": None, "results": expected}
    assert c.ledger.get_task(first)["status"] == "queued"
    assert json.loads(first_record.read_text()) == [first_result]
    assert c.ledger.get_task(second)["status"] == "draft"
    assert c.checks == ["HEAD"]
    if order != "older-edited":
        assert not second_record.exists()
        c.ledger.set_task_status(first, "landed")
        second_result = {"task_id": second, "queued": True, "reason": "queued"}
        assert c.waiting_pass() == {
            "project": str(c.repo),
            "reason": None,
            "results": [second_result],
        }
        assert c.ledger.get_task(second)["status"] == "queued"
        assert json.loads(second_record.read_text()) == [second_result]
        assert c.checks == ["HEAD", "HEAD"]
    else:
        assert json.loads(second_record.read_text()) == [refused]


def test_waiting_pass_ignores_drafts_without_a_current_queue_decision(eligible_draft, monkeypatch):
    c = eligible_draft
    c.vote("report")
    dropped = c.new_draft("dropped-by-triage")
    c.vote(task_id=dropped)
    c.vote("drop", task_id=dropped)
    c.new_draft("no-decision")
    manual = seed_draft(c.ledger, c.repo, None, "manual")
    c.vote(task_id=manual)
    reported = c.new_draft("already-reported")
    c.vote(task_id=reported)
    c.ledger.set_task_status(reported, "reported")
    other_repo = c.repo.parent / "other"
    other_scout = seed_scout(c.ledger, other_repo, "elsewhere")
    c.vote(task_id=seed_draft(c.ledger, other_repo, other_scout))

    def not_called(*args, **kwargs):
        pytest.fail("a non-candidate reached preparation or proof")

    monkeypatch.setattr(scout_auto, "prepare", not_called)
    monkeypatch.setattr(scout_auto, "check_acceptance", not_called)
    assert c.waiting_pass() == {"project": str(c.repo), "reason": None, "results": []}
    assert not c.record.exists()


def test_waiting_pass_refreshes_later_triage_decisions_before_preparing(
    eligible_draft, monkeypatch
):
    c = eligible_draft
    c.clock.now += 0.5
    reported, dropped, ready = (c.new_draft(slug) for slug in ("a-report", "b-drop", "c-queue"))
    for task_id in (reported, dropped, ready):
        c.vote(task_id=task_id)
    prepared = []
    prepare = scout_auto.prepare

    def track_prepare(spec, **kwargs):
        prepared.append(spec.task_id)
        return prepare(spec, **kwargs)

    def triage_during_first_check():
        c.start_session(session="newer", started_at=NOW)
        for task_id, decision in ((reported, "report"), (dropped, "drop"), (ready, "queue")):
            c.vote(decision, session="newer", task_id=task_id)
        c.command_results["mutant"] = {"output": "does not match the first draft's marker"}
        c.mutate = c.command_results.clear

    monkeypatch.setattr(scout_auto, "prepare", track_prepare)
    c.mutate = triage_during_first_check
    refused = {"task_id": c.task_id, "queued": False, "reason": "acceptance check did not pass"}
    accepted = {"task_id": ready, "queued": True, "reason": "queued"}
    assert c.waiting_pass() == {
        "project": str(c.repo),
        "reason": None,
        "results": [refused, accepted],
    }
    assert prepared == [c.task_id, ready]
    assert c.checks == ["HEAD", "HEAD"]
    assert c.ledger.get_task(ready)["status"] == "queued"
    assert [row["task_id"] for row in c.saved_results()] == [c.task_id, ready]


def test_waiting_pass_continues_after_save_failure_reopens_ledger(eligible_draft, monkeypatch):
    c = eligible_draft
    before = c.path.read_bytes(), c.row
    c.clock.now += 0.5
    ready = c.new_draft("second", proof={**PROOF, "run": "./check-second-mutant"})
    c.vote(task_id=ready)
    upsert = c.ledger.upsert_task
    attempts = []

    def fail_first_save(spec, document):
        attempts.append(spec.task_id)
        if len(attempts) == 1:
            raise OSError("private save error")
        return upsert(spec, document)

    monkeypatch.setattr(c.ledger, "upsert_task", fail_first_save)
    failed = {
        "task_id": c.task_id,
        "queued": False,
        "reason": "could not complete automatic queueing",
    }
    accepted = {"task_id": ready, "queued": True, "reason": "queued"}
    assert c.waiting_pass() == {
        "project": str(c.repo),
        "reason": None,
        "results": [failed, accepted],
    }
    assert attempts == [c.task_id, ready]
    assert c.checks == ["HEAD", "HEAD"]
    assert (c.path.read_bytes(), c.row) == before
    assert c.ledger.get_task(ready)["status"] == "queued"
    assert c.saved_results() == [
        {
            **failed,
            "proof_refusal": {
                "base_commit": c.commit,
                "draft_sha256": sha256(before[0]).hexdigest(),
                "reason": failed["reason"],
                "checked_at": NOW,
                "retry": "after_day",
            },
        },
        accepted,
    ]


@pytest.mark.parametrize(
    "gate, reason",
    [
        ("malformed-settings", "could not read automatic queue settings"),
        ("malformed-routing", "could not read automatic queue settings"),
        ("disabled", "project is not enabled for automatic queueing"),
        ("triage-off", "triage is off"),
        ("project-paused", "project scouting is paused"),
        ("queue-paused", "queue is paused"),
        ("experiment", "an experiment is active"),
        ("unfinished", "another automatic task is unfinished"),
        ("max_per_week", "weekly task limit reached (1 of 1)"),
        ("max_cost_usd_per_week", "weekly run cost limit reached ($1 of $1)"),
        ("max_bad_runs_per_week", "weekly bad run limit reached (1 of 1)"),
    ],
)
def test_waiting_pass_refuses_project_before_preparation(eligible_draft, monkeypatch, gate, reason):
    c = eligible_draft
    if gate == "malformed-settings":
        c.config["routing"]["scout"] = None
    elif gate == "malformed-routing":
        c.config["routing"] = None
    elif gate == "disabled":
        c.settings["projects"] = []
    elif gate == "triage-off":
        c.scout_config["triage"] = False
    elif gate == "project-paused":
        c.scout_config["paused_projects"] = [str(c.repo)]
    elif gate == "queue-paused":
        c.ledger.pause_queue("paused by owner")
    elif gate == "experiment":
        c.ledger.start_experiment("trial", {}, quota_brake=0.1, exclude_projects=[])
    elif gate == "unfinished":
        history_task(c, "running", status="queued")
    else:
        c.settings[gate] = 1
        task = history_task(c, "weekly")
        run = history_run(c, task, "past-run", status="failed", cost=1)
        c.ledger.append_event(run, "helmraiser", "run_end", {"status": "failed"})

    def not_called(*args, **kwargs):
        pytest.fail("project refusal did not short-circuit the pass")

    monkeypatch.setattr(scout_auto, "_waiting_drafts", not_called)
    monkeypatch.setattr(scout_auto, "prepare", not_called)
    monkeypatch.setattr(scout_auto, "check_acceptance", not_called)
    assert c.waiting_pass() == {"project": str(c.repo), "reason": reason, "results": []}
    assert not c.record.exists()


def test_project_lock_excludes_both_passes(eligible_draft, monkeypatch):
    c = eligible_draft
    other = c.new_draft("a-earlier-id")
    reason = "another automatic queueing pass is running"
    busy = [{"task_id": task, "queued": False, "reason": reason} for task in (c.task_id, other)]

    def not_called(*args, **kwargs):
        pytest.fail("busy pass reached preparation or proof")

    with scout_auto._project_pass_lock(c.repo, c.data_dir) as acquired:
        assert acquired
        with monkeypatch.context() as m:
            m.setattr(scout_auto, "prepare", not_called)
            m.setattr(scout_auto, "check_acceptance", not_called)
            assert c.waiting_pass() == {"project": str(c.repo), "reason": reason, "results": []}
            assert not c.record.exists()
            assert c.auto_queue(c.task_id, other) == busy
            assert c.saved_results() == busy
        assert c.row["status"] == c.ledger.get_task(other)["status"] == "draft"
    queued = {"task_id": c.task_id, "queued": True, "reason": "queued"}
    assert c.waiting_pass() == {"project": str(c.repo), "reason": None, "results": [queued]}
    assert c.saved_results() == [queued, busy[1]]


def test_project_lock_is_released_when_process_exits(eligible_draft):
    c = eligible_draft
    subprocess.run(
        [
            sys.executable,
            "-c",
            """import os, sys
from pathlib import Path
from helmraiser.loop.scout_auto import _project_pass_lock
with _project_pass_lock(Path(sys.argv[1]), Path(sys.argv[2])) as acquired:
    os._exit(0 if acquired else 1)
""",
            str(c.repo),
            str(c.data_dir),
        ],
        check=True,
        timeout=15,
    )
    (lock,) = c.data_dir.glob("auto-queue-*.lock")
    with scout_auto._project_pass_lock(c.repo, c.data_dir) as acquired:
        assert acquired
    assert lock.is_file()


@pytest.mark.parametrize("malformed", [b"[", b"\xff", b"{}", b"[" * 10_000])
def test_waiting_pass_recovers_records_without_losing_other_rows(eligible_draft, malformed):
    c = eligible_draft
    first = c.task_id
    c.amend(size="M")
    bad_record = c.record
    bad_record.write_bytes(malformed)
    c.clock.now += 0.5
    c.new_scout("next-scout", "next-triage")
    second = c.new_draft("b-ready")
    third = c.new_draft("c-unreached")
    c.vote(task_id=second)
    c.vote(task_id=third)
    unrelated = {"task_id": "unrelated", "queued": False, "reason": "keep this"}
    ready = {"task_id": second, "queued": False, "reason": "old reason", "extra": 1}
    unreached = {"task_id": third, "queued": False, "reason": "not reached"}
    c.record.write_text(json.dumps([unrelated, {"task_id": False}, ready, unreached]))
    refused = {"task_id": first, "queued": False, "reason": "draft is not size S"}
    queued = {"task_id": second, "queued": True, "reason": "queued"}
    assert c.waiting_pass() == {
        "project": str(c.repo),
        "reason": None,
        "results": [refused, queued],
    }
    assert json.loads(bad_record.read_text()) == [refused]
    assert c.saved_results() == [unrelated, {**ready, **queued}, unreached]
    assert c.ledger.get_task(third)["status"] == "draft"
    assert c.checks == ["HEAD"]


def test_auto_queue_record_write_error_keeps_results(eligible_draft, monkeypatch):
    c = eligible_draft
    refused = c.task_id
    c.amend(size="M")
    accepted = c.new_draft("accepted")
    c.vote(task_id=accepted)
    scout_dir = RunDir(c.scout, c.data_dir).path
    record = scout_dir / "auto-queue.json"
    replace = Path.replace
    attempts = []

    def fail_record(source, destination):
        if destination == record:
            attempts.append(source)
            raise OSError("cannot publish the queue results")
        return replace(source, destination)

    monkeypatch.setattr(Path, "replace", fail_record)
    assert c.auto_queue(refused, accepted) == [
        {"task_id": refused, "queued": False, "reason": "draft is not size S"},
        {"task_id": accepted, "queued": True, "reason": "queued"},
    ]
    assert c.ledger.get_task(refused)["status"] == "draft"
    row = c.ledger.get_task(accepted)
    assert row["status"] == "queued"
    assert parse_frontmatter(row["snapshot"])["frontmatter"]["queued_by"] == "helmraiser"
    assert (
        len(attempts) == 2
    )  # Each completed draft attempts publication even if the previous one failed.
    assert list(scout_dir.iterdir()) == []
