# Helmraiser — Known Issues
<!-- state-files: 1 -->

Every issue found in Helmraiser, kept after it is fixed. Gaps that are part of how a feature
works today are listed in [CURRENT_STATE.md](../CURRENT_STATE.md), "Known gaps"; planned work
is in [TASKS.md](../TASKS.md). Give a new issue the next number after the highest below.

## KI-1 — A provider failure in one arm decides an experiment pair
- **Status:** open
- **Severity:** medium
- **Discovered:** 2026-12-01
- **Updated:** 2026-12-16
- **Summary:** When one of two compared runs fails on a provider outage or quota, the other wins by default and the pair cannot be rerun.

An arm that fails on the provider (a Codex usage limit, "servers overloaded") makes the other
arm a failure win, and a picked pair cannot be retried. The workaround was to abort the live
survivor and `retry` the task. Proposed: treat `quota:` and provider-error failures as
retryable for pairs, holding the pair unpicked and re-arming the failed run when the hold
lifts.

## KI-2 — A missing `srt` fails every claimed run within a second
- **Status:** open
- **Severity:** medium
- **Discovered:** 2026-12-01
- **Updated:** 2026-12-16
- **Summary:** If the sandbox tool disappears (for example after a Node upgrade), runs fail at once and the queue keeps cycling.

New claims were refused, but runs already claimed failed at start and the queue kept
cycling. `helmraiser doctor` already reports process isolation as unavailable without `srt`;
nothing pauses the queue. Proposed: pause the queue with a clear hold when isolation is
unavailable.

## KI-3 — Small CLI gaps met in an eval replay
- **Status:** open
- **Severity:** low
- **Discovered:** 2026-12-01
- **Updated:** 2026-12-16

`abort` has no `--data-dir` (work around with `HELMRAISER_DATA_DIR`), and `clean` left the
worktrees of fresh failed or aborted eval runs.

## KI-4 — A rebase rework can bring a merge commit onto main
- **Status:** accepted, base merges into a PR branch are now by design
- **Severity:** medium
- **Discovered:** 2026-11-30
- **Updated:** 2026-12-16
- **Summary:** A run asked to rebase merged instead, and the merge commit reached another project's main branch.

Landing one `delivery: pr` run moves main, so every other run of that repo awaiting landing
needs a rebase. One `rework --rebase` with a note ran `git merge main` despite the prompt's
"no git merge", and approval did not flatten it. Since 2026-12-12 `land` integrates a moved
base itself with a merge commit when no file changed on both sides, and a mechanical
`rework --rebase` of a published PR merges the base, to keep the PR's history. A merge
commit reaching main through a PR is therefore expected.

## KI-5 — Intake warns falsely on mutation checks
- **Status:** open
- **Severity:** low
- **Discovered:** 2026-11-30
- **Updated:** 2026-12-16

On all four drafts of a tests-lens scout batch, intake flagged a step that locates the
mutation site with `ast.parse` as a "structure check", and a step that mutates a throwaway
copy of a production file as "runs <file>, which is outside paths". Neither applies when the
step edits only a copy outside the worktree. Proposed: teach both heuristics to skip
`red_on_base` mutation checks (or steps that edit only a temporary copy).

## KI-6 — A run whose process dies leaves its waiter hanging until reconcile
- **Status:** open
- **Severity:** medium
- **Discovered:** 2026-11-28
- **Updated:** 2026-12-16
- **Summary:** If a run's process dies, anyone waiting on that run is not told until the worker restarts.

A system update slowed fsyncs and locked the ledger for five minutes; a pair arm died on an
event write and the worker died on the same lock. The run showed `running` for 90 minutes,
until the next `worker start` reconciled it as orphaned. The worker now survives a busy
ledger and commits without fsync. Still open: (a) `wait` polls the run row only, so it does
not notice that the run's process and the worker are gone; (b) `retry` refuses an orphaned
run (`failed`, reason `orphaned`) even when it made no commits, so a pair arm lost this way
cannot be re-armed.

## KI-7 — The reviewer passes style and consistency slips
- **Status:** open
- **Severity:** medium
- **Discovered:** 2026-11-25
- **Updated:** 2026-12-16
- **Summary:** The automatic review missed small but real problems that a person's review then caught.

Two runs on another project passed review with no findings. A coordinator spec and standards
review then found four real issues that needed rework: a misaligned `--help` line, help text
missing a new option value, top-level fake-timer hooks leaking into unrelated tests, and
output built by regex-patching serialized text. Ideas: give the review prompt the
repository's conventions file, and have it check new lines against their neighbours and
help text against new flags and values. These cases are in the review replay's held-out
Standards set ([review replay](design/review-replay.md)); measure there before changing the
directive.

## KI-8 — Intake's related-test detection over-adds
- **Status:** fixed, on main (checked 2026-12-16)
- **Severity:** low
- **Discovered:** 2026-11-25
- **Updated:** 2026-12-16

For a change to one TypeScript command file, `intake --yes` added 10–15 test files that only
share imports of widely used modules (an entry module, a test helpers file), so sibling tasks
overlap and cannot run in parallel. Detection now counts only tests that import a declared
source file directly or share its name in the same package root
(`related_tests_outside_scope` in `task/structural.py`); it does not follow shared helpers.

## KI-9 — `worker stop` then `worker start` can leave no worker
- **Status:** open
- **Severity:** medium
- **Discovered:** 2026-11-25
- **Updated:** 2026-12-16

`worker stop` only writes the stop file and returns; a `worker start` right after it fails
"already running" while the old worker still lives, and that worker then exits on the stop
file. Once this left no worker for 46 minutes. Proposed: `worker restart` (or `stop --wait`)
that waits for the exit, then starts. A code change on main already restarts the worker by
itself.

## KI-10 — An abandoned review-fix round throws its fix away
- **Status:** fixed
- **Severity:** medium
- **Discovered:** 2026-12-11
- **Updated:** 2026-12-29
- **Summary:** An automatic fix for review findings can be stopped or discarded, most often for cost, and nothing tells the reviewer.

The review found 1 severe and 2 minor issues; the fix commit was good, but the following
verify failed on one load-flaky timing test in an untouched file. The round ended
`verify_exhausted`, and `_abandon_review_round` (`loop/runner.py`) ran `git reset --hard` to
the reviewed commit, so the fix survived only in the reflog. The run then awaited approval
with "concerns", and nothing said the findings had been fixed and rolled back. Proposed, in
order, not yet decided with the owner: (c) the approval summary and `show --json` name the
abandoned round, its fix commit and the failing step; (b) keep the fix under a ref
(`refs/helmraiser/<run>/round-<n>`) so `rework` can name it; (a) maybe an opt-in per-step
`retries: 1`, so a failing suite step runs once more before it counts.

Counted on 2026-12-29: 75 of 583 fix rounds since late September were abandoned, 65 of them after a
severe finding, and in 44 cases the run was later reworked. 54 stopped on `budget:cost` with run time
left, 37 of those within a minute; 19 failed verify; 11 had a commit that was discarded. Since
2026-12-29 the cost estimate no longer stops a round; only the time and iteration limits, the high
cost safety limit or a failed verify do.

Fixed on 2026-12-29 (`a00e543`): the round's work is kept under `refs/helmraiser/fixes/<run-id>/`, and
`show`, `wait --json` and the run summary name the round, the reason, the failed steps and the ref. A
round that never starts is shown too. (a), running a failing step again, was not done. One gap is
left: if `git clean` hangs after a successful reset, the run fails and the kept ref is not shown.


## KI-11 — `test_retry_uses_remaining_timeout` is timing-flaky
- **Status:** open
- **Severity:** low
- **Discovered:** 2026-11-30
- **Updated:** 2026-12-16
- **Summary:** A test of how a timed-out step is retried sometimes fails when the machine is busy.

`tests/loop/test_shell.py::test_retry_uses_remaining_timeout` asserts a timed-out retry
finishes within 1.5 s. It failed once in a 40-minute full suite on a loaded machine
(2026-11-30, replays and scouts running) and once more in a full run on 2026-12-09, where
the fake srt saw 1 call, not 2; it passed 5 of 5 alone. A 0.6 s fake-srt delay against a 1 s
timeout leaves no margin under load.

## KI-12 — A full-suite failure in an intake check left no name
- **Status:** open
- **Severity:** low
- **Discovered:** 2026-12-13
- **Updated:** 2026-12-16

The suite failed once and passed twice on the same commit. The task sent pytest's output to
its evidence file, which an intake check deletes, so the failing test is unknown. Such a step
should print its failures.

## KI-13 — A flaky test of the Leeboard-unavailable warning
- **Status:** open
- **Severity:** low
- **Discovered:** 2026-11-25
- **Updated:** 2026-12-16

`test_leeboard_supervisor_unavailable_warn_streak[timeout]`
(`tests/cli/test_leeboard_hold_skip.py`) gives a fake `lb` a 0.2 s timeout against a 1 s
sleep and expects one warning. In one 22-minute full suite it saw none; it passes alone.
Find what makes the timeout path skip the warning under load.

## KI-14 — A malformed queued task breaks `status` and `next`
- **Status:** open
- **Severity:** medium
- **Discovered:** 2026-12-11
- **Updated:** 2026-12-16

`ledger.held_tasks` runs before admission's per-task error handling, and dependency checks
parse each queued snapshot. A malformed snapshot (for example a YAML `.inf` verify timeout,
which raises `OverflowError`) makes `status`, `next` and status.json writes fail instead of
reporting that one task.

## KI-15 — A worker rebase overwrites an ignored file the base starts tracking
- **Status:** open
- **Severity:** low
- **Discovered:** 2026-12-11
- **Updated:** 2026-12-16

A worker-run rebase or merge, mechanical or not, overwrites an ignored file in the worktree
when the moved base starts tracking that path.

## KI-16 — An untracked file can pass verify without being in the reviewed commit
- **Status:** open
- **Severity:** medium
- **Discovered:** 2026-12-11
- **Updated:** 2026-12-16

The implement loop has no clean-tree gate, so in a repo with
`status.showUntrackedFiles=no` an untracked file the implementer leaves behind can pass
verify without being in the reviewed commit. The mechanical rebase path checks with
`--untracked-files=normal`, but its fallback to implement does not.

## KI-17 — A service failure after a mechanical rebase spends the rework
- **Status:** open
- **Severity:** low
- **Discovered:** 2026-12-11
- **Updated:** 2026-12-16

If service startup fails after a mechanical rebase, the ledger keeps the old base and the
rework request is spent. Recover with `retry --adopt-base`.

## KI-18 — A batch child's output cleanup can end the worker
- **Status:** open
- **Severity:** low
- **Discovered:** 2026-12-11
- **Updated:** 2026-12-16

`Supervisor._finish_batch` unlinks the child's output before settling it, so an `OSError`
there (the `worker-children` directory replaced or unwritable while the child runs) ends the
worker without settling the job. Make that cleanup best-effort, as `_start_batch` does.

## KI-19 — Scout spend is not counted in the caps
- **Status:** open
- **Severity:** low
- **Discovered:** 2026-12-10
- **Updated:** 2026-12-16

Scout spend is stored on `scouts` rows but not counted in the caps spend totals
(`loop/spend.py` reads runs and iterations only).

## KI-20 — A failed worktree drop on a host is retried after every run
- **Status:** fixed, on main (2026-12-18)
- **Severity:** low
- **Discovered:** 2026-12-17
- **Updated:** 2026-12-18
- **Summary:** One leftover worktree on the remote host cannot be removed; every later run that used the host tries again, logs a failure, and the real git error is lost.

`prune_remote_runs` (`loop/remote_steps.py`) runs at the end of every run that used a host
and keeps any run directory that has a lock file but no ledger row. `host_exec.drop` stops at
`git worktree remove --force` before it removes the run directory, so the same run is listed
and retried every time (82 `host_drop_failed` events from 2026-12-14 to 2026-12-17, one
worktree). The host prints `str(CalledProcessError)` without `stderr`, and the client cuts
the reason to 240 characters inside the worktree path, so even the exit status is lost.
Likely causes are a locked worktree (one `--force` does not remove one) or files the
command cannot delete; not confirmed. The stuck run also has no ledger row.

Fixed: a refused drop now reports git's error and exit status, unlocks and force-removes the
worktree, and removes a leftover of the host's own mirror directly. After five refused passes
pruning records `host_drop_abandoned` and stops trying that run.

The first drop after the fix reported the stuck tree's cause: `git worktree remove` exits 128
with "is not a working tree", so git had already dropped its record of it, and the tree has no
`.git` file naming the mirror. Recovery refuses it as unproven, by design; it will be abandoned
after five passes, and the owner removes it by hand on the host.
It was abandoned on 2026-12-18 and removed by hand on 2026-12-19: the folder held only a build
cache file that a build step had written after git dropped the worktree.

## KI-21 — Check logs fetched from a host can be readable by other local users
- **Status:** fixed, on main (2026-12-19)
- **Severity:** low
- **Discovered:** 2026-12-18
- **Updated:** 2026-12-19
- **Summary:** A preflight or intake check's temporary folder is created with default permissions, so on a shared machine its logs, which can hold service credentials, are readable until cleanup.

`_run_preflight_in_slot` (`loop/preflight.py`) creates `helmraiser-preflight-<id>` under the
configured `isolation.tmpdir` (else the system temp directory) with the process umask, and
fetched host logs are copied in with default modes. With the default `/tmp` and umask 022 the
folder is 0755 and the logs 0644 until the check removes them. The local check path has the
same pattern. Not exposed when `isolation.tmpdir` is a 0700 directory. Proposed: create the
folder with mode 0700 before running or dispatching any step. Raised by run review on
2026-12-18.

Fixed: the check creates its folder with mode 0700 before any step runs or batch is
dispatched, refuses a folder that already exists, and removes only one it created.

## KI-22 — A proposed verify step can silently replace a project verify step
- **Status:** open
- **Severity:** low
- **Discovered:** 2026-12-19
- **Updated:** 2026-12-19
- **Summary:** An intake-proposed verify step named like a project `[[verify]]` step (say `lint`) replaces it, and nothing notes the change.

`effective_verify` (`task/project.py`) keeps a task step and drops the project step of the
same name, as documented. Steps the intake model proposes pick their own names, and intake
prints nothing when a proposed name matches a project step; the run then records the step as
`source: task`, so `show` cannot tell it replaced one. A deliberate override by the owner is
fine. Proposed: note (or refuse) a proposed step whose name matches a project step. Raised by
a security review on 2026-12-19.

## KI-23 — Scout drafts overbuild: design-level acceptance, wording-driven risk, routine visual evidence
- **Status:** open (prompt fix on main 2026-12-19; effect not yet measured)
- **Severity:** medium
- **Discovered:** 2026-12-19
- **Updated:** 2026-12-28
- **Summary:** Drafts often size, rate and test a fix by how its problem sounds rather than by the fix, so most need owner edits or are not worth a run.

Of 15 drafts from one project's state scouts reviewed on 2026-12-19, 3 were worth running,
1 described a defect that does not exist, and 8 fixed real but theoretical or cosmetic
cases. Another project's coordinator saw the same patterns the same day:
- size and `risk` follow the description's wording ("concurrency", "permissions") rather
  than the size of the fix, giving `risk: high` to a change whose failure is a safe refusal;
- acceptance spells out the design (which callers use which mode) instead of the observable
  behaviour, which ties the implementer to one design;
- evidence adds browser screenshots or the full suite to changes they cannot inform, partly
  from project notes that ask for visual review of UI work.
Scout candidates come from the lens directives (`loop/scout_lenses.py`, `pi/directives.py`);
intake writes `risk`, verify and evidence (`loop/intake.py`). Proposed: tell scouts to weigh
how often a defect hits in normal use and to drop theoretical cases, and tell intake to rate
size and risk by the fix, state acceptance as observable behaviour, and add evidence only
when it can show something the verify steps cannot.

Addressed in the prompts on 2026-12-19: the scout directive asks for defects normal use
reaches, confirmed in the code, sized by the fix, with behaviour-level changes and an empty
list when nothing qualifies; the intake prompt asks for behaviour-level criteria, evidence
only where verify cannot show it, and risk by what the change edits. Whether drafts improve
is measured on the next drafts' drop classes in `helmraiser stats`.

Still seen after the prompt change (2026-12-20): an intake-written evidence criterion asked for
a specific test style (fake-pi tests for every report), and review marked a correct change
`concerns` only because some reports were covered by seeded-ledger tests instead. The first
scout draft written with the new prompts was sound and behaviour-level.

Still seen on 2026-12-28: a coordinator judged 28 drafts from four projects, found nine worth
running, and had to correct nearly all nine briefs first. The commonest faults: evidence steps
that test the base again for no reason, no named test that must fail on the old code, and new
interface wording that nobody had approved.


## KI-24 — The acceptance check ignores a task's own `env`
- **Status:** open
- **Severity:** low
- **Discovered:** 2026-12-19
- **Updated:** 2026-12-19
- **Summary:** `intake --check` runs verify and evidence with the project's default environment only, so a task that sets `env:` is checked in a different environment than its run uses.

Runs merge the task's `env` over the project defaults (`_command_env` in `loop/runner.py`);
`run_acceptance_check` (`loop/intake.py`) passes only the project defaults to preflight,
and the acceptance cache key leaves task `env` out. A step that depends on a task override
can pass the check and fail in the run, or the reverse. Task-level `env` is rare (one task in
the ledger has used it), so this is recorded rather than queued; a fix also has to cover the
cache key and setup write roots. Found by a scout on 2026-12-19.

## KI-25 — The watching worker's periodic sweeps can swallow a termination signal
- **Status:** open
- **Severity:** low
- **Discovered:** 2026-12-21
- **Updated:** 2026-12-21
- **Summary:** a SIGTERM that arrives while the watching worker sweeps worktrees can be logged as a sweep failure instead of stopping the worker.

The worker's SIGTERM handler raises `WorkerTerminated` (`cli/commands.py`), an ordinary
`Exception`. `Supervisor._sweep_worktrees` (`cli/supervisor.py`) wraps its worktree pruning and
git maintenance in `except Exception`, so a signal delivered during a sweep is reported as a
failed sweep and the worker keeps running until the next signal. The window is the sweep's
own duration (git maintenance is the long part). Found in review of the reported-draft
closing task on 2026-12-21, whose new sweep uses the same handlers.

## KI-26 — `progress` counts a landed run's diff from its recorded range, which landing can widen
- **Status:** fixed
- **Severity:** medium
- **Discovered:** 2026-12-21
- **Updated:** 2026-12-21
- **Summary:** after a PR run's base moves, `helmraiser progress` counts other runs' commits in its diff and drops coordinator commits made meanwhile from "other commits".

`build_progress` (`loop/progress.py`) takes a landed run's diff from
`git diff --shortstat <base_commit> <head_commit>` and removes every commit in each landed
run's `base_commit..head_commit` from the "other commits" list. Once a PR is rebased or
merged onto a moved base, `head_commit` is the merged head while the run's own commits are
only those it was reviewed with (the last iteration's `commit_sha`). Seen on 2026-12-21: a
docs run reviewed as 1 file, +24/-7, was reported as 6 files, +72/-22, and two state commits
made while a later run was in flight were missing from "other commits".

Fixed 2026-12-21: a run's line counts come from its last reviewed commit against its merge base, and branch commits are matched to runs by patch-id.

## KI-27 — A scout whose process dies stays marked running
- **Status:** fixed
- **Severity:** medium
- **Discovered:** 2026-12-24
- **Updated:** 2026-12-24
- **Summary:** after a reboot or a kill during a scout, its record stays running for good, which stops automatic idle scouting of that project.

`execute_scout` (`loop/scout.py`) records the outcome only from the scout's own process, and
the worker closes only scouts it still supervises; `_reconcile` (`cli/supervisor.py`) covers
runs, not scouts. `_fill_idle_scouts` skips a project that has any running scout, and `status`
keeps listing it. Queued tasks are not affected. Seen on 2026-12-24, when a reboot interrupted
two scouts.

Fixed 2026-12-24: a scout holds a lock file for as long as it runs, and the watching worker's
hourly sweep closes a running scout as failed once that lock is free, keeping its drafts
(`loop/scout_recovery.py`). A record from before the fix has no lock file and is closed once it
is more than 24 hours old.

## KI-28 — `progress` misses known issues under two-hash headings
- **Status:** fixed
- **Severity:** medium
- **Discovered:** 2026-12-24
- **Updated:** 2026-12-24
- **Summary:** progress reports never list opened or fixed issues for a project that writes its issue headings with two hashes, as this one does.

`_ISSUE_HEADING` (`loop/progress.py`) accepts only `### KI-<n>`, while the state-files format
allows two to four hashes and uses two in its own example. With no heading recognized, the
category is left out silently. Found by a housekeeping scout on 2026-12-24.

Fixed 2026-12-24: `progress` reads task and issue headings of two to four hashes and drops the
separator before the title. Pages written before the fix are kept as they were.

## KI-29 — A reboot leaves scout and preflight worktrees on disk
- **Status:** open
- **Severity:** low
- **Discovered:** 2026-12-24
- **Updated:** 2026-12-24
- **Summary:** worktrees of scouts and acceptance checks that a reboot interrupts are never removed.

`execute_scout` and the preflight remove their throwaway worktree only from their own process.
Dead-scout recovery closes the record but keeps the checkout, and `clean_worktrees`
(`loop/cleanup.py`) looks only at runs. After one reboot on 2026-12-24, preflight worktrees took
most of the leftover space, and they hold untracked sandbox files, so a sweep limited to clean
scout worktrees would miss them. A fix should cover both kinds.

## KI-30 — Architecture map labels can be cut off in wider system fonts
- **Status:** fixed
- **Severity:** low
- **Discovered:** 2026-12-25
- **Updated:** 2026-12-25
- **Summary:** on a computer whose system font is wide, a map label near its size limit can lose its last letters.

The map estimates text width and clips each label to its slot. For regular-weight text the
estimate is up to 1 unit short in Liberation Sans, and more in Noto Sans: `enqueue` at 13px is
estimated at 50 units and is 54.1. This repository's own labels fit. Fixed 2026-12-25 (880c056).

## KI-31 — The architecture map can miss imports of a package that shares a plain folder's name
- **Status:** fixed
- **Severity:** low
- **Discovered:** 2026-12-25
- **Updated:** 2026-12-25
- **Summary:** when a test folder has the same name as a code package, connections to that package can be missing.

`_import_targets` (`loop/architecture.py`) stops at the first root where the name exists, even when
it is a folder without `__init__.py`. With `tests/conftest.py` importing `from app import worker`,
a plain `tests/app/` and the package `src/app/`, Python loads `src/app/worker.py` and the map
records nothing. This repository's counts are not affected. Fixed 2026-12-25 (880c056).

## KI-32 — Some arrow labels in structure pictures drop into the list below
- **Status:** fixed
- **Severity:** low
- **Discovered:** 2026-12-25
- **Updated:** 2026-12-26
- **Summary:** in the before-and-after pictures, a label too wide for the gap between two boxes is listed under the picture instead of beside its arrow.

The gap between columns (`_COLUMN_PITCH` in `loop/structure_note_html.py`) is 136 px, and " (new)"
widens every new label, so common ones such as "Startup and hourly (new)" do not fit. Two sample notes
kept every label beside its arrow at a pitch of 340 instead of 280; 4,000 random pictures at that pitch
had no overlaps. The width at which the two pictures stack must grow with it. Fixed 2026-12-26 (4a31286): the pitch is 340 and the pictures stack below 1,220 px.

## KI-33 — `structure-note` hides a sandbox error and can fail on malformed settings
- **Status:** fixed
- **Severity:** low
- **Discovered:** 2026-12-25
- **Updated:** 2026-12-26
- **Summary:** when the sandbox cannot start, the command says only that the session failed; some malformed settings end it without a JSON error.

From the review of T-66, not reproduced: `_run_note_session` replaces an `IntakeSandboxError` with a general message, and `subscriptions` or
`isolation` settings that are not mappings can raise `AttributeError` outside the handled errors. Fixed 2026-12-26 (4a31286).

## KI-34 — A stop signal in a very short window leaves a structure note attempt unrecorded
- **Status:** open
- **Severity:** low
- **Discovered:** 2026-12-26
- **Updated:** 2026-12-26
- **Summary:** if the note command is stopped at exactly the wrong moment, one attempt's cost is not recorded; the next pass tries again.

From the review of T-69, not reproduced. In `_run_note_session` (`loop/structure_note.py`) a SIGTERM or
Ctrl-C after `pi` returned, but while the event payload is being built, is caught by neither handler. No run or
note is damaged. Accepted at landing as not worth another round.

## KI-35 — One arrow label over the length limit discards a whole structure note
- **Status:** fixed
- **Severity:** low
- **Discovered:** 2026-12-26
- **Updated:** 2026-12-26
- **Summary:** when the model writes an arrow label that is slightly too long, the whole explanation is thrown away and the page shows only the facts.

Seen while trying the worker's automatic pass: 3 of about 18 real notes failed with
`before.arrows[0].label: at most 18 characters` (`_check_picture` in `loop/structure_note.py`). The model aims right at
the limits, so box names and details can fail the same way. A failed note gets one more attempt in a later pass, after
the day's page is written, so that page never gets it. Fixed by T-70 (`1b7961d`): texts up to one and a half times the length asked for are accepted.

## KI-36 — Two rare code shapes hide one TypeScript or JavaScript import from the architecture map
- **Status:** open
- **Severity:** low
- **Discovered:** 2026-12-26
- **Updated:** 2026-12-26
- **Summary:** in two unusual ways of writing code the map misses one import, so a connection could be missing from the picture.

From the review of T-71, reproduced. `scan_imports` (`loop/script_imports.py`) misses the `require` in a self-closing JSX
element after a quoted attribute that spans lines (`<Icon title="one⏎two" src={require("./icon")} />`), and a `require`
used as the divisor after `++` or `--` (`i++ / require("./scale").value`). Later imports in the file are still found.
Compared with the TypeScript compiler on 29,337 imports in 6,203 files, nothing was missed or made up, so it was accepted at
landing (c2f33d4) instead of adding more special cases to the scanner.

## KI-37 — Checks started from a Git hook can write to the caller's index
- **Status:** open
- **Severity:** low
- **Discovered:** 2026-12-30
- **Updated:** 2026-12-30
- **Summary:** if a check is started from inside a Git hook, it can put the wrong files into the commit being made.

Git gives a hook `GIT_DIR` and `GIT_INDEX_FILE`, and `git worktree add` then works on the caller's index. Reproduced with
`probe` in a `pre-commit` hook: the commit got the files of the checked commit. `probe` and `preflight` drop those variables
since T-84 (`clean_check_environment` in `cli/preflight_commands.py`). `intake --check` and scout preparation use the same
check without that step; this was read in the code, not reproduced. Neither is meant to run from a hook.

## KI-38 — A test of a paused queue failed once in a full suite
- **Status:** open
- **Severity:** low
- **Discovered:** 2026-12-31
- **Updated:** 2026-12-31
- **Summary:** one test failed in one full run and not again, so a check can occasionally be refused for no real reason.

`test_held_pr_foreground_failure_preserves_hold[paused-True]` (`tests/cli/test_work.py`) failed in the full-suite step of
an `intake --check`, with other checks running on the machine. The next full suite on the same package code passed, and so
did 63 runs of the test by itself, 60 of them in six parallel loops. The cause is not known: `intake --check` without
`--json` shows only the end of the output, and the logs are deleted with the check. If it happens again, keep the assertion
message: the test expects exit code 3 and "paused", and no `base_sync` line.

## KI-39 — Progress pages can miss a later automatic queueing result
- **Status:** open
- **Severity:** low
- **Discovered:** 2026-12-31
- **Updated:** 2026-12-31
- **Summary:** when an older draft is considered again, the new result may not appear in that day's report.

"Waiting for its turn" and "Left for a person" are read from scouts that ended in the report's window.
`helmraiser drafts auto-queue` also updates the results of older scouts, so a draft that moves from one list to the
other days later is on neither list of that day's page. `helmraiser drafts` still lists it.

## KI-40 — A draft only a person can settle starts a pass every 10 minutes
- **Status:** open
- **Severity:** low
- **Discovered:** 2027-01-01
- **Updated:** 2027-01-01
- **Summary:** a test draft that cannot be queued makes the worker look at it again and again, which fills its log.

The worker starts `drafts auto-queue` when a draft of an enabled kind waits with a `queue` verdict, also when its saved
refusal cannot change by itself, such as "draft is not size S" or "the test already catches the fault". A pass is short and
does not repeat a remembered check, but writes two log lines: 138 passes in a simulated day. Dropping the draft ends it.
If the result cannot be saved (full disk, or the scout's run folder was deleted), nothing is remembered and every pass
repeats the whole acceptance check.

## KI-41 — SIGTERM can be lost while the worker reads task files
- **Status:** open
- **Severity:** low
- **Discovered:** 2027-01-01
- **Updated:** 2027-01-01
- **Summary:** asking the worker to end with a system signal can very rarely be ignored; `worker stop` is not affected.

`WorkerTerminated` is an ordinary `Exception`, and `parse_frontmatter` (`utils/markdown.py`) catches every `Exception`. A
signal that arrives while a snapshot is parsed is taken for a malformed file, and the worker carries on. Reproduced by
raising it there. The window is under a millisecond per file; admission has it, and the look for waiting drafts since T-86.
`_progress_sweep_sigterm` in `cli/supervisor.py` already solves this for the progress sweep.
