# Helmraiser — Tasks

Only current, evidence-backed work. Delete an item in the commit that finishes it;
[CURRENT_STATE.md](CURRENT_STATE.md) and git record what landed. Runnable work goes
through the Helmraiser queue (`.helmraiser/tasks/`, not tracked); this file says why it exists
and what comes next.

## Release

1. **Set the GitHub social preview** (Settings; there is no API) to
   `docs/brand/helmraiser-social.png`.
2. **Optional: a paid end-to-end run of the README quick start.** A clean-machine
   install passes it up to the paid run, without models configured.

## Live experiments (agreed 2026-11-25, building)

While an experiment is active, every queued task runs as a **pair**: two runs of the same
task, one per **arm**, each with the whole pipeline. A coordinator's blind judge picks the
better one, which lands; the other is rejected. Every task gets a best-of-two, and the
picks measure the setups. Arm A is the **control** (today's setup). Owner decisions from
the grilling session:

- **Definition.** One active experiment, written in `~/.helmraiser/config.json`: name, two
  arms, end condition (N decided pairs, default 30, and/or an end date), quota brake
  (default 85% codex weekly usage), optional `exclude_projects`. `experiment start` copies
  it into the ledger (arms frozen); `experiment stop` ends it. Ending reverts to arm A and
  never adopts a winner by itself.
- **Arms** override a closed list only: `models` (per stage, with thinking), `skills`
  (`default` = `~/.local/share/helmraiser/skills/`, a named set in
  `~/.local/share/helmraiser/skill-sets/<name>/<stage>/`, `none` = project skills only,
  `discover` = pi discovery) and `pi_rpc_implement`. The arm wins over the task file for
  the factor under test; the task's override is recorded. `experiment start` refuses arms
  that break the closed list or the reviewer-must-differ rule. Review, verify and evidence
  stay identical unless the review profile is the factor.
- **Forking.** At queue time, unless the task sets `experiment: false`, is plan-approval
  first, or its project is excluded. Above the quota brake, tasks run single-arm on arm A
  (**unpaired**, outside the comparison). Both arms start together, count as one
  `max_runs_per_project` slot (each counts against `max_parallel_runs`), get separate
  worktrees, and ignore each other in path-overlap checks. Each arm has the task's full
  budget.
- **Blind.** X/Y assigned at random per task; models, skills, arm names hidden in `show`,
  `status`, `log` and the widget until the pick; branch, worktree and session names carry
  no arm. Diffs, verify/evidence, Helmraiser's review, cost, time and iterations are
  shown. `--reveal` exists for debugging and marks the pair unblinded.
- **The task is the unit.** `wait <task>` returns when the pair is ready; `show <task>`
  shows X and Y side by side; `diff <task> X|Y`; abort, drop and retry act on both arms.
  `approve` is refused for pairs.
- **Picking.** `helmraiser pick-packet <task>` writes one file: the brief, both diffs,
  verify/evidence results, review verdicts and findings, cost, time, iterations — no
  models, skills, arms, run IDs or paths. The coordinator gives only that file to a fresh
  judge sub-agent (`oracle`, fixed prompt in the helmraiser-tasks skill), then runs
  `pick <task> X|Y|tie --reason "…" --judge "<harness/agent (model, effort)>"`. Pick
  approves the winner (normal merge or PR delivery), rejects the loser keeping its
  branch, and reveals the setups. Judge on the delivered result; rework only the winner
  afterwards (counted against it). Ties land the cheaper arm, then fewer iterations.
  Picks stay a coordinator action: Helmraiser never asks Claude to judge, and any pi judge
  is advisory, logged only for agreement.
- **Failure.** Only one arm reaches approval: it is picked automatically, a decided win
  **by failure**. Both fail: `retry` retries both.
- **Ledger.** Schema 12: `experiments` (name, frozen arms, end condition, brake, status,
  times) and `pairs` (task, X and Y runs and arms, pick, reason, judge, picked at, how
  decided: judged / by failure / tie), with one automatic 11→12 upgrade after a backup.
- **Report.** `experiment report [<name>] [--json]`: judged win/tie/loss, wins by
  failure, median cost/time/iterations, review verdicts and post-pick rework per arm, a
  sign-test p-value on judged pairs, the reasons.
- **First experiment: ended.** `hub-skills-vs-none` (2026-11-25 to 2026-11-29, 30 pairs):
  A `default` (hub skills) 16 judged wins, B `none` 11, 2 ties, sign test p = 0.44. The
  owner kept skills on (the config default).
- **Second experiment: ended.** `impl-sol-vs-astra-medium` (2026-11-29 to 2026-11-30,
  32 pairs): A (`gpt-6.2-sol:medium` implements, `gpt-6.2-astra:xhigh` reviews) 19 judged
  wins plus 1 by failure, B (the reverse) 12; sign test p = 0.28 on 31 judged pairs. Median
  cost per run A $2.22 vs B $3.37; median time A 57 min vs B 40 min; post-pick reworks 5
  each. With the reviewer replay (astra:xhigh 71% vs sol:xhigh 54% of known defects), the
  owner set Sol as the workhorse (implement, plan, intake, scout at `:high`) and Astra for
  judgment (review `:xhigh`, fallback, judge).
- **Third experiment: ended (replay).** `impl-sol-effort-replay` (2026-12-01 to 2026-12-02,
  32 pairs): the second experiment's tasks queued again with `eval implement` in
  `~/.helmraiser/eval/implement-effort-1/data`, each at its recorded base commit, picked
  blind with `pick --no-deliver`. A (`gpt-6.2-sol:medium` implements) 12 judged wins, B
  (`gpt-6.2-sol:high`) 18 plus 1 by failure (a quota artifact), 1 tie; sign test p = 0.36
  on 30. Median cost per run A $2.46 vs B $2.58; median time A 36 min vs B 57 min; review
  verdicts alike (pass 23 each). Incidents and per-pair notes in that dir's NOTES.md.
  Live implement stays `:high` until the owner decides.

Slices, in order (1, 3 and 4 interactive; 2, 5 and 6 may run as Helmraiser tasks):

1. Done (b72bc5c, 98b1779): ledger schema 12; the live ledger is upgraded.
2. Done (PR #37, #38): `experiment start|stop|status` with arm validation; an arm
   applied to a run (`GovernedRun(arm=RunArm)`, the `experiment_arm` event).
3. Done (163454b): a task forks into a pair when a worker claims it (one task row, two
   runs; Y from X's base commit), pair slot, sibling exemption, brake, exclusions,
   `experiment: false`. Known gaps are in CURRENT_STATE.md.
4. Done (4abdcb3, a0f1299): pick, auto-pick, retry/abort on pairs, end conditions; blind
   `show`/`log`/`wait`/`status`/`attach` with `--reveal`, `wait`/`show`/`diff` by task,
   `pick-packet`, `rework` refused before the pick.
5. Done (PR #39): `experiment report [<name>] [--json]` with the sign test. Its docs go
   in slice 6.
6. Done (611b2ae, a0b97f1, this commit): GLOSSARY, the helmraiser-tasks "Picking a pair"
   section with the judge prompt, the widget's "pair awaiting pick" label, AGENTS.md.

## Scout follow-ups

- Lenses `verification` (optional generic web research for current best practices),
  and `architecture` (with an import-graph summary as scout input).
- A scheduled package-health check outside the scout.


## Batch jobs (agreed 2026-12-10, after the admission tasks)

Requested by another project's eval session for LLM-judge and labelling
passes on the subscriptions: a few hundred calls now, about 1,300 per full eval pass.
Owner decisions from the grilling session:

- A **batch job** (GLOSSARY.md) sits in the same queue as tasks, the worker picks it up and
  admission (`decide`) admits it; it takes one worker slot. Lifecycle: queued, running,
  paused, done, failed, cancelled.
- One exact `provider/id:thinking`, no profiles, no temperature. Each result records the
  requested model, the provider's resolved model (`responseModel`) and the thinking level.
- One `pi --mode json --no-session --no-tools` call per item, never a shared session. The
  item's `system` replaces pi's system prompt (`--system-prompt`), else `--system-file`.
  No srt: no tools, no context files, an empty temp cwd, as the judge calls run.
- Files under `<data dir>/batches/<job>/`: `items.jsonl` (snapshot taken at submit),
  `results.jsonl`; optional `--out` copy at the end. Resume skips done item ids.
- `--expect json`: one retry with a fixed note (`parse_retries`), then `parse_error` with
  both raw texts.
- Pacing: fixed concurrency (default 2, config cap 4); a short 429 or "overloaded" makes the
  slot wait the retry window (else 60 s). A usage-limit error sets the provider hold and
  pauses the job. Record latency, retries and 429s per item; add per-minute limits only if
  the data shows throttling.
- Limits: the same `subscriptions.<provider>.stop_at` as coding runs (Codex stays warn-only
  at 0.8, by owner decision), plus per-job `--max-calls` and `--max-cost`. At submit, an
  estimate (items x input chars/4 + expected output); OpenCode Go refuses a job that would
  cross `stop_at` unless `--force`; Codex only informs. Status shows estimate against actual.
- Per-item tokens and estimated cost in the ledger, counted in the caps spend totals.
- CLI: `batch submit|status|pause|resume|cancel|results`, all `--json`; `wait`, `status` and
  the widget cover batch jobs.
- Tasks, in order: `batch-job-ledger`, `batch-job-pi-options`, `batch-job-submit`,
  `batch-job-executor` (`batch run <job>`, runnable by hand), `batch-job-pacing`,
  `batch-job-scheduling` (worker, admission, auto-resume) and `batch-job-status`
  (`status.json` `batches`, status lines, `wait <job>`): all landed by 2026-12-12.

Known gap (found reviewing `admission-readers`, already on main): `ledger.held_tasks` runs before admission's per-task error handling, and dependency checks parse each queued snapshot. A malformed snapshot (for example a YAML `.inf` verify timeout, which raises `OverflowError`) makes `status`, `next` and status.json writes fail instead of reporting that one task.

Known gaps (found reviewing `rework-rebase-mechanical`, landed 2026-12-11; none new to it): (1) a worker-run rebase or merge, mechanical or not, overwrites an ignored file in the worktree when the moved base starts tracking that path; (2) the implement loop has no clean-tree gate, so in a repo with `status.showUntrackedFiles=no` an untracked file the implementer leaves behind can pass verify without being in the reviewed commit (the mechanical path checks with `--untracked-files=normal`, but its fallback to implement does not); (3) if service startup fails after a mechanical rebase, the ledger keeps the old base and the rework request is spent: recover with `retry --adopt-base`.

Known gap (found reviewing `batch-job-scheduling`, landed 2026-12-11): `Supervisor._finish_batch` unlinks the child's output before settling it, so an `OSError` there (the `worker-children` directory replaced or unwritable while the child runs) ends the worker without settling the job; make that cleanup best-effort as `_start_batch` now does.

Known gap found on the way: scout spend is stored on `scouts` rows but not counted in the
caps spend totals (`loop/spend.py` reads runs and iterations only).

## Remote hosts (agreed 2026-12-13, landed and accepted on Helmraiser)

A **host** (GLOSSARY.md, task 3) is a machine that runs steps for Helmraiser; "worker"
stays the queue process. Owner decisions from the grilling session:

- v1 moves a governed run's **setup, services, verify and evidence** to a remote host.
  The ledger, primary checkout, git operations, pi sessions, review, delivery and every
  approval stay on the local machine. Agent sessions stay local; so do `intake --check`,
  `preflight`, scouts, batch jobs and mechanical-rebase verify.
- The local machine drives the host over SSH only; the host runs the **same Helmraiser
  commit** (pushed, venv built once per commit) as `helmraiser host-exec`, JSON on stdin,
  JSON lines out, `"protocol": 1`. One SSH call per batch; evidence and logs come back as
  a tar; the host kills the batch and its services when the connection closes.
- Hosts and per-project opt-in live in the local `config.json` only (`hosts`,
  `remote_projects`); projects are off by default. No credentials on hosts: a run whose
  env references anything but literals and `HELMRAISER_*` stays local, as do runs not
  under process isolation or with `sandbox: host` steps.
- A run binds to one host (free slot, ledger `runs.host`); per batch the head and base are
  pushed to the host's bare mirror and its worktree checks out the commit. Setup runs
  locally as today and once per run on the host; services start and stop per batch on the
  host. Files steps write into the host worktree are not brought back.
- A missing or dropped host never fails a run: the batch reruns locally and a
  `host_fallback` event says why. A real step failure on the host is a normal failure.
- The host account has no sudo. Rollout: Helmraiser first, then a large monorepo; done when a real task's batches ran remotely and a mid-run fallback was shown.

All four tasks landed 2026-12-13 (`hosts-registry-and-check`, `host-exec-runs-step-batches`,
`remote-step-batches-client`, `remote-steps-in-runner`). Deviation proposed to the owner
2026-12-13, confirmed by the owner the same day: a run does not bind to one host and the ledger gains no
`runs.host`. Each batch takes the first opted-in host with a free slot (lock files under
`<data dir>/hosts/<name>/`), and its `host_batch` event names the host.
Accepted 2026-12-13 on Helmraiser: `share-remote-host-resolution` ran verify and evidence on
another machine (full suite 6.5 min there, 9.7 min locally); `show-host-log-prefix-json` ran verify
there, and its evidence fell back to local when the batch's SSH connection was dropped on
purpose. The host-only stall of `test_concurrent_code_syncs` was the test hook's `mkdir`
claim, which uutils coreutils does not make atomic; the hook now claims with `set -C`.
Accepted on a large monorepo the same day: two of its tasks ran verify and evidence on the host
(Poetry setup 13 s, services 3 s).
Remaining: on 2026-12-20 review that machine's load log, then keep or change its 4 slots.

## Next

- **Implementer pool on OpenCode Go** (agreed 2026-12-14). Use the monthly Go allowance instead of
  letting it expire, and keep working when one subscription runs out. Codex Astra always reviews.
  High-risk and unassessed tasks stay on Codex; other tasks go to a weighted pool of Go models,
  with one in four on Sol as a control group. Sol makes the review fixes.
  Landed 2026-12-14: `risk` and `risk_reason` on tasks, proposed by intake (`task-risk-flag`); the pool itself,
  off by default (`implement-model-pool`); review findings and rework notes on pool runs go to Sol
  (`pool-review-fixes-by-fallback`). Landed 2026-12-15: pool runs wait at review for the
  reviewer's quota instead of failing, and pool tasks start while only the reviewer is held
  (`hold-finished-runs-for-reviewer`); `report --models --by pool` shows results per implement
  model, size, risk and control group (`report-implementers-by-size-and-risk`).

  Decided 2026-12-15 from a blind replay: pool models matched the implement profile on small tasks
  but not on medium or large ones, so the pool takes small tasks only; and an owner command holds a
  subscription by hand. Landed 2026-12-15: `pool-sizes` (pool `sizes`, default small only) and
  `manual-provider-hold` (`caps hold` / `caps release`).

  Then: set `risk` in the helmraiser-tasks skill, enable the pool on the owner's word, and judge it
  on Codex cost and time per landed task. Later: let a Codex implementer or an escalation wait out a
  quota hold too. No second review by a Go model: in the reviewer replay
  (`~/.helmraiser/eval/go-reviewers-1/NOTES.md`) five Go setups added one real, minor finding to
  what Codex reported on 22 changes.
- **Routine checks on OpenCode Go** (trial started 2026-12-14, `~/.helmraiser/eval/go-routine-1/NOTES.md`).
  A script finds the items, a Go model checks each against the code, and only confirmed ones become drafts.
  First candidate: findings still listed in the last review of landed runs (115 from 71 of 154 runs in 14
  days), which nothing tracks. Next: package security alerts. Failed CI is too rare to be worth a check.
  Decided 2026-12-15: scouts move to a Go model, with a fallback model while Go is held or out of
  headroom (landed 2026-12-15: `scout-fallback-model`, `routing.scout.fallback`); after that, the leftover-findings check as a routine job on
  Go with a fallback, reporting only open, unrecorded findings.
- **Decide the second machine's slot count** with the load review on 20 December. Three heavy batches at once made timing-sensitive tests fail there (such as `test_retry_uses_remaining_timeout`).
- **Measure `land` integration on the large monorepo** (landed 2026-12-12, `land-integrates-moved-base`). Compare `rework --rebase` rounds and approval-to-landed time with the week from 2026-12-07 (22 rounds for 33 tasks), then decide on batching several approved PRs into one CI run, skipping CI for docs-only base moves, or path leases at dispatch.
- **Done 2026-11-30: review model decided.** Replay (`~/.helmraiser/eval/experiment-replay-1/NOTES.md`):
  on the 32 experiment runs `astra:xhigh` found 71% of 26 confirmed defects, `sol:xhigh`
  54%, at 3.6x the cost. Live review is now `gpt-6.2-astra:xhigh` (Sol implements).
- **Owner decision: implement effort.** The effort replay (see Live experiments) gave
  `sol:high` 18 judged wins to `sol:medium` 12 (p = 0.36), about 5% more cost and 20 more
  minutes per run. Live implement stays `:high` until the owner decides.
- **A provider failure in one pair arm decides the pair** (effort replay, 2026-12-01). An arm
  that fails on the provider (Codex usage limit, "servers overloaded") makes the other arm a
  failure win, and a picked pair cannot be retried. The workaround was to abort the live
  survivor and `retry` the task. Treat `quota:` and provider-error failures as retryable for
  pairs: hold the pair unpicked and re-arm the failed run when the hold lifts.
- **The quota brake wastes replay tasks.** At the brake a task runs unpaired; in an eval data
  dir that run counts for nothing (seen 2026-12-01). Let an
  experiment choose to pause instead of running unpaired.
- **Missing `srt` failed every run within a second** (2026-12-01, after a mise Node upgrade).
  New claims were refused ("isolation process unavailable"), but runs already claimed failed
  at start and the queue kept cycling. Pause the queue with a clear hold when isolation is
  unavailable, and check `srt` in `helmraiser doctor`.
- **Done 2026-12-02: a timed-out shell step no longer orphans srt's socat bridge.** Setup,
  verify and evidence steps lead their own process group; a timeout or an interrupt sends
  it SIGTERM, then SIGKILL (`loop/shell.py`). Before, only srt was killed and its host-side
  `socat UNIX-LISTEN` stayed until reboot.
- **Small CLI gaps met in the replay.** `abort` has no `--data-dir` (worked around with
  `HELMRAISER_DATA_DIR`); `clean` left the worktrees of fresh failed/aborted eval runs.
- **Done 2026-11-30: findings of an "uncertain" review now go back to the implementer.**
  23 of the 26 defects above were in the live review's findings and still landed or reached
  the pick. Over 14 days, 19 of 24 uncertain verdicts were forced (evidence failed or not
  assessed) and 11 carried findings that no round ever saw, including a severe
  double-charge defect (run 4364c16b). `pick` now holds a winner whose last review still
  names severe findings.
- **The conventions prompt does not help the new reviewer** (replay 2026-11-30,
  `heldout/out-model-sol-xhigh-v7`). `v7-conventions` on `sol:xhigh` ties `v1` on the cases
  it was not written from (20/36 each), with 3.5x the clean-case findings and 1.7x the cost;
  its gain is only on the four Leeboard-retro cases it was written from. Grow the held-out
  Standards cases before testing another Standards prompt.
- **PR-delivery siblings rebase in turn** (Leeboard, 2026-11-30). Landing one `delivery: pr`
  run moves main, so every other run of that repo awaiting landing needs
  `rework --rebase`. One such rework ran `git merge main` despite the prompt's "no git
  merge", and approval did not flatten it: merge commit 3fc2f84 is in Leeboard's main.
  Enforce the rebase (refuse a merge commit in a rebase rework) or let `land` rebase a
  clean branch itself.

- **Intake warns falsely on mutation checks** (tests-lens batch 1, 2026-11-30). On all four
  drafts intake flagged a step that locates the mutation site with `ast.parse` as a
  "structure check", and a step that mutates a throwaway copy of a production file as
  "runs <file>, which is outside paths". Neither applies when the step edits only a copy
  outside the worktree. Teach both heuristics to skip red_on_base mutation checks (or
  steps that edit only a temporary copy), so the warnings that remain are worth reading.
  Scorecard: `~/.helmraiser/eval/scout-tests-1/NOTES.md`.

- **A run whose child dies leaves its waiter hanging until reconcile** (reported
  2026-11-28). On 2026-11-28 an `omarchy-update` slowed fsyncs on the btrfs home volume.
  It locked the ledger 15:53–15:58 UTC, and pair arm 700d82f0 then died on an event
  write. The worker died on the same lock, and the run showed `running` for 90 minutes,
  until the next `worker start` reconciled it as orphaned. The worker now survives a
  busy ledger and commits without fsync (see CURRENT_STATE). Still open:
  (a) `wait` polls the run row only, so it does not notice that the run's process and the
  worker are gone; (b) `retry` refuses an orphaned run (`failed`, reason `orphaned`) even
  when it made no commits, so a pair arm lost this way cannot be re-armed.

- **The reviewer passes style and consistency slips** (Leeboard retro, 2026-11-25). Runs
  fcc907f1 and 2b29c691 passed with no findings. A coordinator spec/standards review then
  found four real issues that needed rework: a misaligned `--help` line, help text missing
  a new `--status lapsed` value, top-level fake-timer hooks leaking into unrelated tests,
  and output built by regex-patching serialized text. Ideas: give the review prompt the
  repository's conventions file (CONTRIBUTING.md, AGENTS.md), and have it check new lines
  against their neighbours and help/usage text against new flags and values. Add these
  diffs to the replay's held-out written-rule Standards cases (item 4) and measure there
  before changing the directive.
- **Intake's related-test detection over-adds** (same retro). For a change to
  `src/commands/read.ts`, `intake --yes` added 10–15 test files that only share imports of
  widely used modules (`src/entry.ts`, `test/helpers.ts`), so sibling tasks overlap and
  cannot run in parallel. Count only tests that import a declared source file directly;
  do not follow shared helpers.
- **A worker restart that cannot leave no worker.** `worker stop` only writes the stop
  file and returns; a `worker start` right after it fails "already running" while the old
  worker still lives, and that worker then exits on the stop file. On 2026-11-25 this left
  no worker for 46 minutes (11:37–12:23 UTC). Add `worker restart` (or `stop --wait`)
  that waits for the exit, then starts; note in the docs that a code change on main
  already restarts the worker.
- **Decide whether an unclosed final verdict fence should parse.** Run 472d345c's
  reviewer ended its review with a valid `json` block but no closing fence, so
  `parse_verdict` (`loop/review.py`) recorded `uncertain` (`parsed=false`) for a pass.
  `test_only_line_delimited_fences_complete_a_block` requires that strictness today.
  Accepting a final unclosed block when its JSON parses would avoid such false
  uncertains.
- **An abandoned review-fix round throws its fix away** (seen 2026-12-11).
  The review found 1 severe and 2 minor issues; the fix commit was good, but the following
  verify failed on one load-flaky timing test in an untouched file. The round ended
  `verify_exhausted`, and `_abandon_review_round` (`loop/runner.py`) ran `git reset --hard`
  to the reviewed commit, so the fix survived only in the reflog. The run then awaited
  approval with "concerns", and nothing said the findings had been fixed and rolled back.
  The implementer also asked for scope to edit the flaky test. Proposed, in order:
  (c) the approval summary and `show --json` name the abandoned round, its fix commit and
  the failing step; (b) keep the fix under a ref (`refs/helmraiser/<run>/round-<n>`) instead
  of only the reflog, so `rework` can name it; (a) maybe an opt-in per-step `retries: 1` in
  the acceptance block, so a failing suite step runs once more before it counts. A blanket
  rerun would hide real flakiness, so it would not be the default. Not decided with the owner yet.
- **A flaky shell retry timing test.** `tests/loop/test_shell.py::test_retry_uses_remaining_timeout`
  asserts a timed-out retry finishes within 1.5 s; it failed once in a 40-minute full suite
  on a loaded machine (2026-11-30, replays and scouts running) and passes alone.
- **An unnamed full-suite failure in an intake check** (2026-12-13, `a2b5860`). The suite failed once
  and passed twice on that commit. The task sent pytest's output to its evidence file, which an
  intake check deletes, so the failing test is unknown. Such a step should print its failures.
- **A flaky Leeboard timeout test.** `test_leeboard_supervisor_unavailable_warn_streak[timeout]`
  (`tests/cli/test_leeboard_hold_skip.py`) gives a fake `lb` a 0.2 s timeout against a 1 s
  sleep and expects one warning. In run a07bc610's 22-minute full suite it saw none; it
  passes alone. Find what makes the timeout path skip the warning under load.
1. **Decide how to roll out RPC implement sessions.** `pi_rpc_implement` is off by
   default. One dogfood run matched json mode in events, per-message usage, iteration cost
   and `agent_settled`; RPC mode emits no `session` header event, which nothing reads.
   Not yet seen: EOF mid-run, other providers. The flag is global, so either turn it on
   for all projects or add a per-project setting first.
2. **`steer-live-runs`.** `helmraiser steer <run> "<text>"` writes a ledger row; the
   run's own `work --once` child polls it and sends pi a `steer` command. Owner messages
   are advisory, never widen `paths:`, and count against the normal cost/time budget.
   Design decisions:
   - Use a ledger inbox rather than a socket.
   - Refuse runs whose session predates RPC.
   - Abort stays lease-based SIGTERM.
   - Under srt, pi exits 0 on SIGTERM, so the `state.db` abort rescue still applies.
3. **Exercise the widget actions on real runs.** Reject, plan approval, Drop and the
   report terminal have not been used from the Omarchy panel on real runs.
4. **Evaluation pack.** A fixed set of replayed tasks with hidden checks, rerun against
   one variant at a time and stored for comparison. The review replay exists
   (`helmraiser eval review|report`): it reruns past reviews under reviewer variants.
   The first replay moved the review profile to `openai-codex/gpt-6.2-astra:high`: it
   found 13 of 33 held-out misses, where every variant on the previous model found none.
   Measured 2026-11-28 on that model (`~/.helmraiser/eval/review-replay-1`: `run4-strong`,
   `heldout/out-strong`, `heldout/out-strong-noskills`, `heldout/out-strong-v7`). A blind
   audit judged 18 of 21 severe findings on "clean" cases real, so six clean cases were
   relabelled as eight misses; clean-case counts below are after that. Held-out: 18 misses
   (4 of them Leeboard-retro cases) and 4 clean, 3 reps; derivation: 17 misses, 6 clean,
   1 rep (`NOTES.md`, "Clean-case severe findings audit" and "Relabelled").
   - Held-out misses, on the 11 cases neither written from nor relabelled by a variant's
     own findings (3 reps): `v1-noskills` 11/33, `v5-procedure` 13/33,
     `v7-conventions` (v1 plus a project-conventions block) 15/33, `v8-reading` (v1 plus
     "read changed files, callers and tests in full") 10/33. Counting all non-retro
     misses: 12, 19, 18 and 16 of 42, but v5 leads there because two relabelled cases
     came from v5's own findings (941995f3, afd919b5). Derivation misses: 9, 10, 11, 10
     of 17. Held-out cost: $25, $36, $42, $60.
   - Standards cases stay the weak spot. Held-out non-retro (one written rule, one
     unwritten): 0 hits for every variant. The retro four, which `v7` was written from:
     `v7` 6/12 (miss-fcc907f1 and miss-2b29c691-timers 3/3 each, called minor), others 0.
     Derivation written-rule 6/7 for `v7`, 5/7 for the others.
   - Clean cases, held-out findings/severe: v1 22/0, v5 30/0, v7 48/2 (clean-e2923a21,
     tests derive the expected value from the production constant; not audited), v8 24/0.
   - Reading alone is not the lever: `v8` reads as much as v5 and v7 (median 16 files
     against 7) at the highest cost and catches the fewest.
   - Checks on the measurement (`heldout/NOTES.md`): re-grading 290 rows with
     `gpt-6.2-sol:xhigh` agrees with the profile judge on 286, so the judge is not the
     noise. A read-only audit of the five misses no variant caught found two bad labels
     (miss-9cc9b093 rests on brief text added after the review; miss-58f95f20 on padding
     the brief did not name), now in `heldout/excluded.json`; the other three are
     findable from the repo (sibling help tests, tint compositing, test routes added
     after `buildApp`). That leaves 9 fair held-out misses; re-graded, the four prompt
     variants score 11, 13, 14 and 13 of 27: a tie.
   - Severity needs no calibration: every finding, minor too, goes back to the
     implementer in the feedback round (`runner.py`, `review_feedback_rounds`).
   - The reviewer model moves recall more than any prompt. `v1` on the 9 fair held-out
     misses: `astra:high` (live) 11/27, `astra:xhigh` 12/27, `sol:xhigh` 16/27 (it alone
     catches 0fd56e6d 3/3 and 4f7bb745 once), with no more clean-case noise (20 findings,
     0 severe). Derivation, 1 rep: 9, 10 and 9 of 17. `sol:xhigh` reads about twice the
     input tokens of `astra:high` (median 311k against 134k held-out).
     Next: decide on `sol:xhigh` for the live review profile, then grow the held-out set
     (Standards cases above all) before testing further prompts.
   Remaining after that: the implement-stage pass, first `pi_rpc_implement` on against
   off (a candidate for the next live experiment), which informs item 1.
5. **Decide on redacting verify output sent to models.** Verify and evidence tails reach
   the implementer (`feedback_prompt` in `loop/prompts.py`, the iteration history) and the
   reviewer (`loop/review.py`) verbatim. Service-provided variables such as database URLs
   reach those models only through these tails. `loop/redact.py` already redacts the
   scout's intake retry feedback and could be applied there too.
- **`tests/loop/test_shell.py::test_retry_uses_remaining_timeout` is timing-flaky.** It
  failed once in a full run (2026-12-09: the fake srt saw 1 call, not 2) and passed 5 of 5
  alone. A 0.6 s fake-srt delay against a 1 s timeout leaves no margin under load.

## Waiting

- **In-run approval dialogs** (`ask-owner-dialogs`). Only if steered runs show
  approvals being missed. It would need a pi `tool_call` extension, which reverses
  today's `--no-extensions`.
- **Draft display in other consumers.** Belongs to those projects; nothing to do here.
