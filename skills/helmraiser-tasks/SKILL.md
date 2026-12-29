---
name: helmraiser-tasks
description: Use when writing or editing a Helmraiser task file, queueing with intake, reviewing a run, approving, landing, reworking, or retrying.
---

# Helmraiser tasks

Use these checks at the relevant stage. When installed by symlink, resolve README
links from this skill's source directory in the checkout.

## 1. Test assumptions before writing the brief

Every mechanism a brief prescribes is a claim: a library's or tool's behaviour, an
environment variable it reads, a flag, a service, the sandbox. Prove each with a
one-line probe (`helmraiser preflight <repo> --run '<probe>'` for the sandbox) before
putting it in the brief. For example, check a service container's reported address,
a template engine's sandbox behaviour, or whether a library still reads an
environment variable once loaded. Plausible assumptions are often false, and a run
implements a false one faithfully.
See [Trying commands in the sandbox](../../docs/reference.md#trying-commands-in-the-sandbox).

## 2. Prove acceptance before queueing

Queue with `helmraiser intake <file> --check --yes`: it queues only when each step
is `green` or `expected red`. A fresh check runs every `verify` and `evidence`
command in a throwaway worktree at the committed tip of the task's local `base:`
branch. If the task omits `base:`, it uses the project's `[defaults].base`. If no
branch is selected, it uses the primary checkout's committed HEAD.
Use `--check` alone to look first. The following
`--check --yes` reuses a recent passing `--check` on the same base commit with
unchanged check inputs, so looking first need not run the gates twice.
For a single command, use `helmraiser preflight`.
Expect only failures the task explicitly intends to fix; investigate any others.
A step that fails only because a file the task creates is missing counts as `expected red`
without a marker, also after a literal `cd <dir>` and with a pytest `::test` id. The same
short path without the `cd` is refused: the step would still fail once the task is done.
Steps run under `bash -o pipefail`, so `cmd | grep -q x` fails whenever `cmd` exits
non-zero, even on a match: capture the output first (`out=$(cmd || true)`), then grep it.
Let a step pass or fail on its exit code rather than on grepped output, whose
decoration differs from what you expect (pytest prints `=== 1 passed … ===`). For a
test marked xfail on the base, select that one test and run it with `pytest
--runxfail`: it fails on the base and passes once fixed.
Intake proposals can choose an environment variable a
tool ignores or a type-check gate that already fails on the base. Broken
acceptance wastes implementation runs.
A test that a step excludes as already failing is a claim too: run it on the current base
with `helmraiser preflight` before writing the exclusion or copying it from another task.

`helmraiser preflight` tests the **primary checkout**'s committed HEAD. Both checks use
project setup/environment, not task overrides. Account explicitly for task-only
`setup` or `env` differences before treating the result as proof. Select the
project interpreter explicitly, such as `.venv/bin/python`, where applicable.
See [Trying commands in the sandbox](../../docs/reference.md#trying-commands-in-the-sandbox)
and [Task files](../../docs/reference.md#task-files).

## 3. Declare the complete scope

Put every file the change needs in `paths:`, including tests elsewhere that
assert the changed behaviour. For new queueing, `intake --yes` adds related tests
it can find (all when there are at most 20; the 20 most relevant above that cap,
with direct importers first); `--check` alone previews additions. Still grep for
inventory, golden and fixture tests the detector cannot find. Added tests are permitted scope, not required edits: update only what
the change forces and keep assertions at least as strict. Shared added tests can
serialize siblings. Before approving a scope request, widen any independent path
guards in verify commands too: neither intake nor scope approval rewrites them,
and omitted tests can stop an otherwise valid change.
See [Task files](../../docs/reference.md#task-files) and [Policies](../../docs/reference.md#policies).

When the task comes from a review card, an issue or a plan, list every item it promised
under the brief's change, or name it as out of scope: review checks the diff against the
brief, so an item dropped there goes unnoticed. State each constraint with its reason,
and check the reason against the code before writing it: a constraint without one is
followed literally, even where it forces a worse design.

Set `risk` and `risk_reason` in every hand-written task: intake asks the model for them only
when it also has to propose an acceptance block. Use `risk: high` for authentication and
permissions, payments, data migration or deletion, concurrency and locking, security, secrets
or sandboxing, for any further area the project's notes name, and when unsure; otherwise
`normal`. `risk_reason` is one sentence naming the category, or why the task is ordinary.

## 4. Keep the brief safe to share

Briefs go to hosted models and into PR bodies. Describe weaknesses factually,
never as attack recipes, and omit private infrastructure details: the brief
leaves the local interactive session.

## 5. Queue through intake

`helmraiser add <file>` registers a draft;
`helmraiser intake <file> --check --yes --origin <kind>:<session>` queues it. A valid
hand-written acceptance block needs no intake-model call. Use the supported
origin kinds in [Workflow commands](../../docs/reference.md#quick-start): the queueing session
owns review, and registration alone does not start work.

Record each queued task in the repository's `TASKS.md` (one line under its next-work
section) in your own commit on the base branch, **before** `intake`, so the run starts
from it. Remove the line yourself once the run has merged: after `land` for
`delivery: pr` (`pick` and `approve` only open the PR), after `approve` or `pick` for
merge delivery. Committing to the base branch while a `delivery: pr` run is in flight
moves its base: `land` merges the moved base itself when the run's files do not overlap
what moved and the merge is clean, and otherwise refuses until `rework <run> --rebase`
(no `--note`; see §8). Keep `TASKS.md`
and `CURRENT_STATE.md` out of the task's `paths` and its change list, or every sibling
task overlaps: the run leaves plan and status files to you, and you update both in your
commit after it lands. A scout-drafted housekeeping task is the exception: list the state
files it will change by literal path, and the directive lets the run edit exactly those
state files as the task specifies.

Diff guards must use `$HELMRAISER_BASE_SHA`, so scope checks use the captured base
rather than a moving branch. Keep fetch/rebase commands out of task bodies;
leave base synchronization to Helmraiser's host workflow.
See [Task files](../../docs/reference.md#task-files) and [Policies](../../docs/reference.md#policies).

## 6. Schedule independent siblings

Same-project concurrency needs configured capacity, declared disjoint `paths:`
on every sibling and no direct or transitive `depends_on` relationship.
Awaiting-approval runs consume project capacity: review promptly to free slots.
These checks keep parallel edits from conflicting.

`depends_on` waits until the dependency's delivered head is in the local base:
merge and fast-forward that base. PR creation or remote merge alone is not enough;
dependents must start with the delivered code. Squash merging does not satisfy
the recorded-head ancestry check.
See [Running unattended](../../docs/reference.md#running-unattended) and
[Dependency holds](../../docs/reference.md#dependency-holds).

## 7. Check sandbox readability and remote hosts

The home directory is broadly readable except for built-in denials, including
credential stores such as `~/.ssh`, cloud CLI/browser data and `~/.secrets`, plus
configured `isolation.deny_read`. Project-level denials and other configured
restrictions also apply; home is not the complete read boundary. Check a path:

```bash
helmraiser preflight <repo> --run 'ls -A <path> | wc -l'
```

Credentials interactive agents use but Helmraiser runs must not read belong in
`~/.secrets/<project>/`. The sandbox is not a blanket home-directory privacy
boundary. See [Isolation](../../docs/reference.md#isolation) for read rules and exceptions.

A project can also run its verify and evidence batches on another machine
(`helmraiser host list` shows which). `intake --check` and `preflight` use the project's
verify host when opted in. In JSON, `check.host` (intake) or `host` (preflight) shows where
a fresh check ran; a local fallback does not prove the step passes on the host. Keep steps
portable: no paths that exist only on this machine, no reliance on files in the real home
directory, and no refs other than the run's head and base unless `[remote] refs` in
`project.toml` names them (such as `refs/remotes/origin/release/*`). A project that pins tools
with `PATH = "<dir>:$PATH"`
must list each machine's directory, with the same versions: a missing one is skipped
silently. If a step fails only in a run, look at the `hosts:`
lines of `helmraiser show <run>` before reworking it; when the change is not at fault, fix
the host or `helmraiser host disable <name> <project-dir>`, then retry. Run a project's full
checks on a host before enabling it there.
See [Remote hosts](../../docs/reference.md#remote-hosts).

## 8. Review before final approval

Inspect the diff, verify/evidence results and independent review before approving
**delivery**. Check the diff against the task file: does it do what the brief asked,
within its paths? A spec-review skill (such as `/spec-review`, if installed) is one way. For a
`risk: high` run, or one whose review has a severe finding, do that check when the run first
comes back, and put every finding you confirm into the first rework note: each rework costs a
full implement session. For `delivery: pr`, approve opens the PR and only then starts its PR
CI. Every repository CI check applicable to touched files must already be a verify
step: approval is not a trial CI run. For merge approval, `approve` and `land` refuse
if the last review has a severe finding unless you give `--note "<why>"`; the approval
keeps the note and `stats` counts it.

Before writing a rework note for a finding you can reproduce, run
`helmraiser probe <run> --run "<reproducer>"` to check whether the finding is new.
Use `--file` if the reproducer must be present on both base and head.

Before requesting rework, check `discarded_fixes` in `helmraiser show <run> --json`
(or `wait --json`). If a fix was kept, run `git diff <reviewed commit> <ref>` in the
project; the snapshot's commit message records the reviewed commit. Decide whether
the fix is useful and name the ref in your rework note if the implementer should use
it. Helmraiser does not add it to the rework prompt.

While awaiting **merge** approval, fix with
`helmraiser rework <run> --note "<feedback>"`, never by editing the run branch by
hand. A note names the change and the output wanted; it never predicts a behaviour
change you have not reproduced, because the implementer builds the prediction.
After a run’s second coordinator rework, rethink or rewrite the task instead of requesting a third rework.

PR delivery removes the worktree and records delivery before the PR merges.
While the PR remains OPEN, `helmraiser rework <run> --note '<feedback>'` restores
its worktree and hands the same run back for implementation and governed checks;
subsequent approval updates the original PR. Closed or merged PRs cannot be
reworked. Rework and retry start a fresh cost safety allowance without clearing recorded
spend. Plan and scope approvals resume work without resetting it. After `budget:cost`,
retry with the same estimate if active time and iterations still have room.
When only the base moved, a PR run needs no rework first: `helmraiser land <run>` merges
the moved base itself, also for a reworked run whose PR is still open (plain `approve`
refuses that one). Use `helmraiser rework <run> --rebase` with no `--note` when `land`
refuses because the base changed the same files, or for a merge-delivery run whose
`approve` cannot rebase. The worker then rebases (merges
the base for a published PR), re-verifies and re-reviews with no implement session.
On a conflict, uncommitted files or a failed verify, it records
`rebase_mechanical_fallback` and hands the run to the implementer. Add `--note` only
when the code must change too: a note always takes the implementer path, which costs
a full implement session.
Review each rework's own diff, from the head you reviewed to the new head, before
approving again: gates and acceptance pass even when an assertion has been deleted.
Count assertions per test file across that diff (some repos ship a script for this,
such as `scripts/assertion-counts.sh BASE HEAD` in Helmraiser or `scripts/removed-assertions.sh`
in Leeboard), and treat any drop the rework note did not
ask for as a defect.
Use `helmraiser land <run>` for governed PR landing. For several reviewed runs of
one project, run `helmraiser land A B C` instead of scripting a loop: it lands them in that
order and stops at the first that does not merge (failed CI, a hold, or a file that also
changed on the base), leaving the rest untouched. Fix that run, then rerun the same command;
merged PRs are skipped. Review every run before you list it: `land` approves. A PR run reads `landed` once its PR
opens; whether it merged is `land`'s exit code 0 or `last_land.result == "merged"` in
`helmraiser show <run> --json`, never the status.
See [Policies](../../docs/reference.md#policies) and
[Reworking a run awaiting merge approval](../../docs/reference.md#reworking-a-run-awaiting-merge-approval).

After a run that needed rework, a retry or a rejected review, suggest that the owner run
a retrospective (such as `/retro`, if installed) in the session that reviewed it, before
its context is cleared. You cannot start it yourself; only suggest it.

## 9. Recognize the cleanup/startup race

Helmraiser keeps preflight's temporary run directories outside `<data-dir>/runs`.
If a denied path vanishes before bubblewrap starts, Helmraiser rebuilds the sandbox
settings and retries startup once automatically, recording a `sandbox_retry`
event; commands that have started are not retried.

If a run still fails with a bubblewrap "Read-only file system" error naming
another run, check `helmraiser log <run>` for `sandbox_retry`, then use
`helmraiser retry <run>`. This can be a sandbox startup race, not an application
defect.
See [Isolation](../../docs/reference.md#isolation),
[Trying commands in the sandbox](../../docs/reference.md#trying-commands-in-the-sandbox),
[Monitoring](../../docs/reference.md#monitoring) and
[Retrying a failed run](../../docs/reference.md#retrying-a-failed-run).

## 10. Check the small CLI/environment traps

- Task `setup:` **replaces**, rather than extends, project setup. Preserve required
  environment preparation or later gates lose their dependencies.
  See [`project.toml`](../../docs/reference.md#projecttoml).
- `helmraiser show <ref> [--json]` and `helmraiser wait <ref>` both take a run ID, task ID
  or unique run prefix; for a task ID, `show` picks the task's latest run. `wait` waits
  for attention by default; use `--until end` for terminal completion.
  See [Showing one run](../../docs/reference.md#showing-one-run) and
  [Waiting for a run](../../docs/reference.md#waiting-for-a-run).
- In `show --json`, `limits.cost_usd` has `used` (lifetime spend), `estimate` (whole-run
  task estimate), and `limit` (the lifetime threshold above which the safety stop fires).
  A run can go over its estimate without stopping.
- Read the PR URL from `helmraiser show <run> --json`, field `pr_url`, rather than
  scraping human output: JSON is the machine interface.
- Before consuming `status --json`, read [Status contract](../../docs/reference.md#status-contract).
  Count keys end in `_count`: `awaiting_count` is a count, `awaiting`
  is a list. Treating one as the other breaks monitoring.

## 11. Keep tasks small

Before choosing a cost estimate, check `helmraiser stats` for how estimates compared with landed-run costs.

If a task is estimated at $20 or more, split it into smaller tasks linked with
`depends_on`, each with its own acceptance block. Intake’s split advice is
advisory, not a queueing error.

How to split:
- Slice vertically: each task delivers one change that its own verify steps prove,
  not one layer of several.
- Size each task to fit one implement session.
- Put a prefactor (the reshaping that makes the change easy) in its own task, first.
- When a task sets a pattern later tasks will copy, state the target signatures and
  names in its brief, and have it write the pattern into the repo's design doc so
  each later brief can cite it.
- Use `depends_on` only where a later task truly needs the earlier one landed.
- For a refactor across many files: expand (add the new form beside the old), migrate
  callers in batches, then contract (remove the old form), each as its own task.
- Show the owner the breakdown before queueing more than a few tasks.


## 12. Picking a pair

While an experiment is active, a task can run as a **pair**: two runs labelled `X` and `Y`,
whose setups stay hidden until the pick. `helmraiser status` counts pairs awaiting a pick
(`awaiting_pick_count`); `helmraiser wait <task>` returns when one needs you. You queued
the task and wrote its brief, so you are not a blind judge: do not judge it yourself.

1. Handle each arm's plan or scope approvals as for any run. `approve` and `rework` are
   refused for an unpicked pair's merge; a pair whose other arm failed is picked
   automatically, and you then review the survivor as an ordinary run.
2. Run `helmraiser pick-packet <task>`. It writes one Markdown file with the brief, both
   diffs, verify and evidence results, Helmraiser's reviews, cost, time and iterations,
   and nothing that names a setup. Do not open `show --reveal` or `log --reveal`: they
   unblind the pair.
3. Start a **fresh** sub-agent (in Claude Code the `oracle` agent) with no other context:
   give it the judge prompt below and the packet's path, nothing else. Do not add your
   view of the task, the runs, or which you prefer.
4. Review the judge's chosen arm against the brief (§8), from its diff in the packet or
   `helmraiser diff <task> X|Y`. Both stay blind. `pick` delivers that arm, so this is
   its last review before it merges (or its PR opens). If it needs work, pick it with
   `--no-deliver` (step 5): the winner stays awaiting merge approval, so you can rework
   it (step 6) and then `approve` it.
5. Run `helmraiser pick <task> X|Y|tie --reason "<the judge's reason>" --judge
   "<harness>/<agent> (<model>, <effort>)" [--note "<why>"] [--no-deliver]`, copying its
   choice. Pick rejects the other arm (its branch is kept), delivers the chosen one as
   `approve` does (merge delivery merges it; PR delivery opens its PR), and reveals the
   setups. If the winner's last review names severe findings, `pick` refuses delivery
   (exit 2, nothing recorded) unless you give `--note "<why>"`. With `--no-deliver` it
   delivers nothing: the winner awaits merge approval as any run, so `rework` it or use
   `approve --note "<why>"` if proceeding over severe findings. For PR delivery, then
   `helmraiser land <run>` as usual.
6. Rework only the winner, after the pick, if it needs it: that rework counts against it.

The judge prompt, given verbatim:

```text
You are judging two independent attempts, X and Y, at the same coding task. Read only
the file at <PACKET PATH>; do not open other files or run commands. Decide which result
you would rather merge as it is: correctness against the brief first, then whether it
stays within what the brief asked, then test quality, then simplicity and fit with the
code around it. Cost, time and iterations break near-ties only. If you cannot prefer one
with reasonable confidence, answer tie. Reply with exactly two lines:
PICK: X | Y | tie
REASON: <one or two sentences naming the deciding difference>
```
