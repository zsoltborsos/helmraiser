# Helmraiser — Tasks
<!-- state-files: 1 -->
Next free ID: T-83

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

## Cost and review fixes

### T-80 Make the cost budget an estimate, with a safety limit
- Status: doing
- Updated: 2026-12-29
- Summary: A run no longer stops when it costs more than estimated; only a high safety limit stops it.

**Evidence:** of 75 abandoned review-fix rounds, 54 stopped on `budget:cost`, all with run time
left ([KI-10](docs/known-issues.md)). Over 45 days, half of 697 runs used about a quarter of
their budget or less, 51 went over it, and the dearest cost $21.38.

**Acceptance:** going over `budget.max_cost_usd` stops nothing. A run stops at the global
`run_cost_ceiling_usd` (default $50, counted since a session last handed the run on), keeps its
work, and `retry` continues it. The time and iteration limits are unchanged.

### T-81 Compare estimated and actual run cost
- Status: next
- Updated: 2026-12-29
- Summary: Statistics show how good the cost estimates are, so that they can be improved.

**Evidence:** 304 of 697 runs had the flat $3 that intake proposes for a small task (T-80).

**Acceptance:** each run records its first estimate; `show` and a landed run in the progress
reports give both figures; `stats` compares them by task size and by who wrote the task.

### T-82 Keep and show a discarded review fix
- Status: next
- Updated: 2026-12-29
- Summary: When an automatic fix for review findings is thrown away, the reviewing session sees that, why, and where the fix is.

**Evidence:** [KI-10](docs/known-issues.md).

**Acceptance:** an abandoned round's work, committed or not, is kept under a ref that outlives the
worktree; `show`, the summary and `wait --json` name the round, the reason, the failing step and
the ref; a fix round that never starts is recorded too.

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
