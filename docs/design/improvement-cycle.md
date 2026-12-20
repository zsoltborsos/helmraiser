# Improvement cycle: triage, reports and limits

Scouts propose tasks after every landing (at most once an hour per project and lens). This
design decides what happens to those drafts: which ones may run without a person, how the
owner follows what the cycle did, and how the cycle stops itself once a project has run out
of worthwhile work. It was agreed with the owner on 2026-12-20. Tasks in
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
- **Back-off:** each project keeps its last 10 triaged drafts. If fewer than 3 were worth
  queueing, its automatic scouting drops to weekly and the report says the project is running
  out of easy improvements. A person queueing a draft, or a manual reset, restores the normal
  pace. The pending cap and the minimum gap between scouts stay as they are.

### Reports

- **Data from the CLI.** `helmraiser report --json` produces the data; Helmraiser also writes a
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
   awaiting a decision.
2. Triage in shadow mode, with recorded decisions and agreement in `helmraiser stats`.
3. `helmraiser report --json` and the HTML report; closing reported items after 30 days.
4. Automatic queueing behind the gates above, with the per-project opt-in, budget and back-off.
5. A request to the owner dashboard's maintainers to render the report.
