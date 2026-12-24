# Improvement cycle: triage, reports and limits

Scouts propose tasks after every landing (at most one scout per project every two hours). This
design decides what happens to those drafts: which ones may run without a person, how the
owner follows what the cycle did, and how the cycle stops itself once a project has run out
of worthwhile work. It was agreed with the owner on 2026-12-20 and extended the same day with per-lens
scheduling, daily back-off, staleness checks and an architecture lens. Tasks in
[TASKS.md](../../TASKS.md) cite it.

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
- **What may run without a person:** a draft whose category is a defect that normal use
  reaches, a missing test, or docs or state that drifted from the code; size `S`; risk
  `normal`; and green on `intake --check`. Everything else is **report only**: features,
  refactors, size `M` and up, `risk: high`, anything touching sandboxing, security, locking,
  data or migrations, and hardening against cases nothing produces today.
- **Runs still stop for review.** An automatically queued run ends at awaiting approval, and a
  coordinator session reviews and lands it as today. Automatic landing may be reconsidered
  later for a project with a long record of clean automatic runs.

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
  owner dropped as `wrong`. Meeting it does not switch anything on by itself.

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
  spent the project is report-only until the window moves on. Both numbers are configuration.
- **Back-off, per lens and checked daily:** each project and lens keeps its last 10 triaged
  drafts. If fewer than 3 were worth queueing, that lens scouts that project at most once a
  day instead of every gap, and the report says so. The check runs daily: the owner reviews
  status every day, so a lens that finds something worthwhile again returns to the normal
  pace the next day. A person queueing one of its drafts, or a manual reset, restores it at
  once. A lens is never switched off by back-off.

### Lenses and scheduling

- **Every front gets a turn.** The point of several lenses is that no area falls behind:
  docs drift, untested behaviour and unhandled review findings build up if one lens takes
  all the slots. All lenses are on; the scheduler gives each due lens of a project a turn
  at least once a day, then prefers lenses with the fewest pending drafts and the best
  recent yield.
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
of step 5.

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
5. Automatic queueing behind the gates above, with the per-project opt-in, budget and
   per-lens back-off.
6. The architecture lens.
7. A request to the owner dashboard's maintainers to render the report.
