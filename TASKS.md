# Helmraiser — Tasks
<!-- state-files: 1 -->
Next free ID: T-79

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

### T-73 Point the tests lens at tests that prove nothing
- Status: doing
- Updated: 2026-12-28
- Summary: The test check looks for fake and duplicate tests instead of missing ones, and draft triage judges against each project's written direction.

**Evidence:** of seven tests-lens drafts decided since 2026-12-21, five asked for a missing test
and none was run. Its landed drafts added 425 lines and removed 61. Triage still queues "a
missing test" ([design](docs/design/improvement-cycle.md), "Lenses and scheduling").
Queued as `tests-lens-fake-tests-first`.

**Acceptance:** the lens proposes fake tests first, then duplicates, and a missing test only for
safety, privacy or loss of data; triage applies the design's table and the Direction section.

### T-74 Make a test that proves nothing a severe review finding
- Status: doing
- Updated: 2026-12-28
- Summary: The reviewer stops new tests that would still pass if the feature they name were broken.

**Evidence:** no review instruction mentions test quality, and the severity rule makes a fake test
"minor", which passes. In 30 days, runs changed about 103,000 lines of tests and 63,000 of code.
This changes a review prompt before T-14's held-out set grows, on the owner's decision of
2026-12-28, so the rule stays narrow. Queued as `review-fake-tests-severe`, after T-73.

**Acceptance:** the rule names when a test finding is severe and requires the reviewer to name the
break; before it lands, a review replay on the clean cases shows no rise in wrong severe findings.

### T-75 Queue proved test drafts automatically
- Status: next
- Updated: 2026-12-28
- Summary: Small, proved fixes to fake tests start by themselves, within weekly limits; a review still comes before anything lands.

**Evidence:** the owner agreed the rules on 2026-12-28
([design](docs/design/improvement-cycle.md), "Scope" and "Limits"). Nothing queues a draft today.
Starts after T-73.

**Acceptance:** off by default and enabled per project; documents have their own switch, also off; a draft that misses any gate stays a draft
with the reason shown; automatic queueing never counts as an owner decision.

### T-76 Fail an automatic run that asks for more paths
- Status: next
- Updated: 2026-12-28

**Evidence:** a scope request parks the run and keeps its slot until someone answers. Starts after
T-75.

**Acceptance:** an automatically queued run that requests paths ends as failed with that reason and
counts as a bad run; other runs park as today.

### T-77 Show automatic work and what it improved in the reports
- Status: next
- Updated: 2026-12-28
- Summary: Progress pages mark work that started by itself and say what each task improved.

**Evidence:** pages know only "scout" and "manual", and list waiting drafts as needing the owner,
although coordinator sessions decide them. Starts after T-75.

**Acceptance:** landed runs, counts and cost show automatic work apart; an automatic test task
names the break it now catches; a pause or a spent budget shows on the page; waiting drafts are
no longer listed as needing the owner.

### T-78 Make the progress test tell triage's counts apart
- Status: doing
- Updated: 2026-12-28

**Evidence:** the fixture in `test_progress_triage_agreement_is_all_time_and_aggregate_only` gives
"agreed" and "queue on wrong" the same count, so swapping them passes. Queued as
`test-progress-distinguish-triage-counts`.

**Acceptance:** the counts differ in the fixture, and the test fails when they are swapped.
