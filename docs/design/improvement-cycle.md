# Improvement cycle: triage, reports and limits

Scouts propose tasks on a timer: the worker starts a due scout when it has a free slot. A landing
does not start one, and no lens is guaranteed a turn on a given day. This
design decides what happens to those drafts: which ones may run without a person, how the
owner follows what the cycle did, and how the cycle stops itself once a project has run out
of worthwhile work. It was agreed with the owner on 2026-12-20 and extended the same day with per-lens
scheduling, daily back-off, staleness checks and an architecture lens. On 2026-12-28 the owner
revised what may run without a person, the pace and the order of work; the sections below are
current. Tasks in [TASKS.md](../../TASKS.md) cite it.

## Why

- **Review is the bottleneck, not discovery.** With a pending-draft cap of six, most focus
  projects sit at the cap: scouting stops until someone reviews.
- **Draft quality now varies by project, not by prompt.** After the scout prompt change of
  2026-12-19, new drafts confirm their premise in code and state behaviour, and most that were
  queued passed review on the first round. But in a heavily reviewed codebase the remaining
  findings are real yet worth little; in one project six scouts in a day produced two tasks
  worth running.
- **An unbounded cycle drifts.** Left alone it moves from real defects to theoretical edge
  cases and unrequested features. The cycle needs a value judgement, a budget and a way to
  back off.

## Decisions

### Scope

- **Opt-in per project.** Automatic queueing is enabled project by project, starting with the
  projects whose drafts are accepted most often. Other focus projects keep scouting with
  drafts reported only. A work project is never automatic.
- **Direction comes first.** Each project's `.helmraiser/notes.md` opens with a short
  Direction section: goals now and next, what is not wanted now, and what is good enough.
  Scouts and triage judge drafts against it. A project without one is never automatic.
- **What may run without a person (revised 2026-12-28).** Only work that a recorded check
  proves and that cannot change what a project does:

  | Draft | Handling |
  |---|---|
  | A test that proves nothing (`False picture:`) | automatic |
  | A document that contradicts the code | a coordinator session decides; automatic later, behind its own switch |
  | A duplicate test to remove (`Duplicate:`) | a coordinator session decides |
  | A defect normal use reaches; plan and state files; agent instructions and skills | a coordinator session decides |
  | A missing test (`Gap:`) | report only, except for safety, privacy or loss of data, which a coordinator session decides |
  | Features, refactors, guard scripts, hardening | report only |

  Every automatic draft is also size `S` and risk `normal`, edits only test files or only
  documents (judged on the final paths, after intake's additions), and has passed its
  acceptance check with at least one step red on the base for the declared reason: the weak
  test survived the break, or the stale text is there. Fake tests come first because breaking the
  code in a copy shows that a test is fake. Defect drafts agree less often and stay with a
  person.
- **Documents wait for better agreement.** Until 2026-12-24, coordinators queued every document
  draft that triage would have (16 of 16). On 2026-12-28, the first batch judged against the
  Direction sections, triage would have queued four of six and the coordinator ran none: true,
  but nobody was misled. Triage had not seen those sections. Switch documents on once triage,
  judging by them, agrees with coordinators on at least 80% of ten or more document drafts.
- **The label is a model's word.** `Gap:` and `False picture:` drafts both name existing tests
  in their checks, so no recorded fact separates them (checked on 22 drafts, 2026-12-28).
  The scout's label and triage's verdict must agree.
- **Runs still stop for review.** An automatically queued run ends at awaiting approval, and a
  coordinator session reviews and lands it as today. Automatic landing may be reconsidered
  after about 20 clean automatic runs in a row.
- **No wider access.** An automatic run that asks for more paths fails instead of waiting for
  an answer: the draft was not as small as it looked.
- **Ownership.** An automatic task records that Helmraiser queued it and has no owning
  session, so any coordinator session may review and land it. Its queueing never counts as an
  owner decision: not in triage's history, not in the agreement rate.

### Triage

- **A separate judge.** After each scout, one pi session on the review profile judges that
  scout's drafts together (at most three). It reads each draft, the code at its cited
  `file:line` entries, the project notes, and the project's last 20 triage and owner
  decisions with their reasons. For each draft it answers `queue`, `report` or `drop`, with
  one sentence of reason.
- **Shadow mode first.** Triage records its decision and changes nothing until auto-queueing
  is enabled by hand for a project. Every owner decision on a scout draft (queue, drop with
  class, promote a reported item) is compared with triage's. `helmraiser stats` shows, per
  project, the agreement rate, a confusion table (triage decision against owner decision) and
  the disagreements with both reasons.
- **The bar:** at least 80% agreement on owner-decided drafts, and no `queue` on a draft the
  owner dropped as `wrong`. Meeting it does not switch anything on by itself. It stood at 56%
  (45 of 80) on 2026-12-28, so it still bars automatic queueing by triage's verdict alone; the
  automatic kind above rests on its proof as well. The "owner" decisions so far were made
  by coordinator sessions, not by the owner.

### Draft states

- **`reported`** is a new task status for drafts that are worth knowing about but not worth
  running now. A reported draft leaves the pending queue: it does not count against
  `max_pending_drafts`, and it no longer appears in pending-draft lists and counts. Its file
  and ledger row stay, so scouts still treat it as a duplicate. The owner (or later, triage)
  reports a draft with a reason; `promote` returns it to `draft`.
- A reported item nobody promotes within 30 days is closed with a recorded reason.

### Limits

- **Budget per opted-in project:** at most 5 automatically queued tasks and $15 of run cost
  in a rolling 7 days. Run cost includes reworks and retries of those runs; triage and scout
  costs are reported but not counted; tasks a person queues never count. When the budget is
  spent the project is report-only until the window moves on. The weekly cost decides only
  whether another automatic task may be queued to start, not whether a running task continues.
  One run is bounded by active time, iterations and the run cost safety limit. Both weekly
  numbers are configurable.
- **One at a time.** A project gets no new automatic task while an earlier one is queued,
  running or waiting for approval, and automatic tasks run at low priority: they must not hold
  the slots of work a person asked for.
- **Pause on bad runs.** Two bad automatic runs in a rolling 7 days stop automatic queueing for
  that project until the window moves on. A run is bad when it fails (including by asking for
  more paths), is rejected, or needs a coordinator's rework; a rebase is not a rework.
- **Back-off, per lens and checked daily:** each project and lens keeps its last 10 triaged
  drafts. If fewer than 3 were worth queueing, that lens scouts that project at most once a
  day instead of every gap, and the report says so. The check runs daily: the owner reviews
  status every day, so a lens that finds something worthwhile again returns to the normal
  pace the next day. A person queueing one of its drafts, or a manual reset, restores it at
  once. A lens is never switched off by back-off.

### Lenses and scheduling

- **Four lenses, about daily (revised 2026-12-28).** Tests, documents, state and housekeeping
  run on their own, each about once a day per project: a six-hour gap between a project's
  scouts, longest-waiting lens first. Guardrails, cleanup and findings run on request: since
  2026-12-19, 8 of their 38 decided drafts were worth running, against 81 of 118 for the
  other four.
- **The tests lens is about test quality, not test count.** Coding agents write many tests, and
  some prove nothing. The lens looks for fake tests first, then duplicates; it proposes a
  missing test only for safety, privacy or loss of data.
- **Per-lens slots:** the project's pending-draft cap (six) is shared; each lens may hold at
  most two pending drafts. A backed-off lens therefore leaves its slots to the others.
- **One scout per project per gap:** the minimum gap between scouts (two hours) counts per
  project across lenses, not per lens, so turning on more lenses does not multiply scouting.
- **A daily architecture lens:** once a day per project, a lens following the
  improve-codebase-architecture method (recent hot spots, shallow modules, the deletion test)
  proposes deepening refactors with a strength rating, and drafts the strong ones (at least
  the top one). Refactors stay report-only for automatic queueing: the coordinator decides,
  and the report tracks how many of these drafts land and stay landed, to judge whether the
  lens earns its daily run.

### Staleness

A draft describes the code at the commit it was scouted on. Before triage judges a draft,
and again before a draft is queued or a reported item is promoted, Helmraiser compares the
files the draft cites and declares with that commit. If they changed, the draft is checked
again against the current code (or marked stale and dropped) rather than queued as written.
`intake --check` already refuses a draft whose must-fail-first check now passes; this covers
premises that moved without such a check.

So far Helmraiser only shows the changed files (in draft listings, promote and intake) and
gives them to triage; re-checking or dropping a stale draft before automatic queueing is part
of step 7.

### Reports

- **Data from the CLI.** `helmraiser progress <repo> --json` produces the data (the existing
  `helmraiser report` stays the cross-project morning report of runs); Helmraiser also writes a
  self-contained HTML file per project under its data directory (`reports/`). Reports are never
  committed. An owner dashboard may render the JSON for projects it already shows privately;
  projects whose names or task titles must stay on the machine get only the local file.
- **Daily per project, with a weekly roll-up.** Nothing is reported per run.
- **All work, not only the cycle.** A report covers everything that moved the project that day,
  labelled by source:
  1. Helmraiser runs: `auto`, `scout, hand-queued`, or `manual`.
  2. Other commits on the default branch that did not come from a run, as a list of titles.
  3. Plan progress: tasks closed and added in `TASKS.md`, known issues opened or fixed.
- **Contents:** a headline (drafts proposed, queued automatically, queued by hand, reported,
  dropped; runs landed; cost split by source; budget left; back-off state); landed runs (title,
  why it was worth doing, files and lines changed, assertion-count change, review rounds, cost,
  PR link); in-flight runs; reported drafts with their reason and the promote command; dropped
  drafts with their reason; triage agreement while in shadow mode. The weekly roll-up adds the
  per-project trend: drafts landed, cost, and the share of drafts worth queueing.

## Order of work

Each step lands before the next starts.

1. The `reported` status with report and promote commands, so the cap only limits drafts
   awaiting a decision. (Landed 2026-12-20.)
2. Scheduling: the minimum gap per project across lenses, two pending drafts per lens, and a
   daily turn for every due lens. (Landed 2026-12-20.)
3. Triage in shadow mode, with the staleness check, recorded decisions and agreement in
   `helmraiser stats`. (Landed 2026-12-20.)
4. `helmraiser progress --json` and the HTML report; closing reported items after 30 days.
   (Landed 2026-12-24.)
5. The tests lens on fake and duplicate tests, and triage judging by the Direction section and
   the table above. (Landed 2026-12-28.)
6. The reviewer treats a test that proves nothing as a severe finding: the cheapest place to
   stop one is before it lands. (Landed 2026-12-28.)
7. Automatic queueing behind the gates above, off by default, with the per-project opt-in,
   budget and pause. (Landed 2026-12-28.) Then failing an automatic run that asks for more paths. (Landed
   2026-12-28.)
8. Reports that mark automatic work and say what each task improved. (Landed 2026-12-28.)
9. Per-lens back-off, if the slower pace leaves a need for it.
10. The architecture lens.
11. A request to the owner dashboard's maintainers to render the report.
