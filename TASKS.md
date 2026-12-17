# Helmraiser — Tasks
<!-- state-files: 1 -->
Next free ID: T-30

Only current, evidence-backed work. Delete a task in the commit that finishes it;
[CURRENT_STATE.md](CURRENT_STATE.md) and git record what landed, and bugs are in
[docs/known-issues.md](docs/known-issues.md). Runnable work goes through the Helmraiser queue
(`.helmraiser/tasks/`, not tracked); this file says why it exists and what comes next.
Designs and measurements behind these tasks are in [docs/design/](docs/design/).

## Release

### T-1 Set the GitHub social preview
- Status: next
- Updated: 2026-12-16
- Summary: The repository's link preview image still has to be uploaded by hand.

**Evidence:** the image exists at `docs/brand/helmraiser-social.png`; GitHub sets it only in
the repository's Settings, with no API.

**Acceptance:** a link to the repository shows that image.

### T-2 A paid end-to-end run of the README quick start
- Status: next
- Updated: 2026-12-16
- Summary: Optional: follow the README's first-run guide all the way, including the part that calls a model.

**Evidence:** a clean-machine install passes the quick start up to the paid run, without
models configured.

**Acceptance:** on a clean machine with models configured, the quick start's task runs, is
reviewed and lands as the README says.

## Models and routing

### T-3 Turn on the implementer pool
- Status: waiting
- Updated: 2026-12-16
- Summary: Cheaper models can now take small coding tasks; the owner decides when to switch it on.

**Evidence:** the pool, its small-tasks-only rule, the reviewer-quota wait and the per-pool
report all landed by 2026-12-15 ([design](docs/design/implementer-pool.md)). It is off by
default.

**Acceptance:** the pool is enabled on the owner's word (queueing sessions already set
`risk`); after a period of use, Codex cost and time per landed task are compared with
before. Later, and not part of this task: let a Codex implementer or an escalation wait out
a provider hold too.

### T-4 Leftover review findings as a routine check
- Status: next
- Updated: 2026-12-16
- Summary: Findings the reviewer raised on landed work are never followed up; a cheap routine check should turn real ones into drafts.

**Evidence:** in 14 days, 71 of 154 landed runs still listed 115 findings in their last
review, which nothing tracks. The routine-checks trial and the scout fallback model are in
[the pool design](docs/design/implementer-pool.md).

**Acceptance:** a routine check on an OpenCode Go model, with a fallback model while Go is
held or out of headroom, reports only findings that are still open in the code and not
recorded anywhere, as drafts.

### T-5 Decide the remote host's slot count
- Status: waiting
- Updated: 2026-12-16
- Summary: Review how loaded the remote test machine gets, then keep or change how many batches it runs at once.

**Evidence:** several heavy batches at once made timing-sensitive tests fail on the host
(such as `test_retry_uses_remaining_timeout`, KI-11). Its load is reviewed on 2026-12-20
([remote hosts](docs/design/remote-hosts.md)).

**Acceptance:** the host's slot count is kept or changed, with the reason recorded in
CURRENT_STATE.md.

### T-6 Decide the live implement effort
- Status: waiting
- Updated: 2026-12-16

**Evidence:** the effort replay gave `sol:high` 18 judged wins to `sol:medium` 12
(p = 0.36), for about 5% more cost and 20 more minutes per run
([experiments](docs/design/experiments.md)). Live implement stays `:high` until the owner
decides.

**Acceptance:** the owner's decision is in the implement profile and in CURRENT_STATE.md.

### T-7 Decide how to roll out RPC implement sessions
- Status: next
- Updated: 2026-12-16
- Summary: Choose whether coding sessions switch to pi's interactive mode, which later allows steering a running session.

**Evidence:** `pi_rpc_implement` is off by default. One dogfood run matched json mode in
events, per-message usage, iteration cost and `agent_settled`; RPC mode emits no `session`
header event, which nothing reads. Not yet seen: EOF mid-run, other providers.

**Acceptance:** the flag is either on for all projects or a per-project setting exists, after
a comparison of RPC on against off (a candidate for the next live experiment).

## Landing and review

### T-8 Measure `land` integration on a large monorepo
- Status: waiting
- Updated: 2026-12-16

**Evidence:** `land` integrates a moved base since 2026-12-12. Before that, a monorepo with
many parallel PR runs needed a rebase rework for most of its landings.

**Acceptance:** `rework --rebase` rounds and approval-to-landed time are compared with the
week from 2026-12-07, then one of these is decided: batching several approved PRs into one CI run, skipping
CI for docs-only base moves, or path leases at dispatch.

### T-9 Decide whether an unclosed final verdict fence should parse
- Status: next
- Updated: 2026-12-16

**Evidence:** one reviewer ended its review with a valid `json` block but no closing fence,
so `parse_verdict` (`loop/review.py`) recorded `uncertain` (`parsed=false`) for a pass.
`test_only_line_delimited_fences_complete_a_block` requires that strictness today.

**Acceptance:** either a final unclosed block whose JSON parses is accepted, with a test, or
the strict rule stays and the reason is written beside that test.

### T-10 Decide on redacting verify output sent to models
- Status: next
- Updated: 2026-12-16
- Private: yes
- Summary: Test output shown to the coding and review models may contain configuration secrets such as database addresses.

**Evidence:** verify and evidence tails reach the implementer (`feedback_prompt` in
`loop/prompts.py`, the iteration history) and the reviewer (`loop/review.py`) verbatim.
Service-provided variables such as database URLs reach those models only through these tails.
`loop/redact.py` already redacts the scout's intake retry feedback.

**Acceptance:** a decision, and if yes, implementer and reviewer prompts carry redacted tails
with tests.

## Runs and the widget

### T-11 Steer live runs (`steer-live-runs`)
- Status: next
- Updated: 2026-12-16
- Summary: Let the owner send a running coding session a short message without stopping it.

**Evidence:** implement sessions can run over `pi --mode rpc` (T-7), but Helmraiser sends no
steer or follow-up commands.

**Acceptance:** `helmraiser steer <run> "<text>"` writes a ledger row; the run's own
`work --once` child polls it and sends pi a `steer` command. Owner messages are advisory,
never widen `paths:`, and count against the normal cost and time budget. Design decisions: a
ledger inbox rather than a socket; refuse runs whose session predates RPC; abort stays
lease-based SIGTERM; under srt, pi exits 0 on SIGTERM, so the `state.db` abort rescue still
applies. In-run approval dialogs (`ask-owner-dialogs`) are worth building only if steered
runs show approvals being missed; they would need a pi `tool_call` extension, which reverses
today's `--no-extensions`.

### T-12 Exercise the widget actions on real runs
- Status: next
- Updated: 2026-12-16

**Evidence:** Reject, plan approval, Drop and the report terminal have not been used from the
Omarchy panel on real runs.

**Acceptance:** each action has been used once on a real run and worked, or its failure is a
known issue.

## Runtime review follow-ups

From the December runtime review: findings and decisions are in
[docs/design/runtime-review.md](docs/design/runtime-review.md).

### T-17 Stats that show what happened
- Status: next
- Updated: 2026-12-17
- Summary: `stats` counts rejected experiment arms as failures and shows only totals; it should break review, cost, reworks and host use down.

**Evidence:** 62 of 76 "failed" runs in 30 days were rejected pair arms; the review loop's
growth was only visible from hand-written ledger queries.

**Acceptance:** the breakdowns listed under "Stats" in the design, in `--json` and text.

### T-18 Rework tripwire
- Status: next
- Updated: 2026-12-17
- Summary: After a second rework, Helmraiser suggests rethinking the task instead of reworking again.

**Evidence:** cost climbed most on tasks reworked three or more times, often because the
task was wrong.

**Acceptance:** after a run's second coordinator rework, its next step says to rethink or
rewrite the task, and `stats` counts such runs.

### T-20 Recover a failed worktree drop on a host
- Status: next
- Updated: 2026-12-17

**Evidence:** [KI-20](docs/known-issues.md).

**Acceptance:** a failed drop records git's error, tries unlocking and a harder removal, and
stops retrying after a bounded number of attempts with a recorded event.

### T-21 Opt projects into remote verify and evidence separately
- Status: next
- Updated: 2026-12-17

**Evidence:** short evidence steps take about 5 s on the host and under 1 s locally.

**Acceptance:** `remote_projects` can enable verify and evidence separately; today's
setting keeps meaning both.

### T-22 Run checks and rebase verify on a host
- Status: next
- Updated: 2026-12-17
- Summary: Use the remote host for intake checks, preflight and mechanical-rebase verify too.

**Evidence:** the host was idle most of the time while these ran locally.

**Acceptance:** `intake --check`, `preflight` and mechanical-rebase verify run on an
opted-in host with the same local fallback as a run's batches.

### T-28 Run preflight checks in parallel across projects
- Status: next
- Updated: 2026-12-17
- Summary: Intake checks wait on one lock for the whole machine, so on a busy day queueing in one project waits an hour behind another project's checks.

**Evidence:** on 2026-12-17 five checks from two projects queued behind one full-suite
check; one waited over an hour while machine load stayed near 2 on 8 cores. `intake --check`
prints no wait notice, so it looks hung.

**Acceptance:** checks take a per-project lock plus a machine-wide cap (default 2,
configurable) that the worker still counts as slots; `intake --check` reports a wait with the
holder's project, task and start time (text and `--json`), and `--no-wait` fails fast with
that notice.

### T-29 Require a reason to approve over severe findings
- Status: next
- Updated: 2026-12-17
- Summary: Approving a run whose last review still lists a severe finding needs a written reason, kept in the ledger and counted by `stats`.

**Evidence:** in the severity replay, nearly all severe findings were real, and five real defects
were approved over them with no recorded reason. Changing the reviewer's wording lowered its
recall instead (see [docs/design/review-replay.md](docs/design/review-replay.md)).

**Acceptance:** `approve`, `land` and `pick` refuse a run whose last review has a severe finding
unless `--note` is given; the note is stored with the approval, shown by `show`, and `stats`
counts approvals over severe findings, with and without a note.

### T-23 Add related tests above the cap
- Status: next
- Updated: 2026-12-17

**Evidence:** in 23 of the 24 runs whose requested tests detection would have found, it
found more than 20 candidates and so added none.

**Acceptance:** above the cap intake adds the 20 most relevant tests, direct importers
first, and warns that it cut the list.

### T-24 Files that change together
- Status: next
- Updated: 2026-12-17

**Evidence:** hash-pin and citation-pin files make up about a quarter of scope requests.

**Acceptance:** a project can declare co-change rules that intake applies to a task's
paths; rules marked warn-only only warn.

### T-25 Idle-time maintenance scouts
- Status: next
- Updated: 2026-12-17
- Summary: Run maintenance scouts on a project when nothing has happened on it for hours.

**Evidence:** scout-drafted tasks pass first review 89% of the time against 66%; projects
sit idle for long stretches.

**Acceptance:** the idle rule, caps and switch under "Idle-time maintenance" in the design,
with a notification for each project's first three idle scouts.

### T-26 Cleanup and housekeeping lenses
- Status: next
- Updated: 2026-12-17

**Evidence:** code cleanup and state-file upkeep are not covered by any lens.

**Acceptance:** lenses `cleanup` and `housekeeping` as in the design; housekeeping drafts
carry the state files in scope and a format check.

### T-27 Maintenance stats and draft drop reasons
- Status: next
- Updated: 2026-12-17

**Evidence:** the idle-maintenance trial needs per-lens results to decide whether to widen.

**Acceptance:** the per-lens and per-project figures under "Stats" of idle-time maintenance
in the design, and `drafts drop --reason`.

## Experiments and evaluation

### T-14 Evaluation pack
- Status: next
- Updated: 2026-12-16
- Summary: A fixed set of past tasks with hidden checks, rerun to compare setups one change at a time.

**Evidence:** the review replay exists (`helmraiser eval review|report`) and its results are
in [docs/design/review-replay.md](docs/design/review-replay.md): the reviewer model moves
recall more than any prompt, and Standards cases stay the weak spot.

**Acceptance:** the held-out set grows (Standards cases above all) before further review
prompts are tested; then an implement-stage pass, starting with `pi_rpc_implement` on
against off (T-7).

### T-15 Let an experiment pause at the quota brake
- Status: next
- Updated: 2026-12-16

**Evidence:** at the brake a task runs unpaired; in an eval data dir that run counts for
nothing (seen 2026-12-01).

**Acceptance:** an experiment can choose to pause its tasks at the brake instead of running
them unpaired, with a test.

## Scouts

### T-16 More scout lenses and a package-health check
- Status: next
- Updated: 2026-12-16

**Evidence:** the scout's lenses cover tests, guardrails, state and docs; verification
practice, architecture and dependency health are not looked at.

**Acceptance:** lenses `verification` (optional generic web research for current best
practices) and `architecture` (with an import-graph summary as scout input), and a scheduled
package-health check outside the scout.
