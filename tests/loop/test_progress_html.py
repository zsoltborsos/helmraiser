import re
from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta
from html import escape
from html.parser import HTMLParser
from typing import Any

import pytest

from helmraiser.loop.progress_html import ProgressTrendDay, render_progress_html
from helmraiser.loop.progress_style import LandedDay, day_bars, landed_item
from helmraiser.loop.structure_note import validate_structure_note
from tests.loop.test_structure_note import SAMPLE

PR_URL = "https://example.test/project/pull/12"


class _Page(HTMLParser):
    def __init__(self, html: str) -> None:
        super().__init__()
        self.headings: list[str] = []
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.text: list[str] = []
        self._heading = False
        self.feed(html)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))
        self._heading = tag in {"h1", "h2"}
        if tag == "p":
            self.text.append("\n")

    def handle_endtag(self, tag: str) -> None:
        self._heading = False
        if tag in {"p", "li", "h1", "h2"}:
            self.text.append("\n")

    def handle_data(self, data: str) -> None:
        self.text.append(data)
        if self._heading:
            self.headings.append(data)

    @property
    def links(self) -> list[tuple[str, str | None]]:
        return [(tag, attrs["href"]) for tag, attrs in self.tags if "href" in attrs]


@pytest.fixture
def report() -> dict[str, Any]:
    return {
        "project": "/work/project",
        "window": {
            "since": "24h",
            "from": "2026-12-20T00:00:00+00:00",
            "to": "2026-12-21T00:00:00+00:00",
        },
        "headline": {
            "drafts_proposed": 5,
            "drafts_queued_by_hand": 2,
            "drafts_queued_automatically": 0,
            "drafts_reported": 1,
            "drafts_dropped": 1,
            "drafts_auto_closed": 1,
            "runs_landed": 2,
            "runs_in_flight": 1,
            "cost_by_source_usd": {"manual": 0.1, "scout": 0.2, "auto": 0.0},
            "triage_sessions": 3,
            "triage_cost_usd": 0.25,
        },
        "landed": [
            {
                "run_id": "scout-run",
                "task_id": "scout-task",
                "landed_at": "2026-12-20T08:30:00+00:00",
                "title": "Build progress",
                "source": "scout",
                "why": "See what moved.",
                "cost_usd": 0.2,
                "review_rounds": 2,
                "pr_url": PR_URL,
                "files_changed": 3,
                "insertions": 8,
                "deletions": 4,
            },
            {
                "run_id": "manual-run",
                "task_id": "manual-task",
                "landed_at": "2026-12-20T00:00:00+00:00",
                "title": "Document progress",
                "source": "manual",
                "why": "",
                "cost_usd": 0.1,
                "review_rounds": 1,
                "pr_url": None,
                "files_changed": None,
                "insertions": None,
                "deletions": None,
            },
        ],
        "in_flight": [
            {
                "run_id": "pending-run",
                "title": "Review the guide",
                "source": "manual",
                "status": "awaiting_approval",
                "pending": "merge",
            },
        ],
        "drafts": {
            "reported": [
                {
                    "task_id": "project/follow-up",
                    "title": "Write a follow-up",
                    "reason": "Wait for owner input",
                    "promote_command": "helmraiser drafts promote project/follow-up",
                },
            ],
            "dropped": [
                {
                    "task_id": "project/duplicate",
                    "title": "Duplicate idea",
                    "class": "duplicate",
                    "reason": "Already done",
                    "auto_closed": False,
                },
                {
                    "task_id": "project/unwanted",
                    "title": "Unwanted idea",
                    "class": "unwanted",
                    "reason": "Past the limit",
                    "auto_closed": True,
                },
            ],
            "left_for_a_person": [],
        },
        "other_commits": [
            {
                "sha": "abcdef0123456789abcd" * 2,
                "subject": "Update the plan independently",
                "committed_at": "2026-12-20T20:30:59.123456+02:00",
            },
        ],
        "plan": {
            "tasks": {
                "added": [{"id": "T-2", "title": "Schedule the report"}],
                "removed": [{"id": "T-1", "title": "Ship the report"}],
            },
            "known_issues": {
                "opened": [{"id": "KI-2", "title": "Wrong total", "status": "open"}],
                "status_changed": [
                    {
                        "id": "KI-1",
                        "title": "Missing total",
                        "old_status": "open",
                        "new_status": "fixed",
                    },
                ],
            },
        },
        "triage": {
            "decided": 4,
            "agreed": 3,
            "agreement_rate": 0.75,
            "gate_held": 2,
            "queue_on_wrong": 1,
        },
    }


def test_progress_html_sections_and_content(report: dict[str, Any]) -> None:
    html = render_progress_html(report)
    page = _Page(html)
    assert html.startswith('<!doctype html>\n<html lang="en">')
    assert html.endswith("</body>\n</html>")
    assert ("meta", {"charset": "utf-8"}) in page.tags
    assert "<title>Project progress — /work/project</title>" in html
    assert html.count("<style>") == 1
    assert "@media (prefers-color-scheme: dark)" in html
    assert "@media print" in html
    assert page.headings == [
        "project: 2 landed",
        "What landed",
        "In flight",
        "Issues and tasks that changed",
        "Kept for later",
        "Dropped",
    ]
    assert page.links == [("a", PR_URL)]
    fragments = [
        "24h: 2026-12-20 00:00 to 2026-12-21 00:00 (UTC)",
        '<p class="note">/work/project</p>',
        "Run spend: manual $0.1000, scout $0.2000, auto $0.0000",
        "Drafts: 5 proposed, 2 queued by hand, 0 queued automatically, "
        "1 reported, 1 dropped, 1 closed automatically",
        "1 in flight",
        "Triage: 3 sessions, $0.2500",
        "<h2>What landed</h2>",
        "<span>Build progress</span>",
        "<span>Document progress</span>",
        "<h2>In flight</h2>",
        "<h2>Issues and tasks that changed</h2>",
        '<strong>Open</strong> · Wrong total <span class="mute">(KI-2, new)</span>',
        '<strong>Open → Fixed</strong> · Missing total <span class="mute">(KI-1, updated)</span>',
        '<strong>Task added</strong> · Schedule the report <span class="mute">(T-2)</span>',
        '<strong>Task removed</strong> · Ship the report <span class="mute">(T-1)</span>',
        "<strong>Write a follow-up</strong> — Wait for owner input",
        "<strong>Duplicate idea</strong> (duplicate) — Already done",
        "<strong>Unwanted idea</strong> (unwanted) (closed automatically) — Past the limit",
        "<summary>Other commits</summary>",
        "<summary>Triage agreement</summary>",
    ]
    reading_order = " ".join(html.split())
    cursor = 0
    for fragment in fragments:
        pos = reading_order.find(fragment, cursor)
        assert pos >= cursor, fragment
        cursor = pos + len(fragment)
    folds = re.findall(
        r'<details(?: class="run")?><summary>(.*?)</summary>(.*?)</details>', html, re.S
    )
    scout, manual, pending, promote, commits, triage = folds
    assert scout[0] == '<b class="tag s">scout</b><span>Build progress</span><em>$0.20</em>'
    assert "Why: See what moved." in scout[1]
    assert "$0.2000 · Review rounds: 2 · 3 files, +8 −4 · run <code>scout-run</code>" in scout[1]
    assert f'PR: <a href="{PR_URL}">{PR_URL}</a>' in scout[1]
    assert manual[0] == '<b class="tag m">manual</b><span>Document progress</span><em>$0.10</em>'
    assert (
        "$0.1000 · Review rounds: 1 · diff unavailable · run <code>manual-run</code>" in manual[1]
    )
    assert pending[0] == (
        '<b class="tag m">manual</b>'
        "<span>Review the guide — awaiting_approval; pending merge approval</span>"
    )
    assert "<code>pending-run</code>" in pending[1]
    assert promote[0] == "Promote this draft"
    assert f"<code>{report['drafts']['reported'][0]['promote_command']}</code>" in promote[1]
    assert commits[0] == "Other commits"
    assert (
        "<code>abcdef012345</code> Update the plan independently — 2026-12-20 18:30 UTC"
        in commits[1]
    )
    assert triage[0] == "Triage agreement"
    assert "Triage agreement to date: 3/4 (75.0%); gate held: 2; queue on wrong: 1" in triage[1]
    assert html.count("Why:") == 1
    assert html.count("PR:") == 1
    assert "Nothing moved" not in html
    assert "<svg" not in html and "<table" not in html and '<p class="key">' not in html


def test_progress_html_shows_the_estimate_in_landing_details(report: dict[str, Any]) -> None:
    report["landed"][0]["estimate_usd"] = 3.0
    report["landed"][1]["estimate_usd"] = None

    html = render_progress_html(report)

    scout, manual, *_ = re.findall(
        r'<details class="run"><summary>(.*?)</summary>(.*?)</details>', html, re.S
    )
    assert scout[0] == '<b class="tag s">scout</b><span>Build progress</span><em>$0.20</em>'
    assert "$0.2000 (estimated $3.00) · Review rounds: 2" in scout[1]
    assert "$0.1000 · Review rounds: 1" in manual[1]


def test_progress_html_automatic_work(report: dict[str, Any]) -> None:
    report["landed"].append(
        {**report["landed"][0], "source": "auto", "title": "Repair a test", "cost_usd": 0.3}
    )
    report["in_flight"][0]["source"] = "auto"
    report["headline"]["runs_landed"] = 3
    report["headline"]["drafts_queued_automatically"] = 1
    report["headline"]["cost_by_source_usd"]["auto"] = 0.3

    html = render_progress_html(report)

    header = " ".join(html.split("</header>", 1)[0].split())
    assert "2 queued by hand, 1 queued automatically" in header
    assert "Run spend: manual $0.1000, scout $0.2000, auto $0.3000" in header
    assert "<dt>Run spend in the window</dt><dd>$0.60</dd>" in header
    landed = html.split("<h2>What landed</h2>", 1)[1].split("</section>", 1)[0]
    assert re.findall(r"<summary>(.*?)</summary>", landed) == [
        '<b class="tag s">scout</b><span>Build progress</span><em>$0.20</em>',
        '<b class="tag m">manual</b><span>Document progress</span><em>$0.10</em>',
        '<b class="tag s">auto</b><span>Repair a test</span><em>$0.30</em>',
    ]
    in_flight = html.split("<h2>In flight</h2>", 1)[1].split("</section>", 1)[0]
    assert (
        '<summary><b class="tag s">auto</b>'
        "<span>Review the guide — awaiting_approval; pending merge approval</span></summary>"
    ) in in_flight


@pytest.mark.parametrize("weekly", [False, True])
def test_progress_html_links_to_architecture_only_when_requested(
    report: dict[str, Any], weekly: bool
) -> None:
    del report["in_flight"]  # Both the daily and weekly pages are historical.
    if weekly:
        report["window"]["since"] = "7d"
    link = '<a href="architecture.html">Architecture map</a>'
    assert link not in render_progress_html(report)
    html = render_progress_html(report, has_architecture=True)
    assert html.count(link) == 1
    assert link in html.split("</header>", 1)[0]


def test_progress_html_escapes_values_and_limits_links(report: dict[str, Any]) -> None:
    special = "<script> & \"double\" and 'single'"
    title = f"Task {special}"
    why = f"Goal {special}"
    reason = f"Reason {special}"
    subject = f"Commit {special}"
    url = PR_URL + "?sort=\"a\"&q='b'"
    report["project"] = f"/work/{special}"
    run_id = f"Run {special}"
    command = f"helmraiser drafts promote {special}"
    report["landed"][0].update(title=title, why=why, pr_url=url, run_id=run_id)
    report["in_flight"][0]["run_id"] = f"Pending {special}"
    report["drafts"]["reported"][0].update(reason=reason, promote_command=command)
    report["other_commits"][0]["subject"] = subject
    report["plan"]["tasks"]["added"][0]["title"] = f"Plan {special}"
    html = render_progress_html(report)
    page = _Page(html)
    for value in (
        report["project"],
        title,
        why,
        reason,
        subject,
        f"Plan {special}",
        url,
        run_id,
        f"Pending {special}",
        command,
    ):
        assert escape(value, quote=True) in html
        assert value in "".join(page.text)
    assert page.links == [("a", url)]
    report["landed"][0]["why"] = f"Try `{special}` with ``literal`` and `unmatched."
    report["landed"][0]["title"] = "Keep `title` literal"
    code_html = render_progress_html(report)
    assert f"Why: Try <code>{escape(special)}</code> with ``literal`` and `unmatched." in code_html
    assert "Keep `title` literal" in code_html
    assert "<script>" not in code_html
    assert {tag for tag, _ in page.tags}.isdisjoint({"script", "link", "img", "iframe", "object"})
    assert all("src" not in attrs for _, attrs in page.tags)
    assert "url(" not in html


def test_progress_html_lists_drafts_by_task_not_title(report: dict[str, Any]) -> None:
    report["landed"][0]["title"] = "Write a follow-up"
    reported = report["drafts"]["reported"]
    reported.append(
        dict(reported[0], task_id="scout-task", reason="Already landed", promote_command="Hide me")
    )
    for dropped in report["drafts"]["dropped"]:
        dropped["task_id"] = "manual-task"
    report["headline"]["drafts_reported"] = 2
    original = deepcopy(report)

    html = render_progress_html(report)

    assert report == original
    assert "<h2>Kept for later</h2>" in html
    assert html.count("Write a follow-up") == 2  # A landed run and a different draft.
    assert "Wait for owner input" in html
    assert "helmraiser drafts promote project/follow-up" in html
    assert "2 reported, 1 dropped, 1 closed automatically" in " ".join(html.split())
    for hidden in (
        "Already landed",
        "Hide me",
        "Duplicate idea",
        "Unwanted idea",
        "<h2>Dropped</h2>",
    ):
        assert hidden not in html

    reported.pop(0)
    assert "<h2>Kept for later</h2>" not in render_progress_html(report)


@pytest.mark.parametrize(
    "key, heading",
    [("left_for_a_person", "Left for a person"), ("waiting_for_a_turn", "Waiting for its turn")],
)
def test_progress_html_shows_escaped_refusal_as_activity(
    report: dict[str, Any], key: str, heading: str
) -> None:
    title = "Improve the <b> report"
    reason = "Waiting for <b> to settle"
    report.update(landed=[], in_flight=[], plan={}, other_commits=[], triage=None)
    report["headline"].update({key: 0 for key in report["headline"] if key != "cost_by_source_usd"})
    report["headline"]["cost_by_source_usd"] = {"manual": 0.0, "scout": 0.0, "auto": 0.0}
    report["drafts"] = {
        "reported": [],
        "dropped": [],
        "left_for_a_person": [],
        "waiting_for_a_turn": [],
        key: [{"task_id": "project/draft", "title": title, "reason": reason}],
    }

    html = render_progress_html(report)

    assert _Page(html).headings == ["project: 0 landed", heading]
    assert f"<li><strong>{escape(title)}</strong> — {escape(reason)}</li>" in html
    assert title not in html and reason not in html
    assert "Nothing moved in the window." not in html


def test_progress_html_folds_long_issue_statuses(report: dict[str, Any]) -> None:
    long_open = '**Open**: Needs a <script> & "quoted" update.\nMore context.'
    long_fixed = "`Fixed` — Now safe after <script>."
    issues = report["plan"]["known_issues"]
    issues["opened"][0]["status"] = long_open
    issues["opened"].append({"id": "KI-3", "title": "Another issue", "status": "~~accepted~~."})
    issues["status_changed"][0].update(old_status="_Deferred_", new_status=long_fixed)
    before = deepcopy(issues)

    html = render_progress_html(report)

    assert issues == before
    assert (
        '<strong>Open</strong> · Wrong total <span class="mute">(KI-2, new)</span>'
        f"<details><summary>Full status</summary>\n<p>{escape(long_open)}</p></details>"
    ) in html
    assert (
        '<strong>Deferred → Fixed</strong> · Missing total <span class="mute">(KI-1, updated)</span>'
        "<details><summary>Full status</summary>\n<p>Previous: _Deferred_</p>"
        f"<p>Current: {escape(long_fixed)}</p></details>"
    ) in html
    assert (
        '<strong>Accepted</strong> · Another issue <span class="mute">(KI-3, new)</span></li>'
        in html
    )
    assert html.count("<summary>Full status</summary>") == 2
    assert "<script>" not in html


@pytest.mark.parametrize(
    ("old", "new"), [("Open — needs a test", "**Open** — needs review"), ("open", "**Open**")]
)
def test_progress_html_shows_unchanged_issue_label_once(
    report: dict[str, Any], old: str, new: str
) -> None:
    report["plan"]["known_issues"]["status_changed"][0].update(old_status=old, new_status=new)

    html = render_progress_html(report)

    assert (
        '<strong>Open</strong> · Missing total <span class="mute">(KI-1, updated)</span>'
        "<details><summary>Full status</summary>\n"
        f"<p>Previous: {escape(old)}</p><p>Current: {escape(new)}</p></details>"
    ) in html


def test_progress_html_renders_inline_code_in_plan_titles(report: dict[str, Any]) -> None:
    plan = report["plan"]
    rows = (
        plan["known_issues"]["opened"][0],
        plan["known_issues"]["status_changed"][0],
        plan["tasks"]["added"][0],
        plan["tasks"]["removed"][0],
    )
    for row in rows:
        row["title"] = 'Check `<script>` & "quotes"'

    html = render_progress_html(report)

    assert html.count("Check <code>&lt;script&gt;</code> &amp; &quot;quotes&quot;") == len(rows)
    assert "<script>" not in html


@pytest.mark.parametrize(
    "url",
    [
        "javascript:void(0)",
        "file:///local/pull/12",
        "/project/pull/12",
        "//example.test/project/pull/12",
        "https:///project/pull/12",
        "http://[invalid",
        "https://example.test:bad-port/pull/12",
        "https://example.test/space here",
        "https://exam\nple.test/pull/12",
        "https://example.test/pull/\x7f12",
        "https://example.test\\project/pull/12",
    ],
)
def test_progress_html_invalid_pr_is_not_a_link(report: dict[str, Any], url: str) -> None:
    report["landed"][0]["pr_url"] = url
    html = render_progress_html(report)
    page = _Page(html)
    assert f" · PR: {escape(url, quote=True)}</p>" in html
    assert not page.links
    assert all(tag != "a" for tag, _ in page.tags)


@pytest.mark.parametrize("with_triage", [False, True])
def test_progress_html_empty_window(report: dict[str, Any], with_triage: bool) -> None:
    report.update(
        landed=[],
        in_flight=[],
        drafts={"reported": [], "dropped": [], "left_for_a_person": []},
        other_commits=[],
    )
    report["plan"] = {"tasks": {"added": [], "removed": []}}
    headline = report["headline"]
    headline.update({key: 0 for key in headline if key != "cost_by_source_usd"})
    headline["cost_by_source_usd"] = {"manual": 0.0, "scout": 0.0}
    report["triage"] = (
        {"decided": 0, "agreed": 0, "agreement_rate": None, "gate_held": 0, "queue_on_wrong": 0}
        if with_triage
        else None
    )
    html = render_progress_html(report)
    page = _Page(html)
    assert page.headings == ["project: 0 landed"]
    assert html.count("<p>Nothing moved in the window.</p>") == 1
    assert not page.links
    if with_triage:
        assert html.index("Nothing moved in the window.") < html.index(
            "<summary>Triage agreement</summary>"
        )
        assert "Triage agreement to date: 0/0 (n/a); gate held: 0; queue on wrong: 0" in html
    else:
        assert "Triage agreement to date" not in html


def _historical(report: dict[str, Any], *, weekly: bool = False) -> None:
    del report["in_flight"]
    del report["headline"]["runs_in_flight"]
    if weekly:
        report["window"]["since"] = "7d"
        report["window"]["from"] = "2026-12-14T00:00:00+00:00"


def test_progress_html_historical_trend(report: dict[str, Any]) -> None:
    _historical(report, weekly=True)
    original = deepcopy(report)
    day = ProgressTrendDay(
        day=date(2026, 12, 14),
        runs_landed=2,
        run_cost_usd=0.6,
        scout_runs_landed=1,
        auto_runs_landed=1,
        drafts_queued_by_hand=0,
        drafts_reported=0,
        drafts_dropped=0,
        drafts_auto_closed=1,
        share_worth_queueing=None,
    )
    tomorrow = replace(day, day=date(2026, 12, 15), drafts_reported=1, share_worth_queueing=0.0)

    html = render_progress_html(report, trend=[day, tomorrow])

    assert report == original
    assert "<h1>project: 2 landed</h1>" in html
    assert "in flight" not in html.lower()
    assert "<svg" in html
    summary = "<details><summary>Weekly trend</summary>"
    assert html.index("<summary>Triage agreement</summary>") < html.index(summary)
    table = html.split(summary, 1)[1].split("</details>", 1)[0]
    assert "<table>" in table
    for heading in (
        "UTC date",
        "Runs landed",
        "Run cost",
        "Scout runs landed",
        "Started automatically",
        "Drafts queued by hand",
        "Reported",
        "Dropped by the owner",
        "Closed automatically",
        "Share worth queueing",
    ):
        assert f'<th scope="col">{heading}</th>' in table
    assert (
        "<td>2026-12-14</td><td>2</td><td>$0.6000</td><td>1</td><td>1</td><td>0</td>"
        "<td>0</td><td>0</td><td>1</td><td></td></tr>" in table
    )
    assert "<td>1</td><td>0.0%</td></tr>" in table
    assert table.index("2026-12-14") < table.index("2026-12-15")


def test_progress_html_weekly_header_has_one_spend_total(report: dict[str, Any]) -> None:
    _historical(report, weekly=True)
    # The window rounds after summing, while each trend day rounds independently.
    raw_costs = [0.20104] * 4 + [0.20094, 0.0, 0.0]
    report["headline"]["cost_by_source_usd"] = {"scout": round(sum(raw_costs), 4)}
    trend = [
        ProgressTrendDay(
            day=date(2026, 12, 14) + timedelta(days=i),
            runs_landed=0,
            run_cost_usd=round(cost, 4),
            scout_runs_landed=0,
            auto_runs_landed=0,
            drafts_queued_by_hand=0,
            drafts_reported=0,
            drafts_dropped=0,
            drafts_auto_closed=0,
            share_worth_queueing=None,
        )
        for i, cost in enumerate(raw_costs)
    ]

    html = render_progress_html(report, trend=trend)
    header, _, activity = html.partition("</header>")

    assert "<dt>Run spend in the window</dt><dd>$1.01</dd>" in header
    assert "<dt>Run spend in 7 days</dt>" not in header
    assert "<dt>Landed in 7 days</dt>" not in header
    assert "<svg" in header
    assert "<details><summary>Weekly trend</summary>" in activity
    assert "<td>$0.2010</td>" in activity and "<td>$0.2009</td>" in activity


def test_progress_html_daily_chart_without_table(report: dict[str, Any]) -> None:
    _historical(report)
    day = ProgressTrendDay(
        day=date(2026, 12, 14),
        runs_landed=0,
        run_cost_usd=0.0,
        scout_runs_landed=0,
        auto_runs_landed=0,
        drafts_queued_by_hand=0,
        drafts_reported=0,
        drafts_dropped=0,
        drafts_auto_closed=0,
        share_worth_queueing=None,
    )
    trend = [replace(day, day=day.day + timedelta(days=i)) for i in range(7)]
    trend[-2] = replace(trend[-2], runs_landed=1, run_cost_usd=0.1)
    trend[-1] = replace(
        trend[-1], runs_landed=3, run_cost_usd=0.6, scout_runs_landed=2, auto_runs_landed=1
    )

    html = render_progress_html(report, trend=trend)
    header, _, activity = html.partition("</header>")

    assert "<svg" in header and "<svg" not in activity
    assert "Saturday 19 December 2026: 0 scout, 1 manual" in header
    assert "Sunday 20 December 2026: 2 scout, 1 manual" in header
    assert "</i>Scout" in header and "</i>Manual" in header
    assert "<dt>Landed in 7 days</dt><dd>4</dd>" in header
    assert "<dt>Run spend in 7 days</dt><dd>$0.70</dd>" in header
    assert '<details class="day">' not in activity
    assert "<table" not in html and "Weekly trend" not in html
    assert "<svg" not in render_progress_html(report, trend=[])


def test_progress_html_weekly_landings_grouped_by_utc_day(report: dict[str, Any]) -> None:
    _historical(report, weekly=True)
    scout, manual = report["landed"]
    earlier = dict(
        manual,
        run_id="earlier",
        title="Landed just before midnight UTC",
        cost_usd=0.4,
        landed_at="2026-12-20T00:59:59+01:00",  # Still Saturday in UTC.
    )
    report["landed"] = [earlier, scout, manual]
    report["headline"]["runs_landed"] = 3

    html = render_progress_html(report)

    days = re.findall(
        r'<details class="day"><summary>(.*?)</summary>(.*?)</details>(?=\n<details class="day"|</section>)',
        html,
        re.S,
    )
    sunday, saturday = days
    assert sunday[0] == "Sunday 20 December 2026: 2 landed, $0.30"
    assert sunday[1].count('<details class="run">') == 2
    assert sunday[1].index("Build progress") < sunday[1].index("Document progress")
    assert saturday[0] == "Saturday 19 December 2026: 1 landed, $0.40"
    assert saturday[1].count('<details class="run">') == 1
    assert "Landed just before midnight UTC" in saturday[1]
    assert "<svg" not in html and "<table" not in html


@pytest.mark.parametrize("weekly", [False, True])
def test_progress_html_shows_proof_outside_run_fold(report: dict[str, Any], weekly: bool) -> None:
    _historical(report, weekly=weekly)
    scout, manual = report["landed"]
    scout["proved"] = ["test <b>", "test two"]
    manual["proved"] = []

    html = render_progress_html(report)

    proof = (
        "<p>Tests that now fail when their behaviour breaks: "
        "&quot;test &lt;b&gt;&quot;; &quot;test two&quot;</p>"
    )
    folds = list(re.finditer(r'<details class="run">.*?</details>', html, re.S))
    first, second = folds
    assert "Build progress" in first[0] and "Document progress" in second[0]
    assert all("behaviour breaks:" not in fold[0] for fold in folds)
    assert html.startswith(proof, first.end())
    assert html.count("behaviour breaks:") == 1
    assert "test <b>" not in html


def test_shared_day_bars() -> None:
    days = [LandedDay(date(2026, 12, 18) + timedelta(days=i), 0, 0) for i in range(7)]
    assert day_bars(days).count('<rect class="z"') == 7
    days[6] = replace(days[6], scout=3, manual=1)
    days[5] = replace(days[5], manual=2)

    for compact, max_height in ((False, 188), (True, 34)):
        page = _Page(day_bars(days, compact=compact))
        svg = next(attrs for tag, attrs in page.tags if tag == "svg")
        assert svg["role"] == "img"
        alternative = svg["aria-label"]
        assert alternative is not None
        assert alternative.count(" scout,") == 7
        assert "Friday 18 December 2026: 0 scout, 0 manual" in alternative
        assert "Thursday 24 December 2026: 3 scout, 1 manual" in alternative
        bars = [attrs for tag, attrs in page.tags if tag == "rect"]
        assert [bar["class"] for bar in bars] == ["z"] * 5 + ["m", "m", "s"]
        assert [float(bar["height"] or 0) for bar in bars[-3:]] == [
            max_height / 2,
            max_height / 4,
            max_height * 3 / 4,
        ]
        assert float(bars[-1]["y"] or 0) < float(bars[-2]["y"] or 0)
        assert sum(tag == "text" for tag, _ in page.tags) == (0 if compact else 14)
        assert ("Thu 24" in page.text) is not compact


def test_shared_landed_item(report: dict[str, Any]) -> None:
    run = report["landed"][0]
    run.update(title="Fix <title>", why="Check <reason>", run_id="full<id>", pr_url="file:///pr")
    html = landed_item(run)
    page = _Page(html)
    assert page.tags[0] == ("details", {"class": "run"})
    assert "<span>Fix &lt;title&gt;</span><em>$0.20</em></summary>" in html
    assert "<p>Why: Check &lt;reason&gt;</p>" in html
    assert "$0.2000 · Review rounds: 2 · 3 files, +8 −4" in html
    assert "<code>full&lt;id&gt;</code> · PR: file:///pr" in html
    assert not page.links
    assert "diff unavailable" in landed_item(report["landed"][1])


def test_landed_structure_block(report: dict[str, Any]) -> None:
    run = report["landed"][0]
    original = landed_item(run)
    a = {"id": "a", "name": "<script>alert('a')</script>"}
    b = {"id": "b", "name": "Tools & `more`"}
    c = {"id": "c", "name": "Another"}
    run["structure"] = {
        "links_added": [
            {"from": a, "to": b, "mutual": True},
            {"from": b, "to": c, "mutual": False},
        ],
        "links_removed": [{"from": c, "to": a}],
        "dependencies_added": ["new-api"],
        "files_added": [
            {"path": "src/<img>.py", "part": a},
            {"path": "src/control\n.py", "part": None},
            *({"path": f"src/new-{n}.py", "part": b} for n in range(2, 6)),
        ],
        "files_removed": [{"path": f"src/old-{n}.py", "part": None} for n in range(7)],
    }
    html = landed_item(run)
    expected_lines = [
        f"New connection: {a['name']} → {b['name']} — these two now depend on each other",
        f"New connection: {b['name']} → Another",
        f"Connection removed: Another → {a['name']}",
        "New dependency: new-api",
        f"New files: src/<img>.py [{a['name']}], 'src/control\\n.py' [unplaced], "
        + ", ".join(f"src/new-{n}.py [{b['name']}]" for n in range(2, 5))
        + ", and 1 more",
        "Files removed: "
        + ", ".join(f"src/old-{n}.py [unplaced]" for n in range(5))
        + ", and 2 more",
    ]
    note = "<br>".join(escape(line) for line in expected_lines)
    assert html == f'<div class="landing-with-structure">{original}<p>{note}</p></div>'
    assert html.count("these two now depend on each other") == 1
    assert "<script>" not in html and "<img>" not in html
    assert "src/new-5.py" not in html and "src/old-5.py" not in html
    assert html in render_progress_html(report)


@pytest.mark.parametrize("weekly", [False, True])
@pytest.mark.parametrize("facts", [False, True])
def test_landed_structure_note_below_run_and_before_facts(report, weekly, facts):
    _historical(report, weekly=weekly)
    run = report["landed"][0]
    original = landed_item(run)
    run["structure_note"] = validate_structure_note(
        {
            **SAMPLE,
            "title": '<img onerror="x">',
            "text": "It used to run alone. Now it calls <script>'x'</script>.",
        }
    )
    if facts:
        run["structure"] = {
            "files_added": [],
            "files_removed": [],
            "links_added": [],
            "links_removed": [],
            "dependencies_added": ["tiny-dep"],
        }
    page = render_progress_html(report)
    item = landed_item(run)
    assert item in page
    title = '<p class="structure-note-title">&lt;img onerror=&quot;x&quot;&gt;</p>'
    text = '<p class="structure-note-text">It used to run alone. Now it calls &lt;script&gt;&#x27;x&#x27;&lt;/script&gt;.</p>'
    assert item.startswith(
        f'<div class="landing-with-structure">{original}<div class="structure-note">{title}{text}'
    )
    assert item.index(text) < item.index("<h4>Before</h4>") < item.index("<h4>After</h4>")
    assert page.count('class="structure-picture"') == 2
    assert "<img" not in page and "<script>" not in page
    if facts:
        assert item.endswith("</div><p>New dependency: tiny-dep</p></div>")
    else:
        assert "New dependency:" not in item


def test_no_structure_keeps_existing_html(report: dict[str, Any]) -> None:
    run = report["landed"][0]
    original = (
        '<details class="run"><summary><b class="tag s">scout</b>'
        "<span>Build progress</span><em>$0.20</em></summary>"
        '<div><p>Why: See what moved.</p><p class="mute">'
        "$0.2000 · Review rounds: 2 · 3 files, +8 −4 · run <code>scout-run</code>"
        f' · PR: <a href="{PR_URL}">{PR_URL}</a></p></div></details>'
    )
    page = render_progress_html(report)
    assert landed_item(run) == original
    assert original in page
    run["structure"] = None
    run["structure_note"] = None
    assert landed_item(run) == original
    assert render_progress_html(report) == page

    run["structure"] = {"unavailable": "bad <map> & files"}
    note = '<p class="mute">Structure unavailable: bad &lt;map&gt; &amp; files</p>'
    assert landed_item(run) == f'<div class="landing-with-structure">{original}{note}</div>'
    updated = render_progress_html(report)
    assert original in updated
    assert updated.count(note) == 1
