# CLI and configuration reference

Start with the [README](../README.md) for installation, safety boundaries and a complete
first task. This reference covers the detailed workflow and operational edge cases.
Passing acceptance commands is not a proof of correctness. A reviewer cannot grant
merge authority, but a passing verdict is required for opt-in `auto` delivery.
See also the [execution model](architecture/execution-model.md).

## Contents

- [Requirements](#requirements), [model setup](#models-setup), [workflow commands](#quick-start)
- [Scout drafts](#scout-drafts), [batch jobs](#batch-jobs), [task files](#task-files), [project notes](#project-notes)
- [Project configuration](#projecttoml), [models and budgets](#model-profiles-and-budgets), [stage skills](#stage-skill-folders)
- [Policies and delivery](#policies), [isolation](#isolation), [services](#services-for-verify), [remote hosts](#remote-hosts)
- [Sandbox preflight](#trying-commands-in-the-sandbox), [comparing a run's base and head](#comparing-a-runs-base-and-head), [monitoring](#monitoring), [status contract](#status-contract)
- [Unattended operation](#running-unattended), [retries](#retrying-a-failed-run), [rework](#reworking-a-run-awaiting-merge-approval)
- [Experiments](#experiments), [Leeboard](#leeboard-optional), [troubleshooting](#troubleshooting)

## Experiments

An optional `experiment` object in `~/.helmraiser/config.json` defines a live
experiment:

```json
"experiment": {
  "name": "hub-skills-vs-none",
  "arms": {"A": {"skills": "default"}, "B": {"skills": "none"}},
  "end_pairs": 30,
  "end_at": "2026-12-09",
  "quota_brake": 0.95,
  "exclude_projects": []
}
```

```bash
helmraiser experiment start --json --data-dir ~/.helmraiser
helmraiser experiment status --json --data-dir ~/.helmraiser
helmraiser experiment stop --reason "manual stop" --json --data-dir ~/.helmraiser
```

All three commands accept optional `--json` and `--data-dir`. Without JSON they
print human-readable output. Start validates and freezes the definition in the
ledger; later config edits do not change it. There can be only one active
experiment, and names cannot be reused even after stopping. All three commands
refuse a deferred ledger upgrade, printing the ledger's upgrade-pending explanation.
Status shows only the active experiment, or `none`, with total, picked, unpicked,
judged wins and failure wins per arm, and ties. Ties count as picked, not arm wins.
JSON returns `{"experiment": <record or null>, "pairs": <counts>}`; errors return
`{"error": "message"}` with exit code 1. Stopping with none active is an error.

```bash
helmraiser experiment report [<name>] [--json] [--data-dir ~/.helmraiser]
```

Report reads the named experiment, or else the active one, or else the most recently
started. It shows:

- the experiment and its frozen arms;
- pair counts (total, picked, unpicked);
- per arm:
  - judged wins, wins by failure, and ties (a tie counts for both arms);
  - over that arm's runs in picked pairs, the median cost, minutes and iterations, and
    the count of each review verdict;
  - rework rounds on its winning runs after their pick;
- a two-sided exact sign test (binomial, p = 0.5) on judged pairs only, leaving out ties
  and wins by failure: `n`, the wins for A and B, and `p_value`, which is null with no
  judged pairs;
- one `reasons` entry per picked pair: the task, the winning arm or `tie`, how it was
  decided, the reason, the judge, and whether the pair was unblinded.

Unpicked pairs name no arm. A missing experiment or a deferred ledger upgrade exits 1.

The name must be nonblank, and arms must be exactly `A` (control) and `B`.
Each arm may be empty or contain only:

- `models`: overrides for known model profile stages, as `provider/id[:thinking]`
  strings or objects with `model` and optional `thinking`. Effective implement and
  review model IDs must differ, including profiles inherited from config; different
  thinking levels do not make the same model a different reviewer.
- `skills`: `default`, `none`, `discover`, or a single directory name existing under
  `~/.local/share/helmraiser/skill-sets/`. Paths and traversal are refused.
- `pi_rpc_implement`: a boolean.

Internally, a `GovernedRun` explicitly supplied a `RunArm` applies its model overrides
on top of the task's models, including thinking levels; unnamed stages retain their
task models. The original task and its snapshot are unchanged. Omitted arm fields
inherit the existing run behavior. Before any session starts (including on resume),
an armed run fails if its merged implement and review model IDs are equal; different
thinking levels do not avoid this check.

All sessions in that run follow the arm's skill mode:

- `default`: stage skills under `~/.local/share/helmraiser/skills/<stage>/`, then
  project skills; without the stage folder, pi discovers skills itself.
- `none`: `--no-skills`, then only the project's own skills.
- `discover`: no skill flags; pi discovers skills itself.
- A named set: sorted skill directories from the layout below, then project skills:

  ```text
  ~/.local/share/helmraiser/skill-sets/<name>/<stage>/<skill>/SKILL.md
  ```

  A missing named stage means project-only skills with `--no-skills`, never discovery.

Explicit `pi_rpc_implement` overrides (including `false`) apply only to implement
sessions, including feedback and fallback sessions; plan and review never use RPC.
One `experiment_arm` event at run start (for a pair's second run, at the claim that
records it) records the arm name, normalized overrides
and the original values replaced, even if preflight then fails. Continuation via
`GovernedRun.resume()` retains the recorded arm without emitting another arm event.

Only overrides are stored, not expanded model profiles. `end_pairs` defaults to 30
and must be a positive integer. Optional `end_at` accepts an ISO date or datetime;
date-only and naive datetimes mean UTC, and offsets are converted to UTC for storage.
An unset end date is shown explicitly. `quota_brake` defaults to 0.85 and must be
finite, greater than zero and at most one. `exclude_projects` defaults to an empty
list; nonblank paths are expanded and resolved before storage.

### Forking a task into a pair

While an experiment is active, a queued task **forks** when a worker starts it: it runs
as a **pair**, two runs of the one task, one per arm. `intake` and the queue do not
change. The fork is decided when `work` (or a worker child) is about to claim the task,
so `experiment stop`, the quota brake and the exclusions also apply to tasks that were
queued earlier.

A task does not fork, and runs as it does without experiments (one run, no arm), when:

- no experiment is active, or the ledger is still at version 11 and lacks experiment
  tables while the upgrade to version 13 is pending;
- its project is in `exclude_projects` (resolved paths are compared);
- its task file sets `experiment: false`;
- its policy is `approve-plan-first`;
- the experiment already has a pair for it that is picked, or that has a run which did
  not end as failed or aborted: a task that is queued again runs once. (An unpicked
  pair whose two runs both failed is claimed again, see
  [Retrying a pair](#retrying-a-pair).)
- the experiment's `end_at` has passed: this claim ends the experiment (see
  [End conditions](#end-conditions)).

**Quota brake.** The brake reads the `openai-codex` subscription's weekly usage
fraction (the `week` window of `status`). At or above `quota_brake`, or without a
reading, the task runs **unpaired**: one run on arm A, with its `experiment_arm` event
and no pair.

**The pair.** The run that claims the task is run X. In the same ledger transaction its
claim records run Y (status `resuming`, stage `new`), the pair (`run_x`, `run_y`,
`arm_x`, `arm_y`), Y's `experiment_arm` event and copies of X's `routing` events. Which
arm is X is a random draw per task. The worker starts Y as it starts a run handed back
to it: in the next pass of `work`, or in another worker child beside X. Y is not a
resume: it runs the whole pipeline from the start (`run_start`, no `run_resume`) with
its own arm, worktree, branch and budget. Worktree and branch names carry the task id
and the run ID, as for every run, and no arm.

Y's worktree starts from X's base branch and base commit, not from the current tip of
the base, so both arms start from the same code, and Y skips the PR base
synchronization that X already did. If X is still starting, Y waits for it to record
its base, for at most 10 minutes; then Y fails with `pair: …`. If X ended without a
worktree (for example a failed preflight), Y starts from the base's current tip.

If the experiment ended, or its pair for the task changed (a new pair, a pick, or a run
that is not over), between the decision and the claim, the claim is refused
(`experiment_changed`); the task stays queued and the next pass decides again.

**Slots and holds.** The two runs take one `max_runs_per_project` slot together and one
`max_parallel_runs` slot each. They do not hold each other on declared paths or
dependencies. The project's other tasks are held as by any nonterminal run, until both
runs are over. Before it starts a task that would fork, `work` checks the configured
models and the provider quota holds for the task under each arm that would run: both,
or only arm A above the brake.

**Task status.** While both runs of a pair are nonterminal, the task shows the
strongest of `running`, `resuming` and `awaiting_approval` among them. With one run
left nonterminal it shows that run's status, and with none the status of the run that
ended last.

**Merge approval.** One run of a pair never lands by itself: under `policy: auto` it
also parks for its merge approval, and waits for the pick.

`work --dry-run` shows a queued task as it is queued, without an arm.

### Picking a pair

A pair is decided by a **pick**: `X`, `Y` or `tie`. X and Y are the pair's blind labels.
Until the pick, the commands and the status output name a paired run by its label, never
by its arm.

```bash
helmraiser pick <task> X|Y|tie --reason "<why>" --judge "<harness/agent (model, effort)>" [--note "<why>"] [--no-deliver] [--json]
```

`<task>` is a task id (the short id or `<project-key>:<id>`) or a run of the pair,
resolved as `show` resolves it. `--reason` and `--judge` are required and recorded with
the pick; `--reason -` reads the reason from stdin.

A pick needs both arms decided enough to judge: each is either `awaiting_approval` with
a pending merge approval, or over. `pick` refuses, with exit code 1 and nothing changed,
when:

- the task or run has no pair, or its pair has a pick already;
- an arm is still under way (`starting`, `running`, `resuming`, …) or waits on a scope
  approval;
- the arm to deliver does not await its merge approval (it failed, was aborted or was
  rejected);
- `tie` is asked while only one arm awaits its merge approval.

Validation refusals exit 2 without recording a pick or rejecting either arm
(`--json`: `{"error": "…"}`). These include an invalid choice (anything other than
`X`, `Y` or `tie`, case-insensitive), a blank `--reason` or `--judge`, `--note`
combined with `--no-deliver`, or trying to deliver an arm whose last review has
severe findings without a nonblank `--note`. The severe check applies to the arm
that would be delivered, including for a `tie`. `--reason` alone does not satisfy it.

Otherwise `pick`, in this order:

1. records the pick on the pair: `pick`, `decided_by` (`judged`, or `tie`), the reason,
   the judge and the time. A pair is picked once. Each run gets a `pair_pick` event with
   its label.
2. rejects the other arm as `reject` does (worktree removed, branch kept, run `failed`
   with `rejected`), with the note `pair pick: <label> lost`. An arm that is already
   over is left as it is.
3. approves the picked arm as `approve` does: a fast-forward merge, or a pull request
   for `delivery: pr`. The approval uses `--note` if supplied, otherwise `--reason`.
   Either leaves the run
   `landed`: a `delivery: pr` run is `landed` when its pull request opens, not when it
   merges (see [Policies](#policies)).
4. prints the reveal: which arm each label was, with that arm's overrides.

To deliver an arm over severe findings at pick time, give `--note "<why>"`. To
choose it without delivering, use `--no-deliver`: step 3 is skipped, `delivered`
is `null`, and the picked arm stays `awaiting_approval` with its pending merge
approval. Then rework it or use `approve <run> --note "<why>"`
(`land <run> --note "<why>"` also works for `delivery: pr`).

`tie` delivers the cheaper arm (lower `cost_usd`), then the one with fewer iterations,
then X. The pair's `pick` stays `tie`.

Because `pick` delivers, review the chosen arm against its brief before picking, from
`diff <task> X|Y` or the [pick packet](#the-pick-packet); both stay blind. The next step
that `show <task>` and `status` print for a pair awaiting its pick says so.

`--json` prints one object: `picked`, `task_id`, `decided_by`, `reason`, `judge`,
`delivered` (the delivered label, or `null` with `--no-deliver` or a refused delivery), `winner` (`label`, `run_id`, `status`, `branch_name`,
`delivery` and `head` or `pr_url`), `loser` (`label`, `run_id`, `status`, `branch_name`,
and `worktree_removed` / `worktree_error` when `pick` rejected it), `reveal`
(`{"X": {"arm", "overrides"}, "Y": {…}}`), `unblinded` (whether [`--reveal`](#--reveal)
showed the setups before the pick), `experiment` (`name`, `status`, `end_reason`) and,
when the project has tasks that may start now, `eligible`.

`winner.status` is the run's status after the delivery, read from the ledger.
`winner.delivery` is `merge` or `pr`. A merged winner has `head` and is reported as
`X landed: run <id> → <commit>`. A `delivery: pr` winner has `pr_url` and is reported as
a pull request that was opened, not as landed:

```text
  X PR opened: run <run> → <url>
  it is not merged yet: helmraiser land <run>
```

If the delivery is refused (a dirty primary checkout, a rebase conflict, …), the pick
and the other arm's rejection stand: the output adds `error`, `delivered` is `null`,
`winner.status` is `awaiting_approval` and the exit code is 1. The picked run is then
an ordinary run awaiting merge approval: fix the cause and run `helmraiser approve
<run>` (with `--note "<why>"` if its last review has severe findings), or
`helmraiser rework <run> --rebase`.

After the pick the picked run is an ordinary run: `approve`, `rework`, `retry` and
`land` work on it, and rework rounds are counted against it.

#### `approve` and `land` on a pair

`helmraiser approve <run>` and `helmraiser land <run>` refuse a run that awaits its
merge approval as one arm of an unpicked pair, with exit code 2:

```text
this run is one arm of a pair; use `helmraiser pick <task>`
```

A scope request of an arm is approved or declined as for any run (`approve`,
`approve --paths`, `approve --decline`). The approved paths go into the task file and
the task's snapshot, which both arms share: the other arm reads them when it next
resumes. `reject` works on an arm as on any run.

#### Win by failure

When one arm ends as `failed` or `aborted` without ever reaching its merge decision (it
has no `merge_decision` event), and the other arm awaits its merge approval, Helmraiser
picks the other arm itself: `decided_by` is `failure`, the reason is
`other arm failed: <failure reason>` and the judge is `helmraiser`. It is **not**
delivered: the run stays `awaiting_approval` for the coordinator's review, and `approve`
works on it because its pair has a pick.

The check runs where a run's end is recorded: at the end of a run in `work`, when
`work` reconciles a run whose worker died, when `abort` closes a run, and when `reject`
ends one (an arm that waited on a scope approval, or for the worker). When both arms
fail, there is no pick and the pair stays undecided. An arm that was rejected at its
merge approval, or that failed after one (a rework), does not make the other win: that
is a judgement, and `pick` records it.

#### Retrying a pair

`helmraiser retry <task>` on a task whose pair is unpicked, with both arms `failed` or
`aborted`, queues the task again (`{"retried": "pair", "task_id", "status": "queued",
"previous_runs": {"X", "Y"}}` with `--json`). The task file is re-read and validated
as for any retry. When a worker claims the task, it runs as the same pair: the pair row
keeps its labels and arms and gets two new runs, each from a new worktree with the
task's full budget. The earlier runs keep their branches and are no longer the pair's
runs.

- `retry <run>` on one arm of an unpicked pair is refused, and names `retry <task>`.
- `--implement` and `--adopt-base` apply to a run, not to a pair.
- If the experiment has ended, or the quota brake is on, when the task is claimed
  again, it runs as [the fork decides](#forking-a-task-into-a-pair): once, without a
  pair. The pair then stays undecided.

#### Aborting a pair

`helmraiser abort <run-id> --project-dir <repo>` on one run of an unpicked pair aborts
both runs, and so does `helmraiser abort <task> --project-dir <repo>` with the id of the
pair's task. It prints one `run_id=<id> status=aborted` line per run. The arm without a
process is closed first, so the end of the other cannot make it win; a second run that
has not started yet is closed as `aborted: before it started`. A pair with both arms
aborted stays undecided, and `retry <task>` can run it again.

#### End conditions

- **Decided pairs.** After each pick, a win by failure included, the experiment ends
  with reason `end_pairs` when its decided pairs (judged, ties and wins by failure)
  have reached `end_pairs`.
- **End date.** When a worker is about to claim a queued task at or after `end_at`, the
  experiment ends with reason `end_at`, and the task runs without an arm.
- `experiment stop` ends it with the given reason.

Pairs that are running when the experiment ends finish, and stay pickable.

#### Pairs in the status output

A paired run's row in `status --json` and `status.json` (`running`, `resuming`,
`reworks`, and the CLI's `awaiting`, `failed` and `landed`) has a `pair` object:

```json
{"task_id": "<project-key>:<id>", "label": "X", "picked": false, "awaiting_pick": true}
```

`awaiting_pick` is true while the pair has no pick, both arms are decided enough to
judge and at least one awaits its merge approval. The top-level `awaiting_pick_count`
counts such pairs. An unpaired run's row has no `pair` key. Human `status` marks a
paired row in the approvals table (`merge (pair X)`) and prints the `pick` command for
each pair awaiting its pick.

### Blind until the pick

Until a pair has its pick, the commands, `status.json` and the widget do not say which
arm, models or skills either of its runs used. A hidden value reads `"hidden"`; its key
stays, so the JSON keeps its shape. After the pick everything is shown as for any run.

Shown throughout: the diff, the verify and evidence results, Helmraiser's review verdict
and findings, cost, minutes and iterations, and the branch and worktree names (they carry
the task id and the run ID, no arm).

A run is **blinded** while it is run X or Y of a pair without a pick. So is an earlier
run of that pair's task: a [retried pair](#retrying-a-pair) keeps its labels and arms,
and the arm of a previous run would give its label away. A run that the task gets after
the pair's runs (the task ran again without forking) is not blinded.

| Where | What a blinded run shows |
|-------|--------------------------|
| `show <run>` | `models` is `{"plan": "hidden", "implement": "hidden", "fallback": "hidden", "review": "hidden"}` and `arm` is `{"name": "hidden", "overrides": "hidden", "replaced": "hidden"}` |
| Discarded review fixes | `show` and `wait` return `discarded_fixes: []` for a blinded run, including each blinded label of a pair. Text and the run summary omit the lines. `log` keeps the event type, round number and any nulls for `review_round_abandoned` and `review_round_skipped`, but replaces other payload values with `hidden`. `clean` shows `hidden` instead of the ref name. |
| `log <run>` | The `experiment_arm`, `routing` and `provider_held` events keep their keys, with every value `hidden`. An event recorded from a pi session (`source` is `pi`) keeps its `type`, with every other value `hidden`: its messages and tool calls name the model, show its thinking and read its skills. In Helmraiser's other events the keys `model`, `models`, `provider`, `skills` and `thinking` are `hidden` (the `model` of `iteration_start` and `escalated`) |
| Failure reasons | In `show`, `wait`, the `failed` list of `status`, `report`, `compare` and the refusals of `pick`, `pick-packet` and `retry`, a model name reads `hidden`: each model of the pair's runs and of the experiment's arms, written as `provider/id:thinking`, as `provider/id`, as the bare id or as the provider. So does a path under the worker's skill folders (`skills/` and `skill-sets/`) |
| `status`, `status.json`, `caps` | They name no model per run. `spend` counts the runs of a pair whose two runs differ in a provider under the provider `hidden`: a provider's sum would tell them apart by their cost |
| `report`, `report --models` | The cost per model, and the models table, count the runs of a pair whose two runs differ in a model under `hidden` (`--by setup`: a setup of four `hidden`) |
| `compare` | A blinded run's `setup` is `hidden` for each stage |
| `attach <run>` | Refused with exit code 2: the pi session shows its model |

A pair whose two runs record the same models is summed as always in `spend`, `report`
and `report --models`: such a sum says nothing about either arm.

`experiment status` and `experiment report` count picked pairs and name no run.

Not hidden: the subscription `usage` fractions of `status` and `caps`, which gate caps
and routing and are sums over all runs; and the files of a run's directory and worktree
(`events.jsonl`, the pi sessions), which these commands do not print.

#### `--reveal`

`show`, `log` and `attach` take `--reveal`, for debugging. On a blinded run it shows the
setup (`attach` is allowed), marks the pair `unblinded` in the ledger, and prints one
line to stderr:

```text
warning: the pair of task <task> is now unblinded
```

The mark stays with the pair. It does not unblind later commands: each needs its own
`--reveal`. `pick` then reports `"unblinded": true`, and a line in its text output; the
pair's entry in the `reasons` of `experiment report` has `"unblinded": true`, and
`; unblinded` in text. On a run that is not blinded `--reveal` changes nothing.
`show --reveal` opens the ledger for writing; `show` without it only reads.

#### `wait`, `show` and `diff` by task

The task is the unit of a pair: a task reference names both runs.

**`helmraiser wait <task>`** follows the task's latest run, as for any task. When that
run is one of a pair:

- **The pair has no pick.** The pair is waited for as one. `--until attention` returns
  when both arms are settled (each awaits its merge approval, or is over), or when an
  arm awaits a plan or scope approval. `--until end` returns when both runs are over.
- **The pair has a pick**, from `pick` or by failure, before or during the wait. The
  wait is for the run that the pick chose, as for any run: it returns when that run
  awaits approval or is over, at once if it does already, and goes on while it is
  reworked or retried. A tie's run is the one that `pick` did not reject.

The `--json` object has the fields of [Waiting for a run](#waiting-for-a-run) and a
`pair` object. Without a pick, the run fields (`run_id`, `verdict`, `cost_usd`, …) are
null (`discarded_fixes` is `[]`) and `status` is the task's status; with a pick they
are the picked run's.

```json
{"state": "awaiting_pick", "picked": false, "pick": null, "decided_by": null,
 "x": {"run_id": "…", "status": "awaiting_approval", "pending": "merge", "verdict": "pass",
       "cost_usd": 0.7, "failure_reason": null, "branch_name": "…", "pr_url": null,
       "stage": null, "started_at": "…", "ended_at": "…", "discarded_fixes": [],
       "coordinator_reworks": 0, "rethink_task": false},
 "y": {"…": "…"}}
```

| `state` | Meaning | Exit code |
|---------|---------|-----------|
| `awaiting_pick` | Both arms are settled and at least one awaits its merge approval: write the packet and pick | 0 |
| `needs_approval` | An arm awaits a plan or scope approval (`x.pending` or `y.pending`; a scope request is in that label's `scope_request`) | 0 |
| `failed` | Both arms are over and neither can be delivered: `retry <task>` | 1, whatever the task's status |
| `picked` | The pair has a pick; `pick` and `decided_by` say which | The picked run's: 0, or 1 when it failed |
| `under_way` | Only with `timed_out`: an arm is still running or waits for the worker | 124 |

`x` and `y` never carry an arm name or model. Each carries its run's `discarded_fixes`,
empty while blinded. A label awaiting merge approval has
`coordinator_reworks` and `rethink_task`; for an unpicked pair, the text gives the
pair's next step rather than a rethink hint. `wait <run>` on a run of a pair waits
for that run alone, with no `pair` object.

**`helmraiser show <task>`**, when the task's latest run is one of a pair, shows the
pair's runs side by side instead of one run. `--json`:

```json
{"task_id": "<project-key>:<id>", "title": "…", "project": "/abs/repo",
 "pair": {"state": "awaiting_pick", "picked": false, "awaiting_pick": true, "unblinded": false,
          "pick": null, "decided_by": null, "reason": null, "judge": null, "picked_at": null,
          "reveal": {"X": {"arm": "hidden", "overrides": "hidden"},
                     "Y": {"arm": "hidden", "overrides": "hidden"}},
          "x": {"run_id": "…", "status": "awaiting_approval", "stage": null,
                "pending_approval": "merge", "failure_reason": null, "verdict": "pass",
                "findings": 0, "review": {"verdict": "pass", "findings": []}, "discarded_fixes": [],
                "verify": "pass", "evidence": null, "cost_usd": 0.7,
                "minutes": 12.5, "iterations": 2, "branch_name": "…", "pr_url": null},
          "y": {"…": "…"}}}
```

`state` is as for `wait`. `findings` counts the findings of the run's last review (null
before a review); `review` is that review, as in [Showing one run](#showing-one-run). `verify` and `evidence` are `pass`, `fail`, or null when no step ran;
`evidence` is `fail` when any step is not ok. `minutes` and `iterations` are the `used`
values of [Showing one run](#showing-one-run). A picked pair has `pick`, `decided_by`,
`reason`, `judge`, `picked_at` and the `reveal` of `pick`; an unpicked pair's `reveal`
is `hidden` unless `--reveal` is given. The text output is one row per field with a
column per label, then one `X: arm …` and `Y: arm …` line. Visible discarded fixes
appear under their labels, with one shared diff instruction if any ref was kept.
In JSON each label has `discarded_fixes`, empty while blinded unless `--reveal` is given.
`show <run>` shows one run of a pair as any run, with a `pair` object:
`{task_id, label, picked, awaiting_pick, unblinded}`.

**`helmraiser diff <task-or-run> [X|Y] [--json]`** prints a run's diff against its base
commit: the `diff.patch` of its run directory (written before each review), or, when
that file is absent, `git diff <base_commit>..<head_commit>` in the project, with the
run's branch as the head while it records no head commit.

- A run reference (id or unique prefix) needs no label; one is refused (exit 2).
- A task reference selects its latest run. When that run is one of a pair, `X` or `Y`
  (any case) is required (exit 2 without); for a task without a pair a label is refused.
- `--json` prints `run_id`, `task_id`, `label`, `base_commit`, `source` (`patch` or
  `git`) and `diff`. A run without a base commit or branch, or a failing `git diff`,
  exits 1.

#### The pick packet

```bash
helmraiser pick-packet <task> [--out PATH] [--json]
```

It writes the one Markdown file that a judge reads, and prints its path. The default
path is `<data-dir>/pairs/<task id slug>/packet.md`; the slug is the full task id in
lower case with every run of other characters as one `-`. `--json` prints `task_id`,
`path` and `bytes`. `<task>` is resolved as for `pick`. Writing a packet reads the ledger
only: it reveals nothing and marks nothing.

The packet holds:

- the task's title and its brief: the body of the task's snapshot, without the
  frontmatter, which can carry models;
- then for X, and then for Y:
  - the outcome (`awaiting merge approval`, or the status with its failure reason) and
    the review verdict;
  - cost, active minutes and iterations;
  - each verify step of the last verified iteration, by name, `pass` or `fail`;
  - each evidence step, by name, `pass` or `fail`, with its criteria from the snapshot;
  - the review: the reviewer's text from `review.md` without its verdict block, then
    the recorded findings and evidence checks, and why Helmraiser changed the verdict
    when it did;
  - the full diff, as `diff` prints it.

It never holds a model, a thinking level, a skill, an arm name, a run ID, a session,
branch or worktree name, or the task id (which is made of the project's path). No
output tail of a verify or evidence step is included: tails can carry paths and model
names.

- In everything about a run, the diff included, these are replaced: the two run IDs and
  their first eight characters (`<run>`), the branch names (`<branch>`), the worktree
  paths and directory names (`<worktree>`) and the data directory (`<data-dir>`).
- In what Helmraiser and the reviewer wrote (outcome, step names, criteria, review text,
  findings), also: model names and worker skill paths (`hidden`, as in
  [failure reasons](#blind-until-the-pick)), the worktree prefix of a path (removed, so
  the path is relative), the project path (`<project>`) and the home directory (`~`).
- The brief and the content of the diffs are otherwise as the task and the runs wrote
  them: a model name or an absolute path that the task itself is about stays.

`pick-packet` refuses, with exit code 1 and no file written, when the task or run has
no pair, the pair has a pick already, an arm is still under way or awaits a plan or
scope approval, or no arm awaits its merge approval (both failed).

#### `rework` on a pair

`helmraiser rework <run>` refuses a run of an unpicked pair, in any status, with exit
code 2:

```text
this run is one arm of a pair; pick first, then rework the winner (helmraiser pick <task> X|Y --no-deliver)
```

A rework would change what the pick judges. After the pick, the picked run is reworked
as any run, and its rework rounds are counted against it in `experiment report`. Human
`status` does not print its `merge rework` hint for rows that are all arms of unpicked
pairs.

## Requirements

- **Linux only.** The default `process` isolation uses bubblewrap.
- Python 3.12+ and git.
- [pi](https://github.com/earendil-works/pi) (`@earendil-works/pi-coding-agent`),
  configured with at least one provider.
- For default `process` isolation: `srt` (`@anthropic-ai/sandbox-runtime`), `bwrap`,
  `socat` and `rg` on `PATH`. See [Isolation](#isolation) for installation and
  [Troubleshooting](#troubleshooting) for readiness failures.
- `gh`, logged in, for `delivery: pr`; see [Policies](#policies).
- Optional: Docker, needed only for project `[[services]]`;
  see [Services for verify](#services-for-verify).

Helmraiser runs whatever pi is installed and has no supported version range: `work` runs `pi --version`
before it starts, fails when pi is missing or prints no version, and records the version
on every run. Cost accounting and the safety limit depend on the usage pi reports, so an
assistant message without readable usage (`input`, `output`, `cost.total`) fails the run at
once with `pi_contract: …` and pauses the whole queue (see [Troubleshooting](#troubleshooting)).
Other breaks in pi's JSON output show up as `protocol` errors. Each run also checks provider
auth for the implement model first.

## Models setup

Helmraiser ships **no model defaults**. Set the roles you need in
`~/.helmraiser/config.json` to models available through your configured pi providers:

| Command | Required model settings |
| --- | --- |
| `work` (all forms), `worker start` | `plan`, `implement`, `fallback`, `review` |
| `intake` | `intake`, only when it must propose acceptance; valid acceptance needs no model |
| `scout` | `routing.scout.model` |
| `compare` | `judge` |
| `eval review` | `review`, `judge` |

Missing settings refuse model work before a session or ledger write, listing the
missing roles (`--json`: `models_not_configured`). Task `models` and project
`[models]` overrides take precedence over config profiles. Model-free commands such
as `status`, `caps`, `queue`, `add`, `show`, `log`, `report`, `version` and approval
commands remain usable without models.

Copy and adapt [examples/config.json](../examples/config.json), a tried-and-working
November 2026 setup using an OpenAI Codex subscription and OpenCode Go—not universal
defaults. The repository-shipped [helmraiser-setup skill](../skills/helmraiser-setup/SKILL.md)
helps an agent discover your models, agree a configuration, preserve existing settings
with a backup, and check readiness. You start it yourself with `/helmraiser-setup`;
agents do not load it on their own. Its real-model test run is opt-in and requires
consent to spend. From the Helmraiser clone root, choose your agent's install command:

```bash
# Claude Code
mkdir -p ~/.claude/skills && ln -s "$PWD/skills/helmraiser-setup" ~/.claude/skills/helmraiser-setup
# pi
mkdir -p ~/.agents/skills && ln -s "$PWD/skills/helmraiser-setup" ~/.agents/skills/helmraiser-setup
```

Or start with placeholders:

```json
{
  "profiles": {
    "intake": {"model": "<provider>/<model>"},
    "plan": {"model": "<provider>/<model>"},
    "implement": {"model": "<provider>/<model>"},
    "fallback": {"model": "<provider>/<model>"},
    "review": {"model": "<provider>/<review-model>"},
    "scout": {"model": "<provider>/<model>"},
    "judge": {"model": "<provider>/<model>"}
  },
  "routing": {
    "scout": {"model": "<provider>/<model>:high"}
  }
}
```

These are placeholders, not usable IDs: replace them with actual `provider/model`
IDs. The review model must differ from the implement model. The `scout` profile
serves implementation surveys; `routing.scout.model` configures task discovery.
`routing.scout.fallback` is an optional second `provider/id[:thinking]` string;
see [Scout drafts](#scout-drafts) for how scouts pick a model.
See [Model profiles and budgets](#model-profiles-and-budgets) for the full defaults.

Run `helmraiser doctor` to check readiness. It reports a `pi auth: <profile>` row for
each profile; missing models show `not configured` without an auth check.
Models rejected by `pi auth check` make readiness fail
and the command exit non-zero. It also checks other readiness conditions, so
successful authentication alone does not guarantee readiness. When intake asks
its model and the session fails, it reports `intake session failed (...)`;
intake fails if its model is unusable. A task with an already-valid acceptance
block may skip the intake model.

## Install

```bash
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
export PATH="$PWD/.venv/bin:$PATH"
helmraiser version
```

## Quick start

The [helmraiser-tasks skill](../skills/helmraiser-tasks/SKILL.md) guides agents through writing task files, proving acceptance, queueing with intake, reviewing runs, approving, landing, reworking and retrying. From this checkout’s root, install it for Claude Code with `mkdir -p ~/.claude/skills && ln -s "$PWD/skills/helmraiser-tasks" ~/.claude/skills/`, or for pi with `mkdir -p ~/.agents/skills && ln -s "$PWD/skills/helmraiser-tasks" ~/.agents/skills/`. These use an absolute symlink target; keep the source checkout available.

```bash
# 1. Register a task file (or create a draft: helmraiser add "text" --title "…" --project <repo>)
helmraiser add ~/code/myrepo/.helmraiser/tasks/fix-parser.md

# Optional: discover draft tasks, then inspect the owner's draft list
helmraiser scout ~/code/myrepo
helmraiser drafts

# 2. Intake: check acceptance first; --check --yes queues only if the check passes
helmraiser intake ~/code/myrepo/.helmraiser/tasks/fix-parser.md --check
helmraiser intake ~/code/myrepo/.helmraiser/tasks/fix-parser.md --check --yes \
  --origin fo:/absolute/path/to/the/session.jsonl

# 3. Inspect the queue
helmraiser queue list

# 4. Run it (--once: one task; no flag: drain the queue)
#    work first reconciles orphaned runs left by dead workers
helmraiser work --once
#    or keep a worker up in the background: it runs up to 2 runs at once
#    and waits for new work (approve, retry, intake) instead of exiting
helmraiser worker start

# 5. Next morning
helmraiser report            # Landed / Awaiting your approval / Failed / Cost
helmraiser log <run>         # timeline of one run (id or unique prefix)
helmraiser log <run> --json --no-session --type verify_result \
  --type evidence_result --type review_verdict
helmraiser show <ref>        # run id, task id or unique run prefix; state and limits
helmraiser wait <ref> --json # block until owner attention or completion

# 6. Decide on runs that wait for you
helmraiser approve <run>     # rebase if needed, ff-merge into the base branch, remove worktree
helmraiser land <run>        # delivery: pr — holds, approve, CI, push into origin base, confirm
helmraiser approve <run> --note "…"  # over severe review findings
helmraiser land <run> --note "…"     # over severe review findings
helmraiser approve <run> --paths a,b  # a scope request: add (some of) its paths, resume
helmraiser approve <run> --decline --note "…"  # say no to the paths and resume with advice
helmraiser reject <run> --note "wrong approach"  # worktree + metadata removed; branch kept
helmraiser rework <run> --note "fix the minor findings"  # same worktree, worker implements again
helmraiser rework <run> --rebase  # the worker integrates the moved base and re-verifies
helmraiser retry <run>       # fix the task or leave it unchanged after a cost stop; re-verify or restart
helmraiser retry <run> --implement  # …or implement from its last verify failure, or continue after a budget stop; same restart without work
helmraiser retry <run> --adopt-base # record a host rebase onto the run's base branch, then retry
helmraiser record-landed <run> --commit <rev> --note "…"  # a failed run whose branch was merged by hand: record it landed, release its dependents
```

For `approve` (including `--decline`), `land`, `pick`, `reject`, `rework` and
`record-landed`, `--note -` reads the note from stdin, removes one trailing newline
and rejects empty or whitespace-only input.

`add --title` writes a new draft to `<repo>/.helmraiser/tasks/<slug>.md`. On a terminal, `intake`
without `--yes` or `--check` opens the merged task in `$VISUAL`/`$EDITOR`; the saved result is validated
and queued, and closing without saving cancels. Without a terminal, or with `--json`, it
prints the proposal and exits 1.
`intake --origin <kind>:<session>` records the queueing session as the review origin.
It splits at the first colon (so later colons remain in the session), accepts `fo` or
`claude-code`, and replaces any origin already in the file and ledger snapshot: the
session that queues the task owns its review. The option also works with `--propose`
and editor-based intake; an intake-model proposal cannot set or change the origin.
When manual intake queues a task or `intake --propose` saves a draft, it removes any
`queued_by` marker from the file and ledger snapshot. Earlier runs' snapshots do not change.
When queueing a task, if the ledger save fails or is interrupted, intake restores the original
file only if no one has changed what intake wrote and the ledger does not already hold the new
document. A failed `intake --propose` ledger save leaves the proposal in the file.
If the task file already has a valid acceptance block, intake does not ask the model.
Only when intake asks the model for an acceptance block does it also ask for a risk
assessment. The model is told to propose `risk: high` for authentication and permissions,
payments, data migration or deletion, concurrency and locking, security, or secrets and
sandboxing. Further high-risk areas in owner-maintained project notes also count. The model
applies these categories to what the change edits, not to words in the task description. A
change whose failure mode is a refusal, an error message or a display string is `normal`
unless it edits code in a high-risk category. The model should propose `normal` otherwise,
or `high` when unsure, with a short `risk_reason` naming the category or explaining why the
task is ordinary.

Intake keeps the owner's risk and reason if the file sets `risk`, even if the owner omitted
the reason. It drops an invalid proposed risk and its reason with a note; if only the
proposed reason is invalid, it drops just the reason with a note. Without a proposal the
file's assessment stands, and a file without `risk` stays not assessed. Intake reports
`risk: high`, `risk: normal`, or `risk: not assessed` in human output and in JSON `notes`,
with the reason in parentheses only when present.

Intake never proposes `policy: auto` unless you pass `--allow-auto`. It never proposes
`sandbox: host` either: it removes `sandbox` from every proposed step, with a note.
The intake prompt includes a project environment section with the effective setup command
(task setup overrides the project default) and sorted, merged environment variable names,
never their values. Declared services are listed by name with their sorted provided variable
names, omitting images, ports, service environment settings and provided values. When services
are declared, the prompt instructs steps to use those variables rather than start containers
or services. Verify and evidence run from the repository root after setup, with no virtual
environment activated: use worktree tool paths such as `.venv/bin/python` or the project's own
runner such as `npm test`.
The intake prompt says that verify and evidence run the project's tests and commands and
never read, grep, parse or check the existence of source files. For documentation-only
Markdown or plain-text tasks, one step may check that removed stale wording no longer
appears in the affected document; this excludes help strings and other text embedded in code.
The intake prompt also requests `$HELMRAISER_BASE_SHA` rather than literal base commit IDs, suitable step timeouts following project notes (defaults: 300 seconds for verify and 600 for evidence), only configured lint and type commands, and checks covering every part of the described change.
Verify steps and evidence criteria should describe observable results, such as outputs,
exit codes, resulting files or state, not prescribe functions, modes or callers unless the
task names them.
Intake is instructed to set `red_on_base: true` only on steps that check the task's
change against an existing file, such as that stale-text check or an assertion on current
command output, so the step must fail before the change. Each such step must name
`red_output`: short fixed text unique to the intended failure (not generic `Error` or
`FAILED`), such as an assertion message or script-generated marker.
A proposed step that still
does (it greps or reads with `grep`, `rg`, `cat`, `readFileSync`, `open` or
`Path(…).read_text()`, parses with `createSourceFile` or `ast.parse`, or runs `test -f`
on a path under `src/`, `lib/`, `app/`, `packages/` and the like, or with a source-file
suffix) is kept, with a note naming it (`task/structural.py`). Paths under
`$HELMRAISER_EVIDENCE_DIR`, build output and text files such as `README.md` do not count.
Notes are printed before the editor opens, and `--json` output carries them.

The prompt instructs the intake model to keep verify fast because it runs after every
implementation attempt: use tests covering the changed code, plus the project's lint or
type checks when code changes. Put the full test suite and its coverage gate only in
evidence, which runs once after verify passes; do not duplicate checks in both. Apart from
the full suite, propose evidence only when it can show something verify cannot, such as
rendered output after a markup or style change. Changes that render nothing should get no
screenshots or visual review.
When frontmatter supplies `size`, the task section shows `Task size: S` (or the supplied
value) before the task body; without size, no line is added. Proposed budgets for size S
should be $3, 60 minutes and 3 iterations; for M, $6, 120 minutes and
4 iterations. For L or unknown size, size the budget to the work. Preserve an existing
budget. `max_cost_usd` estimates the whole run, including reviews and fixes; going over it
stops nothing. These figures are guidance for the intake model, not validated sizes.
Owner-maintained project notes take precedence over this general guidance for verify and evidence steps, budgets and timeouts.

The intake model's pi session (tools `read`, `grep`, `find`, `ls`, in the primary
checkout) runs inside `srt` with the same read rules and network allowlist as a run
(see [Isolation](#isolation)). It may write only to a temporary session directory and
`~/.pi/agent`; its session files are then kept in `<data-dir>/intake/<id>/sessions`.
Without a working `srt`, intake refuses to ask the model unless
`isolation.intake_unsandboxed` is `true` in `~/.helmraiser/config.json`.

Before accepting with `--yes`, use `helmraiser intake <file> --check`. A fresh check uses a
throwaway worktree at the committed tip of the task's local `base:` branch (`refs/heads/<base>`).
If the task omits `base:`, it uses the project's `[defaults].base`. If no branch is selected,
it uses the primary checkout's committed HEAD. It uses the project's
[verify host](#preflight-and-acceptance-checks) when opted in, with local fallback.
Check-only never opens an editor or writes to the ledger, and leaves an already-valid file
byte-for-byte unchanged. Like other intake modes, it checks for reported status in the task
file and any existing ledger before proceeding. If intake needs a model proposal, it saves
the validated proposal as a draft without an approval stamp, even if the check fails, but
only if the source file has not changed. `--check --propose` is also check-only.
`--check --yes` queues and approves only after a successful check; on check failure it
leaves the file and ledger unchanged.

Intake prints one plain-text wait notice on stderr, even with `--json`. A fresh result
includes `check.wait`, which is `null` without a wait or records the elapsed wait in
`seconds` and the first contention `reason` and `holder` (see
[Trying commands in the sandbox](#trying-commands-in-the-sandbox)). `--no-wait` requires
`--check` (exit 2 otherwise). If a fresh check would wait, it exits 4 with the notice and,
with `--json`, an object with `error` and `busy` on stdout. It runs no check, leaves the task
file unchanged and writes no cache or queue entry, even with `--yes`.

Both `--check` and `--check --yes` reuse a passing result less than 24 hours old when
the project, base commit, ordered steps, project defaults used by the check, ordered verify
hosts and their registered endpoints, Helmraiser package tree, and inputs to `expected red`
classification match. With a verify host, the `[remote] refs` patterns and the names and
object IDs of all matching local refs must also match. The check uses the resolved setup
write roots and worktree directory for this comparison. When running from a code snapshot,
intake uses that snapshot's package tree, not the source checkout's HEAD. Intake skips
caching when it cannot identify the package tree, read the host configuration, enumerate
the refs to sync or resolve stable setup write roots. A local fallback does not write a cache
entry unless its reason starts with `ineligible:`; in that case the batch would also run
locally in a governed run. Use `--check --recheck` to force a fresh check. On a hit, human
output shows the check time and base commit; JSON reports them as `check.reused.created_at`
and `check.reused.commit`. Reused checks never wait, including with `--no-wait`. They omit
`check.host` and `check.wait` and carry no step output: `check.steps[].tail` is an empty
string for every step.

For a newly queued task with `paths:`, `intake --yes` (with or without `--check`)
appends all tracked related tests it detects if there are at most 20. A related test must use
the same language family (Python or JS/TS) and either match the source name within
the same nearest tracked package root, or import the declared source through a full
Python module path or resolved JS/TS path. Package roots are directories containing
a tracked `pyproject.toml`, `setup.py`, `setup.cfg`, or `package.json`, falling back
to the repository root when none exists. If intake finds more than 20 candidates, it
adds the 20 most relevant: direct importers rank ahead of name-only matches, then
within each group more distinct matched source files rank first. Path breaks ties.
The cut note says how many tests were left out and lists up to ten of them.
Check-only previews the same selection with `Would add related tests to paths:`
without changing scope or addition metadata. The preview is conditional: check-only
skips queue-eligibility checks, and additions require a task that is neither queued nor active
in the ledger.
Already-queued tasks (in either the file or ledger), active runs,
`--propose`, editor-based intake, and tasks without `paths:` are not auto-expanded.
Successful additions are listed in human output and recorded in
`intake.related_tests_added` in the file and queued snapshot. Queueing and check-only
JSON include `related_tests_added` (this invocation's actual additions),
`related_tests_would_add` (preview paths, conditional on ledger eligibility as explained
in `notes`), and `related_tests_count` (the full candidate count, even when the list
is cut). Lists are empty when no addition or preview occurred.

Project [`[[co_change]]` rules](#co-change-rules) have the same eligibility. Intake
appends their uncovered companion paths after the selected related tests, skipping
exact duplicates. Companions do not count toward the 20-test cap. A triggered `warn`
rule is advisory only, as are all triggered rules when intake cannot auto-expand
scope (including an active run that refuses queueing). Interactive intake shows
advisories before the editor and reports any new ones after editing. Successful
additions appear as `Added co-change paths to paths:` and are recorded in
`intake.co_change_added` in the file and queued snapshot. Re-intake keeps both scope
lists. Even when `--propose` or `--check` saves a draft and clears the old approval,
previously added paths do not become owner declarations that can trigger more rules.
Check-only reports `Would add co-change paths to paths:` without writing the added
scope or checking queue eligibility. It can still save a newly generated acceptance proposal
as described above. JSON includes `co_change_added` (paths actually added this invocation)
and `co_change_would_add` (check-only preview paths, conditional on ledger eligibility).
Each list is empty when its addition or preview did not occur.

Intake serializes the augmented task through the normal task renderer for both the
file and queued snapshot; original YAML formatting and comments are not preserved.
It still updates status, approval metadata, accepted proposal fields and an explicit
`--origin`.

A fresh check runs verify commands, then evidence commands, serially with each step's
own timeout and explicit sandbox setting. It uses the same preflight machinery as scout:
a throwaway worktree at a committed revision (not dirty working-copy content), project
setup and services, and the verify sandbox settings. No extra pi session runs
beyond intake's model when a proposal is needed. Each step reports `name: class`:
`green`, `expected red`, `sandbox`, or `fail`; failures include the diagnostic excerpt
and any sandbox hint. Exit 0 means all steps are green or expected red; otherwise it
exits 2 without queueing. A step with `red_on_base: true` is expected red only after a
completed nonzero exit whose captured output contains its `red_output` as a literal,
case-sensitive substring. Missing or mismatched markers produce `fail` with a tail
diagnostic; a task without the field still loads. Timeouts and launch failures
remain failures, and sandbox hints retain precedence. If it passes, it is `fail`: the diagnostic says
it was declared red on base but passed on unchanged code, so it cannot detect the change.
This diagnostic appears in human failure output and JSON `check.steps[].tail`.
For unmarked steps, expected red requires a known missing-target diagnostic for a
literal file mentioned in the task's paths or body that is absent at HEAD. Globs,
directory-only declarations and targets mentioned only in commands do not qualify.
The diagnostic can name the file by its repository-relative path or by its path
relative to a literal, optionally quoted, repository-relative `cd <dir>` at the start
of a command; a short path without a matching `cd` remains a failure. Pytest can append
a `::...` node ID to either path spelling.
`--json` includes a `check` object with `summary`, `error`, and normalized `steps`.

To review a proposal before queueing, use `intake --propose`: it asks the intake model as
today, writes the proposed acceptance block into the task file with `status: draft` (no
approval stamp) and registers it as a draft, without queueing. Read the file, adjust it if
needed, then `intake <file> --check --yes` checks and queues it with any applicable
related-test and co-change paths — the acceptance model is not asked again.

Every command takes `--json` and `--data-dir` (default `$HELMRAISER_DATA_DIR`, else
`~/.helmraiser`). Exit codes are 0 for ok, 1 for an error, 2 for a validation failure and
3 when the queue is paused or `land` encounters an active [Leeboard hold](#leeboard-optional).
`wait` uses its own [exit codes](#waiting-for-a-run).

## Scout drafts

Both `scout` and `drafts request` accept `--lens NAME` (default `state`);
unknown names exit 2 and list the known lenses. Each session follows one method:

- `state`: find useful tasks from project state and existing context.
- `docs`: find concrete documentation claims contradicted by code, pairing document and code lines.
- `tests`: find tests that claim protection they do not give (`False picture:`) first,
  then proven duplicates (`Duplicate:`). Propose uncovered behaviour (`Gap:`) only for
  safety, privacy or loss of data. A `False picture:` needs only its own mutation check;
  only a `Gap:` needs a second check that runs the same mutation against the whole suite.
  The tests lens requires each mutation check to prove that it applied the intended mutation
  and that the mutated code ran during the named test. Otherwise the check must exit nonzero
  without the `MUTANT SURVIVED:` marker.
  Fan-out rows that catch nothing the other rows miss are `Duplicate:` candidates and
  need the same mutation evidence as other duplicates. Strengthen existing tests in place
  and add one only if no existing test can carry the check.
- `guardrails`: find project-stated rules without enforcing checks and guards that cannot catch the violations they name.
- `cleanup`: find behaviour-preserving removals backed by repository searches showing the code has no callers.
- `housekeeping`: check state files against code and recent commits, and name the edited state files in draft `paths`.
- `findings`: check last-review findings against current code and propose drafts only for findings still open and not already recorded.

Automatic worker scouting uses per-lens settings. Requests run first, then automatic
project/lens pairs oldest due first. Ties use resolved project path; within a project,
the lens with the oldest successful finish goes first (never successful first), then
lens name. Different lenses never overlap on one project.

`helmraiser drafts settings [--json]` shows all lenses.
`helmraiser drafts settings set <lens> [--auto on|off] [--cooldown-hours N] [--json]`
writes partial ledger overrides; N must be finite and positive.
`helmraiser drafts settings reset <lens> [--json]` removes that lens's overrides.
All three commands accept `--data-dir`. JSON is `{"lenses": {"state": {"auto": true,
"cooldown_hours": 24, "source": {"auto": "default", "cooldown_hours": "default"}}, ...}}`.
Each field resolves independently: ledger, explicit
`routing.scout.lenses.<lens>.auto` / `.cooldown_hours` config, then default.
The default inherits global `routing.scout.enabled` for state (false for other lenses)
and global `cooldown_hours` for every lens. Missing globals default to true and 24.
Sources are `ledger`, `config`, or `default`; inherited globals count as `default`.
A global zero cooldown is valid; per-lens cooldowns must be positive.

`routing.scout.min_gap_hours` defaults to `1` and must be finite and positive. It is
set only in global config, with no per-lens override. The gap starts at the latest
successful scout finish in the project, regardless of lens. If HEAD is unchanged
since the selected lens's own latest successful scout, its `cooldown_hours` can
extend the wait. A changed HEAD removes that cooldown, not the project gap. With no
successful scout in the project, all lenses are due immediately. Failed scouts do
not reset the timer.

`routing.scout.max_pending_per_lens` defaults to `2` and must be a positive integer.
It blocks a lens at its pending limit in a project; other lenses can still start while
the project is below `max_pending_drafts`. A draft counts for the lens of the scout
linked to it in the ledger. Manual drafts count only toward the project cap; reported
and dropped drafts count toward neither cap. Both caps gate starts, not the number of
drafts a scout may write after it starts.

**`routing.scout.enabled` is not a global automatic veto:** an explicit per-lens
`auto` (config or ledger) can enable automation even with `routing.scout.enabled=false`.
Use queue pause to stop worker starts. Direct `scout` checks `routing.scout.enabled`
unless forced; requests bypass enablement and the timing gate. There is one pending
request per `(project, lens)`. Cancellation without `--lens` cancels every pending
lens for each project; `--cancel --lens NAME` cancels only that lens.

Reports name the lens. Human draft and scout listings show it; `scout --json`,
every row of `drafts --json` / `drafts list --json`, and every `status --json` row
in `scouts.pending`, `scouts.running`, and `scouts.recent` include `lens`.
Non-state drafts have both `scout` and `scout-<lens>` tags; state drafts are unchanged.

`helmraiser scout <repo> [--lens NAME] [--max N] [--force] [--json]` runs one read-only task-discovery
session. Without `--force`, scouting must be enabled; the repository must be a focus
project and not paused; the global queue must not be paused; the project must have no
queued task or non-terminal run (including one running, resuming, or awaiting approval);
pending drafts must be below both `max_pending_drafts` for the project and
`max_pending_per_lens` for the selected lens; and the lens must be due under the timing
rule above. `--force` bypasses those gates, including both draft caps, the timing gate,
and the global queue pause,
but not model eligibility, output validation, or the per-run cap. `--max` must be
positive, defaults to `max_drafts_per_run`, and is capped by it.

Scouts use `routing.scout.model` if usable, otherwise `routing.scout.fallback` if set
and usable. A model's provider must be a configured subscription with no active provider
hold in the ledger, manual or automatic. It also needs pacing headroom unless
`routing.scout.max_used` is set (for example, to `0.85`) and at least one window is
reported, with known usage strictly below that fraction in every reported window.
`routing.scout.max_used` is unset by default and also applies to idle scouts. Usage at
or above the threshold fails the bypass but does not override available pacing headroom.
If neither model is usable, the scout cannot start and the error names each configured
model and why it was rejected. Pending requests show `no headroom`. The scout's ledger
row records the model actually used. A quota failure holds that model's provider for
30 minutes and fails the current scout without retrying it.

`helmraiser drafts request <repo> [<repo>…] [--lens NAME] [--json]` asks the background worker to scout
specific focus projects. Every argument is normalized to its git root. Validation is
all-or-nothing: every repository must be in `routing.scout.focus_projects` and none may
be in `paused_projects`. Repeating a pending request reports `already pending` and is
not an error. `helmraiser drafts request --cancel <repo>…` cancels pending requests even
if routing configuration changed after they were made.

A requested scout bypasses only `routing.scout.enabled` and the timing gate (both the
minimum gap and unchanged-HEAD cooldown). It still needs an unpaused queue, a project
with no queued or unfinished work, room under both pending-draft caps, an eligible
scout model, and a shared `max_parallel_runs` worker slot.
Requests run oldest first. The scout child consumes its request atomically with creating
its ledger record; a worker crash before spawning leaves the request pending. A request
remains consumed if its scout fails; the failed attempt appears in status rather than
being silently retried.

Helmraiser gathers existing root and `projects/*/` state/task/status documents, 40 recent
git subjects, every ledger task title, dropped-draft reasons, `[scout] exclude` prefixes,
owner-maintained `.helmraiser/notes.md`, and optional [Leeboard context](#leeboard-optional).
The `findings` lens also gets `review_findings`: up to 40 findings from the last reviews of
landed runs with an `ended_at` in the last 14 days and code in the base branch (for PRs,
the last `land` result must be `merged`), plus each run's latest nonblank approved merge
note, with finding and approval notes truncated to 600 characters each.
Helmraiser then runs exactly one scout-model pi session under srt in a detached throwaway worktree
of HEAD, with only `read`, `grep`, `find` and `ls`; the worktree is removed afterwards.
The report is `<data-dir>/runs/<scout-id>/scout.md`. If automatic queueing considers any drafts,
its results are saved in `auto-queue.json` beside the report.

The watching worker's hourly maintenance sweep (also run on its first eligible tick)
closes in-scope running scouts as failed when their lifetime lock is no longer held.
The lock file is `scout.lock`, beside the report. For older records without a lock, the
worker waits until they are more than 24 hours old. It keeps drafts already written,
supplies a failure report if none exists, and does not retry the scout.

Verify hints accept strings or structured command objects carrying purpose, timeout and
red-on-base/output markers, with multiline commands preserved in drafts.
Invalid candidates are skipped and listed under “Rejected candidates”; malformed JSON
or non-list responses still fail scouting.
The scout directive asks the model to propose only defects or gaps that normal use reaches,
and to explain in `why` how normal use reaches each one and why it matters. Skip cases
that require contrived input, a failing disk or database write, or state no Helmraiser or
project tool produces, and cases an existing lock, check or refusal already makes safe.
Return an empty list when nothing qualifies. Confirm the premise against the code and cite
the line that shows the defect, not just where it lives. Each `evidence` entry is exactly
`file:line`, with the symbol at that line named in `why`. Set `size` by the fix needed.
In `change`, describe the wanted behaviour and what must not change, covering what each
verify hint checks. Name functions or files only to locate the defect, leaving the design
to the implementer. For test-only candidates, use mutation checks outside the worktree
without production edits. Group findings touching the same file into one candidate.

Valid non-ruling candidates become `.helmraiser/tasks/<id>.md` files with `status: draft`,
`policy: review`, `isolation: process`, size, `tags: [scout]`, and
`source: scout <scout-id>`. Drafts omit delivery and inherit the project's default,
falling back to `merge` when none is configured. Existing IDs and normalized titles are skipped. Candidates
that need an owner ruling appear only in the report.
Draft `paths` contain the candidate's files in first-occurrence order, without duplicates.
Candidates overlapping earlier accepted candidates or ledger-recorded pending drafts of
any kind are skipped, with `<id>: overlaps <other id> on <file>, <file>` in the report.
Pending declarations use normal path matching (including globs and directories); the
first conflict is chosen by pending task ID, then same-run acceptance order.

Each generated draft then receives the same acceptance proposal as `intake --propose`
and remains `status: draft` without an approval stamp or queueing. Helmraiser preflights
the draft's proposed verify steps first, then any [project verify steps](#project-verify-steps)
not overridden by name, then evidence. It runs them serially in one preflight on unchanged
committed code, using project setup and services, the verify sandbox settings, a throwaway
worktree, and each step's own timeout. Results are classified as
`green`, `expected red` (a missing path the task says it creates, or an explicitly
`red_on_base: true` step with a completed nonzero exit and its literal `red_output`
in captured output, without a sandbox hint), `sandbox`, or `fail`. Missing/mismatched
markers fail with a tail diagnostic; marked passes, timeouts and launch failures are
not expected red. Sandbox hints retain precedence.
Marked passing steps are `fail` with the same diagnostic as intake checks.
If any step, including a project verify step, is `fail` or `sandbox`, scout asks intake
once more using the original acceptance-free draft and those steps' names, commands,
and real diagnostics (the last 2,000 characters per output tail, after redaction: values
of the project and task `env` and of the variables running services provide, when six
characters or more, show as
`<redacted:NAME>`, and the password of a `scheme://user:password@host` URL as `<redacted>`). Green and expected-red steps do not trigger a retry.
The second proposal and preflight replace the first even if still failing. Intake notes
retain `re-proposed after a failed acceptance check: <step names>` from the first attempt,
also shown in the scout report. If retry intake fails, the first valid draft and preflight
remain available with `intake_failed` and the retry note. Standalone `helmraiser intake`
does not retry.
Intake and preflight take minutes, so before it rewrites a draft (and before the retry
intake) scout checks that the ledger task is still `draft` and the file is exactly what it
last wrote. If you reported, dropped, queued or edited the draft meanwhile, preparation stops
without touching it and adds `preparation stopped: the draft changed after Helmraiser
last wrote it` to the draft's intake notes, also shown in the scout report.
An intake failure is retained on the reviewable draft and does not stop later drafts.
The scout report records each proposal, intake result, and preflight result.

Set `routing.scout.triage` to `true` to judge drafts. This setting is a
boolean and defaults to `false`. When enabled, a successful `scout` that wrote at least
one draft tries triage after preparation, report writing, and recording the scout's
finish. Triage judges only that scout's drafts that are still pending. It uses one
separate read-only pi session on the project's `review` profile, in the primary
checkout, with the same isolation as intake. The prompt supplies each draft's current
text and changed files (`[]` if none, `null` if unknown), the project notes, and up to
20 recent owner decisions on the project's scout drafts with earlier triage verdicts
where available.

When the project notes have a Direction section, triage judges every draft against it.
A draft that serves none of its goals can only be `queue` if it fixes something a user
meets in normal use, a document that would mislead someone, or a test that proves nothing.
Work the Direction calls "not now" or "good enough" is `report` or `drop`.

- `queue`: the premise still holds after checking changed files and cited lines. It is a
  size `S` fix for a normal-use defect, a test that proves nothing, a test gap involving
  safety, privacy or loss of data, or docs or state drift. It is worth running now and
  does not touch sandboxing, security, locking, data, or migrations. An edit that changes
  only tests does not touch those areas, whatever behaviour the tests protect. Before
  choosing `queue`, triage establishes who hits the problem in ordinary use of the project
  as it is configured today and what they would notice. For a test that proves nothing,
  the behaviour it claims to protect answers that question, even when the product works
  correctly today. For an eligible gap, the question is who would be harmed if the
  unprotected behaviour broke.
- `report`: real work worth knowing about but not running now, such as a feature,
  refactor, larger or high-risk change, or hardening against cases normal use does not
  produce.
- `drop`: the premise is false or obsolete, the work duplicates something tracked or
  finished, or it isn't worth doing.

A missing test outside those three areas is `report`. An eligible gap must still meet
the other `queue` rules. If a draft labelled `False picture:` actually asks for a
missing test, triage judges it as a missing test and says so in the reason.

The Direction rules and the rules for tests that prove nothing or are missing take
precedence over patterns in recent owner decisions, which were made under other rules.

A real defect reachable only in a narrow timing window, through inputs nothing produces,
in code nothing calls, or behind a feature that is switched off is not worth a run now.
Triage chooses `report` if it may matter later and `drop` if it is not worth doing.

Triage records one decision and reason per draft only if the complete verdict is valid.
It does not start if the ledger has an upgrade pending, the review provider is held,
or any of that provider's subscription windows is at or above `stop_at`. It also
cannot start without a usable primary checkout, a review model, and pending drafts for
that scout. A skipped attempt prints one line on stderr and creates no triage session.
A quota error during triage holds the review provider for 30 minutes.

Triage has separate usage and session files under
`<data-dir>/runs/<scout-id>/triage/<session-id>/sessions`. A triage failure or interruption
does not change the scout's outcome, finish time, cost, drafts, or report. When a session
was recorded, `scout --json` adds `triage: {session_id, outcome}`. Triage itself only
records judgments. Unless the project opts into automatic queueing, it runs in shadow mode:
no drafts change status and the text output is unchanged.

[`helmraiser stats`](#stats) compares triage with the owner's decision from the current
ledger task. A `draft` is undecided, including a report promoted back to draft. `reported`
and reports automatically closed by Helmraiser map to `report`, with the original report
reason and time. Other `dropped` tasks map to `drop` with their stored class, if present.
Other statuses map to `queue` unless the snapshot has `queued_by: helmraiser`, which
leaves the draft undecided. A later human drop still counts. Report and drop reasons and times come from the ledger
snapshot's frontmatter. Queue time comes from `queued_at`. Missing or invalid decision
times fall back to the task's update time.

The shadow-mode bar is at least 80% agreement on **owner-decided drafts**, excluding
gate-held drafts, and zero `queue` verdicts on drafts the owner dropped as `wrong`.
Meeting this bar does not enable any action.

#### Automatic queueing of proved drafts

`routing.scout.auto_queue` opts individual projects into automatic queueing after a successful
`scout` triage session or through [`drafts auto-queue`](#managing-drafts), which a watching
worker can also start for waiting drafts. `projects` lists absolute project paths (default `[]`, off everywhere). `kinds` is a list containing `tests`
and/or `docs` (default `["tests"]`; `[]` allows neither). Documents are off by default. Nothing
enables them or opts in projects automatically.

The project must have triage on, be a focus project, have neither scouting nor queue dispatch
paused, and have a `Direction…` heading in readable, untruncated `.helmraiser/notes.md`.
`scout --force` does not bypass these gates. A draft must still match its ledger snapshot,
not have been updated since triage started, be size `S`, explicitly declare `risk: normal`,
and match one of the enabled kinds:

- **Tests:** the `tests` lens, a title starting `False picture:`, and only test filenames
  with a supported Python or JavaScript/TypeScript source suffix (e.g. `test_widget.py`
  or `widget.spec.ts`). Being under `tests/` is not enough, and filenames such as
  `tsconfig.spec.json`, `.env.test.local` and `api.spec.md` do not qualify.
- **Documents:** the `docs` lens and only `.md` or `.markdown` files. Excluded, ignoring
  case: `TASKS.md`, `CURRENT_STATE.md`, `STATUS.md`, `known-issues.md`, `AGENTS.md`,
  `CLAUDE.md`, `CLAUDE.local.md`, `SKILL.md`, and anything under `skills`, `.claude`, `.pi`,
  `.helmraiser` or `.github`.

Cited and final declared paths, including related tests and co-change additions, must name
only literal regular files at the scout commit. No globs, directories, or symlinks qualify.
Unverifiable paths hold any draft. For `tests`, these paths must also be regular files at the
current acceptance base, but changed contents do not hold the draft: the red step must still
show a missed fault on that base. For `docs`, changed paths still hold the draft: finding the
old wording does not prove that the proposed wording is still true.

A draft must have its own valid acceptance block and a `verify` step with `red_on_base: true`
and a nonblank `red_output`. Tests require `MUTANT SURVIVED:` in that same marker. A task that
could never start under enforced subscription caps stays a draft. After those checks and the
limits below, only a `queue` verdict from the draft's successful triage session lets intake
check acceptance on the current base. The whole check must pass and the declared step must
come back `expected red`. Project-default checks, evidence checks, and implicit reds don't count
as proof. Helmraiser reloads settings and rechecks eligibility before saving; a draft changed
during intake is not overwritten.

No draft queues during an active experiment or while that project has an automatic task queued,
running, or waiting for approval. Three per-project limits apply over a rolling seven days:

| Setting | Default | What counts |
|---|---:|---|
| `max_per_week` | 5 | Distinct automatic tasks queued in the window |
| `max_cost_usd_per_week` | 15 | Cumulative cost of all runs of those tasks, including retries and reworks, but not scout or triage spend |
| `max_bad_runs_per_week` | 2 | Distinct automatic runs with a failure, rejected approval, or non-mechanical rework in the window |

A pure `--rebase` and an ordinary abort aren't bad outcomes. An exact limit holds new drafts;
it does not stop a run already queued. Task and bad-run limits must be positive integers, and
the cost limit must be a finite positive number. Once queued, an automatic task has `priority: low`,
`policy: review`, `experiment: false`, `queued_by: helmraiser`, and no `origin`. Successful runs
still need merge approval; any coordinator session can review them. A valid plan or implement
scope request that would otherwise park the run fails it without asking for approval and counts
toward `max_bad_runs_per_week`. Each run's own `task.md` preserves its automatic marker even if
someone manually requeues the task later. A missing or unreadable run snapshot holds new
drafts if the run is not terminal or has an event in the seven-day window. Otherwise it is
ignored, so a run that failed before writing its snapshot cannot block the project indefinitely.
If the ledger queue date was cleared, Helmraiser recovers it from the intake approval stamps
in automatic task or run snapshots, or holds new drafts if it cannot establish the date.
Automatic queueing is not an owner decision and does not appear as one in triage history or
agreement.

For an opted-in project, `scout --json` adds `auto_queue`, a list of `{task_id, queued, reason}`
in the order the drafts were written. It is empty if nothing was considered. Text output gives
one line per result. The first refusal is shown without quoting check output or triage's reason.
A draft that passes the factual gates still reveals whether triage let it proceed (`left for a
person` otherwise); earlier refusals say nothing about the verdict. Automatic queueing does not
alter the scout or triage outcome, exit code, or scout report. This applies to worker-started
scouts too.

Both passes save each result as soon as its draft is done, updating that draft's row in
`<data-dir>/runs/<scout-id>/auto-queue.json` without replacing other rows. A row can also hold
an acceptance refusal for the same SHA-256 of the draft text. After the cheap gates pass:

- If the declared red check came back green and the other steps finished well, the reason is
  `the test already catches the fault` for tests or `the check no longer finds the fault` for
  documents. Skip the check until a cited or declared file differs between the checked commit
  and the current base. Commits that only change unrelated files do not count.
- Other check failures, including timeouts and exceptions, and failures to save after a passing
  check are remembered for 24 hours, regardless of the current base.
- A gate that refuses after a passing check, a base that moved during the check, or an interruption
  leaves no remembered refusal from that attempt. Cheap refusals before the check are re-evaluated
  on each pass. Changing the draft text invalidates either kind of remembered refusal.

A missing or malformed record means no remembered refusal; an unwritable record does not change
what the pass returns.

#### Managing drafts

Use `helmraiser drafts auto-queue <repo> [--json] [--data-dir PATH]` to reconsider scout drafts
still in `draft` whose latest triage decision is `queue`. It uses each draft's own scout and that
decision's triage session, considers drafts oldest first (by creation time, then task ID), and
stops after the first success. It never calls a model or approves, lands or drops anything.
Project-wide gates such as a paused queue, an unfinished automatic task or a weekly limit can
refuse the whole pass before any draft is prepared. If a scout or another command is already
running an automatic queueing pass for the project in that data directory, the command returns
`another automatic queueing pass is running` without waiting. A scout that encounters the same
contention records that reason for its written drafts.

A [watching worker](#running-the-queue) starts the same command in a spare slot if the project
is in scope, passes the project-wide gates, has no scout running, and has at least one draft
still in `draft` with a current `queue` decision and a scout lens enabled in `kinds`. The enabled
kind is a trigger to start the pass; it does not change the command's candidate order or checks.
The worker looks at each project at most once every 10 minutes, measured from its last look or
its last pass completion, whichever is later. It reads current settings, so opting out does not
need a restart. The cadence is kept only in the worker's memory and does not apply when you run
the command directly.

`--json` returns `{project, reason, results}`: the repository root, the pass-level reason or
`null`, and `{task_id, queued, reason}` for each draft reached. Text prints one line per result,
the pass-level reason, or `No scout draft is waiting for automatic queueing.` Refusals exit 0;
errors such as an invalid repository exit 1. Put `--data-dir` after `auto-queue`; placing it on
the `drafts` group is an error and opens no ledger.

Use `helmraiser drafts [--project P] [--all] [--json]` (or `drafts list`) to list project, ID, title, size, source,
age, kind, and the human preflight summary. Only scout drafts are listed by default;
`--all` includes manual drafts. JSON `kind` is `scout` when the snapshot source starts
with `scout`, otherwise `manual`. Drop accepts either kind. JSON also includes intake status/error, proposal,
normalized preflight steps, `task_id` (the argument `drafts drop` takes), `path` (the
absolute ledger source path), and `origin` (the
current file's `{kind, session}` mapping, or `null`). `helmraiser drafts drop <task>
--reason TEXT [--class CLASS]` keeps the file but marks it `dropped`.
`--reason` remains required. Optional classes are `wrong` (the finding is not real),
`unwanted` (real, but not worth doing), `duplicate` (already tracked, already fixed,
or the same as another draft), and `unusable` (real and wanted, but the draft needed
too much rework to queue). The class is stored as `drop_class` next to `drop_reason`
only when supplied. JSON output includes `"class"` or null; human output shows
`class=CLASS` or `class=unclassified`. Later scouts receive the reason and class
(null for missing or unrecognized stored values).

Use `helmraiser drafts report <task> --reason TEXT [--json]` to keep a draft that
isn't worth running now. It requires a nonblank reason and records `status: reported`,
`report_reason` and `reported_at` (UTC) in the file and ledger snapshot. Reported tasks
are excluded from pending listings, both pending-draft caps, and the draft counts in
`status --json` and the widget. They still block scout candidates with the same ID or title.
`helmraiser drafts list --reported [--project P] [--json]` lists reported scout and
manual tasks, with `reason` and `reported_at` in JSON.

Pending and reported listings include `stale_files` in JSON: sorted paths that changed,
`[]` if none changed, or `null` if the comparison is unavailable (including manual drafts).
Helmraiser compares the original scout candidate's evidence paths and declared files at
its recorded scout commit with the project's current committed `HEAD`. Deletions count;
uncommitted edits and paths added by intake do not. Human listings show an indented
`Changed since scout: a.py, b.py` line under drafts with changed files.

Use `helmraiser drafts promote <task> [--json]` to return a reported task to `draft`.
It records `promoted_at` (UTC), keeps the last report reason and time, and does not
run intake or queue anything. Promotion includes the same `stale_files` field in JSON or
prints the indented `Changed since scout: …` line when files changed. Like drop, report
and promote accept a full ledger `task_id` or a bare ID unique across projects, for either
scout or manual tasks.

Use `helmraiser drafts close-reported [--project P] [--dry-run] [--json] [--data-dir PATH]`
to close stale reports by hand, optionally for only one project. Put `--project` and
`--data-dir` after `close-reported`; the command refuses them before it. Set
`routing.scout.reported_close_days` to a positive integer (default `30`). Only tasks still
`reported` for strictly more than that many 24-hour days are eligible. Helmraiser skips
missing or unparseable `reported_at` values and treats timestamps without a time zone as UTC.
The watching worker checks projects in its scope on the same at-most-hourly sweep as
worktree cleanup, while the queue is unpaused. It logs closures and errors without stopping
the sweep. Both the command and the worker refresh `status.json` after closing any reports.

Closing records `status: dropped`, `drop_class: unwanted`,
`drop_reason: "reported <reported_at date> and not promoted within <n> days"`,
`dropped_at` (UTC ISO timestamp), and `closed_by: helmraiser` in the file and ledger snapshot.
The original `report_reason` and `reported_at` stay. The draft leaves `drafts list --reported`,
but its file and ledger row remain, so its ID and title still block duplicate scout candidates.

`--dry-run` is read-only. The command prints one line per result, or a JSON list (empty
when nothing matches) with `task_id`, `title`, `reported_at`, and `action`: `closed`,
`would_close` for a preview, or `error` with the message in `error`. A draft that fails to
close (for example, because its file differs from the ledger snapshot) does not stop other
closures. The command prints all results and exits 1 if any failed; invalid config exits 2.

Intake refuses reported tasks until you promote them. To accept a pending draft,
review it and run `helmraiser intake --yes <file>` as usual. If files changed, intake
shows this advisory in human output and in JSON `notes`, using the first eight characters
of the scout commit:

```text
scout draft is older than its files: <files> changed since scout commit <first 8 characters>; check its premise against the current code
```

Staleness does not prevent manual promotion or queueing.

Use `helmraiser drafts triage <scout-id> [--json] [--data-dir …]` to re-judge a scout's
still-pending drafts, independent of the triage setting, scout eligibility, and cooldown.
It replaces their previous verdicts only on success. An unknown scout ID, no pending
drafts, an unavailable ledger, or a missing review model is a refusal (exit 2).
A provider hold or `stop_at` skip prints one line on stderr, starts no session, and
exits 0. JSON gives `session_id`, `outcome`, `cost_usd`, and `counts` for `queue`, `report`,
and `drop`; a skip has a null session ID, zero cost and counts, and `outcome: "skipped"`.
Human output shows the same totals. A failed session exits 1. Manual triage never queues a draft.

Draft commands and the scout report do not print individual triage judgments or reasons.
However, every task ID returned by `drafts auto-queue` identifies a draft selected for its
`queue` verdict, even if a factual gate then refuses it. The result gives the reason for the
automatic queueing outcome, not triage's reason. See the [automatic queueing output](#automatic-queueing-of-proved-drafts)
for what opted-in projects can infer from `scout` output.

### Idle-time maintenance

Set `routing.scout.idle.enabled` to `true` to opt in, independently of
`routing.scout.enabled` and each lens's `auto` setting. The watching worker considers
idle scouts after requested and automatic scouts, using spare slots. It considers only
focus projects in its scope that aren't paused for scouting. If `routing.scout.idle.projects`
is nonempty, it also restricts scouting to the listed paths. A listed project can
override `idle_hours` or use `{}` to inherit it.

A project must have no queued task or non-terminal run, including a run awaiting approval.
The worker also waits for any in-flight child or running scout in that project.
Its HEAD must be unchanged for at least `idle_hours`, measured from when the worker
first observed that HEAD, not from the commit date. The worker keeps observing even
when slots are full, but stops observing while the queue is paused. The project must
also be below `max_pending_drafts` and have a usable scout model.

The worker marks a start before spawning the scout. A marked start spends the project's
window for that HEAD, even if the recorded scout fails. A spawn failure or a child
that exits without recording a scout releases the mark so the window can be retried.
`max_per_day` limits marked starts across all projects in a rolling 24 hours. Among the
configured idle lenses that are due and below `max_pending_per_lens`, the worker
chooses the least recently successful lens (never successful first, config order on
ties). The project gap and unchanged-HEAD cooldown still apply. An idle scout writes at most
three drafts. In an opted-in project its drafts can be queued under the same
[automatic queueing rules](#automatic-queueing-of-proved-drafts) as other scout drafts.

A successful scout among a project's first three retained idle starts sends one
notification, even with zero drafts. Failed recorded scouts count toward those three
positions, but send the usual error notice instead. Later idle scouts use the ordinary
draft notification when they write drafts. The `notify` setting and `--no-notify`
still apply. Review the drafts the same day if desired; Helmraiser does not schedule
that review.

The worker reads idle scheduling settings at startup. After changing them, run
`helmraiser worker stop` and start the worker again. Each scout child reads config afresh.

## Batch jobs

A batch job queues one-shot prompts for one exact model. It is not a task and has no
worktree, verify, review or delivery. The [worker](#running-the-queue) starts queued
jobs, one child slot each, or you can start a job manually with `helmraiser batch run`.
A worker started with `--project` neither starts nor resumes batch jobs. Project
Leeboard holds do not apply to batch jobs; provider holds and subscription caps do.

### Submit and estimate

Supply a UTF-8 JSONL file with one object per line, such as this `items.jsonl`:

```jsonl
{"id":"a","prompt":"Judge A.","system":"Return JSON.","metadata":{"rubric":"v1"}}
```

Blank lines are ignored. `id` must be a unique nonblank string and `prompt` a nonblank
string. `system` is an optional string. These three fields must be encodable as UTF-8.
`metadata` may be any JSON value whose
numbers decode to finite values. For example, submit rejects `1e400` rather than
queueing an item whose metadata cannot be written to its result. Unknown keys are
errors. Submit reports up to 20 problems with physical line numbers.

```bash
helmraiser batch submit items.jsonl --model example/judge:low --expect json \
  --max-output 25 --data-dir ~/.helmraiser --json
```

For example, if pi's store prices `example/judge` at $2 per million input tokens and
$6 per million output tokens, and the provider has no subscription entry:

```json
{
  "job_id": "batch-9bac0123",
  "status": "queued",
  "model": "example/judge:low",
  "expect": "json",
  "concurrency": 2,
  "priority": "normal",
  "items_total": 1,
  "items_done": 0,
  "items_failed": 0,
  "calls": 0,
  "tokens_in": 0,
  "tokens_out": 0,
  "cost_usd": 0.0,
  "estimate": {
    "items": 1,
    "input_tokens": 5,
    "output_tokens": 25,
    "cost_usd": 0.00016,
    "price_basis": "pi models store: example/judge"
  },
  "max_calls": null,
  "max_cost_usd": null,
  "pause_reason": null,
  "pause_kind": null,
  "error": null,
  "queued_at": "2026-12-11T12:00:00+00:00",
  "started_at": null,
  "ended_at": null,
  "items_path": "/home/me/.helmraiser/batches/batch-9bac0123/items.jsonl",
  "results_path": "/home/me/.helmraiser/batches/batch-9bac0123/results.jsonl",
  "notes": [],
  "warnings": []
}
```

`--model provider/id[:thinking]` is required. It is recorded as supplied, without
profile resolution or fallback. `--expect` may be omitted or set to `json`.
`--system-file F` supplies a job-level system prompt. An item's `system` takes
precedence, even when it is `""`.

- `--max-output N`: positive expected output tokens per item, default `500`.
- `--concurrency N`: positive, default `2`, at most `batch_max_concurrency` in the
  config (default `4`).
- `--max-calls N` and `--max-cost USD`: optional job limits; both accept zero, and
  cost must be finite. Neither changes the estimate.
- `--priority`: `critical`, `high`, `normal` (default), or `low`.
- `--out PATH`: records the expanded absolute destination only. Submit does not
  write to it.

Submit freezes the estimate along with the job. Per item, it rounds up the total
system and prompt character count divided by four and adds the expected output
count as a separate token total. It prices the item at USD per million input and
output tokens, ignoring cache rates. Prices are read from `models-store.json`
under `$PI_CODING_AGENT_DIR` (default `~/.pi/agent`), matching the exact provider
and model ID without the thinking suffix. If tiers are present, each item uses the
highest `inputTokensAbove` threshold it strictly exceeds, or the base rates if
none match. The estimate sums these item costs. If there is no usable price,
`estimate.cost_usd` and `estimate.price_basis` are `null`.

When caps are on and the provider has a subscription with dollar limits and
`stop_at`, submit checks the 5h, week and month windows in that order. It refuses
if current usage plus the estimated job cost as a fraction of the window's dollar
allowance reaches `stop_at`. An unpriced job skips this check and gets a note if
the subscription otherwise has a refusal rule. A live-only subscription or one
without `stop_at` has no projected refusal. A provider without a subscription
gets neither notes nor warnings.

`helmraiser caps off` disables refusal for the selected data dir. `--force` skips
the projected check for one submission and is recorded on the job; it does not
bypass runtime limits. Both still report usage warnings for the job's provider
at or above `warn_at` (default 0.8; `null` disables warnings). A refused job
creates neither a job row nor a snapshot.

### Manage and read jobs

All batch commands take `--json` and `--data-dir`. `JOB` is the exact `batch-` ID
returned by submit. Job objects use the fields in the example above; only submit
adds `notes` and `warnings`. Progress counters come from the ledger, not the
results file.

| Command | Behavior |
| --- | --- |
| `batch submit ITEMS.jsonl --model MODEL` | Validates, estimates, snapshots and queues a job. |
| `batch run JOB [--no-caps]` | Claims a queued job and executes its unfinished items. |
| `batch status [JOB]` | Shows one job or `{"jobs":[...]}` with all jobs newest first. |
| `batch pause JOB` | Moves a queued or running job to paused, with reason and kind `owner`. |
| `batch resume JOB [--max-calls N] [--max-cost USD]` | Moves a paused job to queued. Supplied limits replace the old ones; omitted limits stay unchanged. |
| `batch cancel JOB` | Cancels a queued, running or paused job. |
| `batch results JOB` | Prints the result file verbatim, or nothing if it is absent. With `--json`, returns `job_id`, `status`, `results_path`, `count` and `rows` in one object. `count` is the number of parsed JSON objects, not a ledger counter. |

Commands other than `run` and `results` print indented JSON without `--json`.
With `--json`, command errors are `{"error":"..."}` and refusals add `block`;
otherwise errors start with `Error: `. Exit codes:

| Code | Meaning |
| --- | --- |
| 0 | Success. |
| 1 | Operational error (including a failed result append even if the job has paused, or a malformed result line in JSON mode) or a failed job outcome. |
| 2 | Invalid input or option, or `upgrade_pending` when the ledger lacks batch tables and cannot yet upgrade. |
| 3 | Refused by `stop_at`; use `--force` to override for this job. |
| 4 | Unknown or malformed job ID. |
| 5 | The current job status does not allow the requested transition, or another invocation holds the job's execution lock. |

Under `<data dir>/batches/<job>/`, submit writes `items.jsonl` with the validated
lines unchanged and `system.txt` only when `--system-file` was supplied. Later
edits to the original inputs do not change the snapshot. `results.jsonl` is the
expected result path; submit does not create it.

### Execute a job

```bash
helmraiser batch run batch-9bac0123 --json
```

Each item starts its own unsandboxed pi call in an empty temporary working
directory, with no tools, context files, skills or saved session. The item's
`system` replaces pi's system prompt if present (even if empty); otherwise the
snapshotted `system.txt` applies if present. If neither is present, pi uses its
own system prompt.

At most the job's `--concurrency` items occupy slots. Pause or cancel prevents
new calls from starting, including retries. Calls already in flight finish.
Ctrl-C also lets in-flight calls finish and pauses the job with reason
`interrupted` and kind `system` unless the owner has already changed its status.

Before admitting a call, the executor checks these limits in order:

| Limit | Pause reason | Pause kind |
| --- | --- | --- |
| Recorded calls reach `--max-calls` | `max_calls` | `limit` |
| Recorded cost reaches `--max-cost` | `max_cost` | `limit` |
| Any current usage window reaches the provider's `subscriptions.<provider>.stop_at` | `usage:<provider>:<window>` | `usage` |

Call and cost limits count earlier invocations of the job; zero stops it before
any calls. Subscription usage is checked before the first call and refreshed at
most every 30 seconds, using the current live reading where available, otherwise
the ledger estimate, without adding the job's projected cost. Codex is warn-only
by default because its `stop_at` is unset. `batch run --no-caps` and `caps off`
skip the runtime subscription check, not the per-job limits or provider error
handling. Calls already in flight can overshoot a limit by up to `--concurrency`
calls; the cost limit is not a strict dollar ceiling. If a stop prevents a
follow-up call, the item stays unfinished and the calls already made still count.

The unfiltered worker automatically requeues `quota` and `usage` pauses once the
provider hold expires or usage falls below `stop_at`, respectively. The worker rereads
subscription settings each scheduling pass, so changes to `stop_at` apply to both
resuming and admitting jobs without a worker restart. Disabling caps also lets the
worker requeue a `usage`-paused job. Requeued jobs keep their original queue
time. If a batch child crashes without an outcome after claiming a job, or the worker
finds a running job with no live process for it, the job is paused with kind `system`.
Use `batch resume JOB` for `owner`, `max_calls`, `max_cost` and `system` pauses.
Once it is queued, the worker can pick it up or you can run it manually.

The executor recounts and skips item IDs already in `results.jsonl`, including
failed items. It trims a torn final fragment and reruns that item; damaged complete
lines fail the job. On completion, `--out` (set at submit) gets an atomic copy of
`results.jsonl`. An export error leaves the job done and its canonical results
intact.

With `--json`, `run` prints one line with `job_id`, `outcome`, `items_done`,
`items_failed`, `cost_usd` and `results_path`, or a command error. `done`, `paused`
and `cancelled` exit 0; `failed` exits 1. Without `--json`, it prints
`done ID $COST LATENCY ms` for each persisted row and a status, count and cost summary.
IDs containing control characters are escaped for display only; the JSONL retains the ID.
`items_done` counts all rows; `items_failed` counts rows with `error` or `parse_error`.

### Result rows and spend

The executor appends and flushes one JSON object per finished item:

| Field | Meaning |
| --- | --- |
| `id` | Item ID from the snapshot. |
| `model` | Exact requested `provider/id[:thinking]`. |
| `response_model` | Last call's assistant `responseModel`, or `null`. |
| `thinking` | Last call's assistant `thinkingLevel`, or the requested level (possibly `null`). |
| `raw_text` | Last call's reply, unchanged, including any fences. |
| `parsed_json` | Any successfully parsed JSON value, including `null`; only with `--expect json`. |
| `parse_error` | If both replies were unparseable, an object with `message` and `raw_texts` (both original replies). |
| `usage.tokens_in`, `usage.tokens_out` | Input and output token totals for the item's calls in the invocation that wrote this row. |
| `cost` | USD total for the item's calls in the invocation that wrote this row. |
| `latency_ms` | Duration of the last call in milliseconds. |
| `started_at` | Item start as ISO-8601 UTC. |
| `error` | `null` or `"<error_kind>: <message>"` for a failed pi call. |
| `retries` | Transient retry waits for this item: `0` to `5`. |
| `parse_retries` | Extra calls for invalid JSON: `0` or `1`. |
| `fenced` | Only with `--expect json`; true when the parsed reply came from inside a fence. |
| `metadata` | Original item metadata, only if the item provided it. |

With `--expect json`, the executor can remove a single surrounding plain or `json`
Markdown code fence before parsing. If parsing fails, it calls pi once more with
a note asking for only the JSON value. A failed pi call does not trigger a JSON
parse retry. The executor handles call errors as follows:

- A transient rate limit or overload that pi reports as a quota error keeps the
  slot occupied and retries the same prompt after the message's retry hint, or
  60 seconds if there is no usable hint. While waiting, the slot checks for an
  external pause or cancel at least every five seconds. A detected stop wakes
  retry waits without cancelling in-flight calls. After five waits, another
  transient failure produces an `error` row.
- A usage-limit error sets a 30-minute provider hold and pauses the job with
  reason `quota:<provider>` and kind `quota`. The item gets no row and can be
  retried on resume. Other calls already in flight finish.
- Other call failures produce an `error` row. Ten consecutive call-error rows
  in one invocation fail the job with the last error in its diagnostic. A
  successful row resets the count; transient waits and parse-only failures do
  not change it.
- If pi breaks the usage contract, Helmraiser pauses the queue before failing
  the running job. After fixing the issue, use `helmraiser queue resume`.

Every returned call records tokens and cost under the requested model, including
failed calls and all retries. Job `cost_usd` comes from those ledger records,
including earlier calls that did not produce a result row. Batch spend counts
toward provider spend and subscription usage. It also contributes to `report`'s
`cost.by_model` and `cost.total_usd` for the report window.

## Task files

A task is a markdown file with YAML frontmatter. The body is the brief given to the
implementer. `intake` snapshots the file into the ledger. Later edits have no effect
until you run `intake` again. The file does not have to be committed. A complete
example for a disposable repository ([first-task setup](../README.md#quick-start),
[`examples/tasks/slug-cli.md`](../examples/tasks/slug-cli.md)):

```markdown
---
id: slug-cli
title: Implement a Python slug CLI against the existing acceptance tests
project: ~/code/helmraiser-demo
status: draft
policy: review
delivery: merge
isolation: process
paths: [slug.py]
verify:
  - name: slug-behavior
    run: python3 test_slug.py
budget:
  max_cost_usd: 2.0
  max_minutes: 20
  max_iterations: 2
---
## Goal
Create `slug.py`, using only Python's standard library. Accept one text argument,
lowercase ASCII letters, retain digits, replace runs outside `a-z` and `0-9` with
hyphens and strip outer hyphens. Print the result and a newline. Empty or
punctuation-only input prints an empty line. Leave `test_slug.py` unchanged.
```

| Key | Required | Meaning |
|-----|----------|---------|
| `id` | yes | `[a-z0-9][a-z0-9._-]*`; the ledger key is `<project-slug>:<id>` |
| `title` | yes | One line |
| `project` | yes | Absolute path to the git repository |
| `priority` | no | `critical`, `high`, `normal` (default) or `low` |
| `depends_on` | no | List of bare task IDs in the same project; held until their delivered heads are in this task's local base (see [Dependency holds](#dependency-holds)) |
| `paths` | no | Allowed repository-relative POSIX globs, e.g. `["src/**/*.py", "tests/"]`; checked before verify |
| `status` | no | `draft` (default), `reported`, `dropped`, `intake`, `queued`, `running`, `awaiting_approval`, `landed`, `failed` or `aborted`; Helmraiser writes `draft` or `queued` at intake, and the [draft commands](#scout-drafts) can record `reported`, restore `draft`, or record `dropped`. Run progress after queueing lives in the ledger (`status`, `report`), not in the file |
| `policy` | to queue | `auto`, `review` or `approve-plan-first` |
| `risk` | no | Exactly `high` or `normal`; omitted means not assessed. Invalid values are refused |
| `risk_reason` | no | Non-empty text explaining the assessment; requires `risk`. Invalid values are refused |
| `origin` | no | Review origin as `{kind: claude-code | fo, session: <id>}`; `session` is a non-empty string of at most 1024 characters with no control characters |
| `queued_by` | no | `helmraiser` marks a task queued automatically by a scout; manual intake removes this field when queueing a task or saving a proposed draft |
| `plan` | no | `true` runs the `plan` profile before implementation without waiting for plan approval; default `false` |
| `experiment` | no | `false` keeps the task out of the active [experiment](#experiments): it runs once, with no arm; must be a boolean, default `true` |
| `delivery` | no | `merge` (default) or `pr`; new PR runs safely synchronize the base from its configured upstream (see [Policies](#policies)) |
| `base` | no | Local branch from which to create the run worktree and target delivery; defaults to the primary checkout's current branch; PR synchronization never resets an ahead/diverged base |
| `isolation` | no | `process` (default), `none` or `vm`; intake keeps the file's isolation unless the proposal is stronger |
| `verify` | to queue | List of `{name, run, timeout, sandbox, red_on_base, red_output}` (`red_on_base` is an optional boolean, default false; optional `red_output` must be a non-whitespace string and is allowed only with `red_on_base: true`; timeout defaults to 300 s); a bare string is also accepted. See [Project verify steps](#project-verify-steps) for additional steps. |
| `evidence` | for `auto` | List of `{name, run, artifacts, criteria, timeout, sandbox, red_on_base, red_output}` (`red_on_base` is an optional boolean, default false; optional `red_output` must be a non-whitespace string and is allowed only with `red_on_base: true`; timeout defaults to 600 s); commands write into `$HELMRAISER_EVIDENCE_DIR`. Both red fields affect base acceptance checks only, never implementation-run success criteria (also true for verify) |
| `models` | no | Per-task profile override, e.g. `implement: provider/id:thinking`; overrides the project's `[models]` and the config's `profiles` |
| `budget` | no | Per-task override of the whole-run cost estimate (`max_cost_usd`) and active time and iteration limits (`max_minutes`, `max_iterations`) |
| `setup` | no | Shell command run in the fresh worktree; a retry restart re-runs it unless the same command's latest attempt passed |
| `env` | no | `KEY: value` for every pi session and verify/evidence command |
| `tags` | no | Free-form |

`paths`, when declared, must be a non-empty list of non-empty relative patterns:
absolute patterns and literal `..` segments are rejected at `add`/`intake`.
Matching is case-sensitive: `*` and `?` stay within one path segment; a complete
`**` segment matches zero or more segments. A trailing `/` permits all descendants
of that directory (not a file with the directory's name). Other punctuation is
literal. Optional `.` and empty separator segments are normalized for matching
only. Intake preserves the owner's patterns, order and duplicates unchanged.
Omitting `paths` leaves scope unrestricted and preserves existing run behavior.
Intake adds a note (`notes` in `--json`), never an error, for each existing project
file with an extension that a verify command names outside `paths`: `verify runs X,
which is outside paths: add it if the change needs to edit it`.
Intake also adds an advisory note (`notes` in `--json`), never an error, when
the cost estimate (`budget.max_cost_usd`) is $20 or more, suggesting smaller tasks linked
with `depends_on`.
Intake also adds one note listing tracked files and directories named in the body
that `paths` does not cover. Fenced code blocks count; URLs do not. The appended
`## Project notes (` section through EOF is excluded. A standalone `Evidence:` line
and its following list are excluded until a blank line or Markdown ATX heading
(one to six `#` characters followed by whitespace or end of line); that heading is
checked normally. There is no body note when `paths` is omitted or the project is not a git repository. The note is
advisory and does not change the declared paths.
Intake detects tracked tests outside `paths` that import or are named after in-scope
JS/TS or Python source files. New queueing through `--yes` appends all candidates
when there are at most 20. Above the cap it appends the 20 most relevant: direct
importers first, then name-only matches; within each group, more distinct matched
sources rank first, then path. The cut note gives the number left out, and
`related_tests_count` in JSON still reports the full detected total. Check-only
previews the same selection without inspecting ledger eligibility; other modes
remain advisory. The detector can miss indirect, inventory, golden and fixture
tests; authors still need to grep for them.
Added test files participate in the scheduler's disjoint-paths check and the
`task-paths` scope gate just like owner-declared paths. Shared tests can therefore
serialize previously disjoint tasks, and the gate permits the whole test file.
Implementer scope prompts mark recorded additions as permitted scope, not required
edits: update only what the requested behavior forces, keeping assertions at least
as strict. Custom verify path guards and the SCOPE request mechanism are unchanged.

For ordered tasks, set owner-controlled dependencies in frontmatter:

```yaml
depends_on: [compose-network, compose-services]
```

Omitted or `[]` means no dependencies. IDs must match the task ID pattern; a
self-dependency is rejected at `add`/`intake`. Unknown IDs may be added later.

To be queued, a task also needs an existing git repository and a reviewer model that
differs from the implementer.

Every setup, verify and evidence command runs under `bash -o pipefail` and sees
`HELMRAISER_RUN_ID`, `HELMRAISER_WORKTREE`, `HELMRAISER_EVIDENCE_DIR` and
`HELMRAISER_BASE_SHA` (the recorded base commit), plus the task's `env`.
Verify steps should diff against `$HELMRAISER_BASE_SHA` rather than a local branch.
With `isolation: process`, setup, verify and evidence commands run inside `srt`
(see [Isolation](#isolation)). Setup has its own sandbox settings (package cache, registry access); an
explicit setup or step `sandbox: host` runs outside, which only a project with
`require_approval = true` allows.

**Failure output.** A passing step records the last `verify_tail_lines` lines of its
output. A failed verify step, or an evidence step that is not ok, records an excerpt of
the whole output instead, at most `verify_excerpt_lines` lines and
`verify_excerpt_chars` characters. First come the lines that look like test failures
anywhere in it, each with some context: TAP `not ok` and its YAML block, node:test `✖`
and `failing tests:`, vitest/jest `FAIL`, `●`, `×` and error headers, pytest failure
sections, `E` lines and `FAILED` lines, Python tracebacks. They take at most three
quarters of the caps. Then come the runner's totals (`# tests`, `ℹ fail`, pytest's
final line, `Tests  …`), then the tail. Kept lines stay in output order, and each cut
span reads `… N lines omitted …`. With no failure match the excerpt is the tail alone.
The full output goes to `logs/` in the run directory, and the feedback to the
implementer (and the review prompt, for evidence) names that file. The patterns are in
`src/helmraiser/loop/excerpt.py`.

**Environment hints.** Such a step also records `hints`: the known sandbox and
environment signatures that `helmraiser preflight` recognises (see
[Trying commands in the sandbox](#trying-commands-in-the-sandbox)), found anywhere in its
full output (`src/helmraiser/loop/hints.py`). A refused connection to a loopback port
gets a hint unless one of the run's `[[services]]` provides that port; the other hints
describe srt's policy and apply only to a step that ran inside srt. The implementer's
feedback lists them under `## Environment hints`, with the advice that code cannot
supply a missing service or permission and that it should answer `BLOCKED:` with the
reason rather than spend iterations on one. `summary.md` shows each step's hints under
its line in `Last verify` and `Evidence`, and a failed run's hints as `- environment
hint: …` lines after its failure reason; `work` prints them under the step's line.
`status --json` gives each failed row `hints`, those of the run's last verify results.

**Environment.** Runs do not inherit the worker's environment as is
(`src/helmraiser/isolation/environment.py`):

- Setup, verify and evidence commands get the worker's environment without
  secret-shaped names: `SSH_AUTH_SOCK`, `SSH_AGENT_PID`, `GPG_AGENT_INFO`, `CLAUDECODE`,
  `DBUS_SESSION_BUS_ADDRESS` (the desktop keyring), `DISPLAY`, `WAYLAND_DISPLAY`, and
  any name that matches, ignoring case, `*TOKEN*`, `*SECRET*`, `*PASSWORD*`,
  `*PASSWD*`, `*_KEY`, `*APIKEY*`, `*API_KEY*`, `*CREDENTIAL*`, `CLAUDE_*`,
  `ANTHROPIC_*`, `OPENAI_*`, `GH_*`, `GITHUB_*`, `AWS_*`, `GOOGLE_*`, `AZURE_*`,
  `CLOUDFLARE_*` or `CF_*`.
- pi sessions (and the `srt` that wraps them) get only `PATH`, `HOME`, `USER`,
  `LOGNAME`, `SHELL`, `LANG`, `LANGUAGE`, `LC_*`, `TERM`, `TZ`, `TMPDIR`, the XDG base
  and runtime directories, `NODE_OPTIONS`, `NODE_EXTRA_CA_CERTS`, `SSL_CERT_FILE`,
  `SSL_CERT_DIR`, the HTTP proxy variables and pi's own `PI_CODING_AGENT_DIR`,
  `PI_PACKAGE_DIR`, `PI_OFFLINE`, `PI_SKIP_VERSION_CHECK`, `PI_TELEMETRY` and
  `PI_CACHE_RETENTION`, plus [Leeboard's optional environment](#leeboard-optional).
  Provider API keys are not passed; pi uses `~/.pi/agent/auth.json`.
- Both command and pi-session environments remove `VIRTUAL_ENV`, `VIRTUAL_ENV_PROMPT`
  and `PYTHONHOME`, plus every exact PATH entry matching the inherited
  `<VIRTUAL_ENV>/bin` or the directory of `sys.executable` when the worker interpreter
  is in a venv (`sys.prefix != sys.base_prefix`). Other PATH entries keep their order.
  Bare Python must not silently use the worker's editable install instead of worktree
  code. Select the project interpreter explicitly, for example `.venv/bin/python` or
  `export PATH="$PWD/.venv/bin:$PATH"` inside commands.

The output of verify and evidence steps goes to the coding and review models as written, so do not
give those steps a real credential or the address of a remote database.

Both environments then add the `HELMRAISER_*` variables and the task's `env` merged over the project's
`[defaults.env]`. Naming a variable there is the opt-in for anything stripped or not on
the list, for example `GH_TOKEN = "$GH_TOKEN"` or `JAVA_HOME = "$JAVA_HOME"` (values are
expanded from the worker's full environment). Explicit `PATH` or `VIRTUAL_ENV` overrides
are preserved too. `helmraiser doctor` lists stripped variable names, never their values,
plus the stripped PATH entries.

## Project notes

A repository may keep owner-maintained sandbox and project lessons in
`.helmraiser/notes.md`. It is local and ignored with the rest of `.helmraiser`; it is not a
committed task requirement or a way to bypass the sandbox settings. Helmraiser reads it in its
host process, refuses symlinks in the path, and caps content supplied to models at 8
KiB.

The notes constrain scout discovery and verify hints, are appended to generated drafts,
constrain intake's proposed verify and evidence commands, and reach implement, plan and
review directives. If the identical notes text is already in a task body, Helmraiser does
not duplicate it. `helmraiser doctor [repo]` reports whether the file exists and its full
byte size.

For example:

```markdown
# Sandbox and project lessons

- The `tsx` CLI opens Unix sockets blocked by srt. Use
  `node --import tsx --test ...`, not `tsx --test` or npm scripts that call it.
- Keep commits Biome-clean; run Biome explicitly before committing with `HUSKY=0`.
- Tests, verify, and evidence must make no external calls.
```

## `project.toml`

Per-repository defaults live in `<repo>/.helmraiser/project.toml`. A task's own `setup`
replaces the project default, its `env` is merged key by key over the project's, and its
`delivery` and `base` override the corresponding project defaults. Values may reference
`$HELMRAISER_WORKTREE` and the other `HELMRAISER_*` variables.
Unknown keys are rejected with an error naming the key.

By default, run worktrees live outside the repository at
`<worktree_root>/<repo-name>-<hash>/worktree-<id>-<run>`, with adjacent `<run>.json`
metadata. The hash is the first 12 hexadecimal characters of SHA-256 of the resolved
repository path, keeping same-named repositories separate. The global `worktree_root`
key in `config.json` defaults to `null`, meaning `$HELMRAISER_DATA_DIR/worktrees`
(default `~/.helmraiser/worktrees`). A configured string expands environment variables
and `~`; relative roots resolve from the current working directory. Set it, for example,
to `/data/helmraiser-worktrees` when pnpm's package store must share that filesystem.

An optional project `worktree_dir` overrides the global root and repository suffix
entirely. It expands environment variables such as `$HOME`; relative paths resolve
from the repository. Use it for projects whose package store needs a different
filesystem. Keeping worktrees external also avoids nested-checkout failures in repo
scanners and projects whose tests reject a nested `.git`. Project state
(`.helmraiser/state.db`), tasks and `finalize.lock` stay in the repository.
See [`examples/project.toml`](../examples/project.toml):

```toml
# Optional concurrency opt-in; top-level, not a task default (global default: 1).
max_runs_per_project = 2

[defaults]
setup = "python3 -m venv .venv && .venv/bin/pip install -q -e '.[dev]'"
# Optional same-filesystem package-store override:
# worktree_dir = "/data/helmraiser-worktrees/my-project"
delivery = "pr"
base = "programme/x"
# Reject policy: auto during intake, queue validation, and work dispatch.
require_approval = true

[setup]
# npm/pip caches are automatic in sandboxed setup. Extra tool write roots only:
write = []
allowed_domains = ["pypi.org", "files.pythonhosted.org"]
# sandbox = "host" # unconfined; requires defaults.require_approval = true

[sandbox]
# Relative paths are denied in both the primary checkout and each run worktree.
deny_read = ["secrets", "~/private"]

[scout]
# Repository-relative path prefixes that scouts must not propose touching.
exclude = ["projects/legacy"]

[remote]
# Optional: copy matching local refs to the remote host mirror.
refs = ["refs/remotes/origin/release/*", "refs/tags/*"]

# Optional: override the model profiles for this project's tasks.
[models]
implement = "opencode-go/deepseek-v4.1-flash:medium"
fallback = "openai-codex/gpt-6.1-sol:high"

[defaults.env]
PYTHONDONTWRITEBYTECODE = "1"
```

`[defaults] require_approval = true` rejects tasks with `policy: auto`: `intake` refuses
such a task file before asking the intake model, ignores `--allow-auto` for other tasks
(with a note), and `work` skips an auto task that is already queued.
It is also what allows a verify/evidence step, or `[setup]`, to say
`sandbox = "host"`; without it project loading or task validation fails. Unconfined
setup is marked by a `step_unconfined` event, `setup_sandbox: "host"` in the outcome,
and `ran unconfined (sandbox: host)` in `summary.md`.

`[remote] refs` defaults to an empty list. Each entry must be a valid Git ref pattern
starting with `refs/remotes/` or `refs/tags/` and ending in `/*`, with exactly one `*`.
A pattern that matches no local refs is valid. See
[Batch placement and results](#batch-placement-and-results).

The `[models]` table sets this project's profile defaults. Keys are profile names
(`intake`, `plan`, `implement`, `fallback`, `review`, `scout`, `judge`) and values are
`provider/id[:thinking]`. Precedence is a task's own `models:` block, then the project's
`[models]`, then the config's `profiles` (with the built-in defaults under them). Project
models are defaults, not explicit task choices, so dispatch routing treats a task without
its own `models.implement` as routable. An unknown key fails the load and names the key,
and the reviewer must still differ from the implementer after resolution.
For process isolation, `[sandbox] deny_read` adds read-denied paths while retaining
Helmraiser's built-in denials. Relative entries apply beneath both the primary checkout
and the run worktree; absolute and `~` entries are used as specified. A relative entry
(here or in the config's `isolation.deny_read`) that matches a file tracked in the
repository makes that file read as missing or empty inside srt, so pi could commit its
deletion. At run start `work` checks the entries with `git ls-files` in the primary
checkout; a match records a `sandbox_tracked_deny` event and a warning in the run's
`summary.md` and output, and the run goes on. `doctor` reports such entries for the
current repository.

If `setup` fails, the run fails with `setup: exit N: <last output line>`. When a simple
command failed during setup, the reason instead reads `setup: exit N (last failed command:
<command>) — <last output line>`; an ERR trap records the last failed command, which is
not necessarily the one that ended the script. The full setup tail stays in the
`setup_result` event and in the run's `summary.md`. Its default timeout is 600 s.
For a non-timeout failure inside srt containing `EROFS` or "read-only file system"
(case-insensitive), the reason uses the first matching output line instead of the last,
with the existing detail cap. The event and summary also show a hint to add the directory
to `[setup].write` or point the tool's cache at `/tmp`. Unconfined setup, timeouts and
unrelated failures keep their existing reasons and get no such hint.
`[setup].write` paths expand environment variables and `~`; relative paths resolve from
the primary repository. They add write roots only, not read carve-outs. Omitted
`allowed_domains` defaults exactly to `registry.npmjs.org`, `pypi.org` and
`files.pythonhosted.org`; an explicit empty list disables setup network access.

Process-isolated setup inside srt automatically uses Helmraiser-owned caches at
`<data-dir>/setup-cache/<project_slug(project)>/npm` and `/pip`. Before setup starts,
Helmraiser creates the cache directories and missing parents on the host with mode `0700`.
It defaults `npm_config_cache` and `PIP_CACHE_DIR` independently only when absent from
the setup environment: project/task overrides and inherited worker values (even empty
values) win. Only this project's cache root is added to setup's readable and writable roots;
the rest of the data dir remains denied. No registry domains are added.
Pi sessions, verify and evidence get no automatic cache variables or cache access.
`[setup] sandbox = "host"` and `isolation: none` do not prepare these caches.

pnpm's store is **not** managed. Choose a directory on the worktree's filesystem,
set `npm_config_store_dir` in `[defaults.env]`, and list it in `[setup].write`.
`helmraiser doctor` warns when the store is on another filesystem than the worktrees,
is missing from `[setup].write` for sandboxed setup, or is not named while setup runs
pnpm. For example, if `/data` also holds the worktrees:

```toml
[defaults.env]
npm_config_store_dir = "/data/.pnpm-store"

[setup]
write = ["$npm_config_store_dir"]
allowed_domains = ["registry.npmjs.org"]
```

### Project verify steps

Use `[[verify]]` for checks shared by the project's tasks:

```toml
[[verify]]
name = "import-weight"
run = ".venv/bin/python -m pytest -q --no-cov -p no:cacheprovider -m import_weight"
```

Each entry needs a non-blank string `name` and `run`. Names must be unique within the
project list; `task-paths` is reserved for the path scope check. `timeout` is a positive
integer in seconds (default 300). Project steps always run sandboxed: `sandbox` is refused,
even `"host"` with `require_approval`, because they run after a task's steps in the same
checkout and would otherwise run unconfined whatever a model-written step left there. Unknown
fields, including `red_on_base` and `red_output`, are rejected.

A task's own verify steps come first, followed by the project steps in declaration order.
A task step with the exact same name (case-sensitive) replaces the project step and keeps
its position in the task's list. A queued task still needs at least one step of its own.
`intake` still proposes and saves only the task's own steps. The runner reads the project
steps when it builds the run, not from the task snapshot.

`intake --check` and scout acceptance checks run this effective verify list, then evidence.
Changing the effective list invalidates cached intake passes, including changes to its order.
Standalone `preflight` still runs only the commands explicitly supplied to it.

### Co-change rules

Use `[[co_change]]` for companions the related-test detector cannot see. For example,
a workflow `.yaml` change brings its hash-pin test into scope. For citation files, matching
by path would add more wrong paths than right ones, so use an advisory instead:

```toml
[[co_change]]
when = "workflows/*.yaml"
add = ["tests/test_workflow_pins.py"]

[[co_change]]
when = "docs/citations/*.md"
add = ["tests/test_citations.py"]
mode = "warn"
```

- `when` is one required repository-relative pattern in the `paths:` dialect:
  `*` and `?` match within a segment, `**` as a whole segment crosses directories,
  and a trailing slash matches descendants. A rule triggers if a tracked file
  matches both `when` and the task's declared paths, or if a declared entry with
  no `*` or `?` matches `when` itself (for instance, a new file).
- `add` is a required non-empty list of relative `paths:` entries. Absolute paths,
  `..` segments, and entries naming sandbox write-protected paths are rejected,
  even in `warn` rules. An entry is covered if it equals a declaration or if it
  has no `*` or `?` and matches the declared patterns. Intake does not infer glob
  coverage: an uncovered glob is appended as written, not expanded.
- `mode` is `add` by default, or `warn` to report the configured companions without
  adding them. Other keys and mode values are rejected.

Intake evaluates rules in file order against the owner's declared paths. Neither current
additions nor entries stamped as previously added by intake can trigger another rule.
Previously added paths still count as coverage. Use `intake --check` to preview
additions and see advisories.

## Model profiles and budgets

`~/.helmraiser/config.json` (or `$HELMRAISER_CONFIG_DIR/config.json`) is created on
first use. If the file cannot be parsed as a JSON object, Helmraiser stops the
operation with an error naming the file and leaves it unchanged instead of
resetting it to defaults. Fix or remove the file. Helmraiser saves this file
atomically.

Fresh configurations contain no model IDs and `"subscriptions": {}`: no subscription is
metered or fetched live unless named under `subscriptions`. Missing keys are filled
in on load. The subscription block below is an opt-in example, not a default;
the other settings show the defaults.

`opencode-go` and `openai-codex` are known templates. `"opencode-go": {}` supplies
the complete Go limits table, window shares, resets and other template settings;
Codex supplies live-only settings. Explicit values override template keys, including
whole nested dictionaries.

```json
{
  "profiles": {
    "intake":    {"thinking": "high"},
    "plan":      {"thinking": "high"},
    "implement": {"thinking": "high"},
    "fallback":  {"thinking": "xhigh"},
    "review":    {"thinking": "high"},
    "scout":     {"thinking": "high"},
    "judge":     {"thinking": "high"}
  },
  "budget": {
    "max_cost_usd": 5.0, "max_minutes": 90, "max_iterations": 4
  },
  "run_cost_ceiling_usd": 50.0,
  "subscriptions": {
    "opencode-go": {},
    "openai-codex": {}
  },
  "routing": {
    "target": 0.95,
    "margin": 0.02,
    "ramp_hours": 24,
    "scout": {
      "enabled": true,
      "focus_projects": [],
      "paused_projects": [],
      "max_pending_drafts": 3,
      "max_pending_per_lens": 2,
      "max_drafts_per_run": 3,
      "cooldown_hours": 24,
      "min_gap_hours": 1,
      "model": null,
      "triage": false,
      "auto_queue": {
        "projects": [],
        "kinds": ["tests"],
        "max_per_week": 5,
        "max_cost_usd_per_week": 15,
        "max_bad_runs_per_week": 2
      },
      "idle": {
        "enabled": false,
        "idle_hours": 6,
        "max_per_day": 6,
        "lenses": ["docs", "tests", "cleanup", "housekeeping"],
        "projects": {}
      }
    },
    "plan": {"enabled": false},
    "implement": {"enabled": false, "codex_headroom": 0.15}
  },
  "intake": {"avoid_models": []},
  "verify_tail_lines": 120,
  "verify_excerpt_lines": 300,
  "verify_excerpt_chars": 30000,
  "review_feedback_rounds": 1,
  "first_model_time_share": 0.6,
  "plan_time_share": 0.25,
  "review_min_minutes": 10,
  "notify": true,
  "max_parallel_runs": 2,
  "max_runs_per_project": 1,
  "max_preflight_checks": 2,
  "worker_poll_seconds": 30,
  "base_sync_interval_seconds": 300,
  "worker_exclude_projects": [],
  "worker_restart_on_code_change": true,
  "pi_bin": "pi",
  "pi_rpc_implement": false
}
```

- **Scout fallback.** `routing.scout.fallback` is an optional `provider/id[:thinking]`
  string with no default. It is tried only when `routing.scout.model` is unusable.

- **Scout automatic queueing.** `routing.scout.auto_queue` sets opt-in projects, eligible
  kinds and rolling weekly limits. See [Automatic queueing of proved drafts](#automatic-queueing-of-proved-drafts).

- **Idle scout eligibility.** `routing.scout.idle` configures the worker's
  [idle-time maintenance](#idle-time-maintenance), separately from ordinary scouting.
  - `enabled`: boolean, default `false`, independent of `routing.scout.enabled` and lens `auto`.
  - `idle_hours`: finite positive number, default `6`. Age is measured from when the
    ledger first observed the current HEAD, not from the commit date.
  - `max_per_day`: positive integer, default `6`. The gate counts marked starts across
    all projects in the preceding 24 hours. A marked start uses the project's window
    for that HEAD even if the scout fails.
  - `lenses`: non-empty list of distinct known lenses, default `["docs", "tests", "cleanup", "housekeeping"]`.
    `findings` is known but not in the default list; add it here to use it when idle scouting
    is enabled. Among due lenses below `max_pending_per_lens`, one with no successful scout
    goes first, then the least recently successful; ties follow list order. The project gap
    and unchanged-HEAD cooldown still apply. Ordinary `auto` is off by default for `findings`;
    `helmraiser drafts settings set findings --auto on` enables it.
  - `projects`: a map of non-empty project paths to `{}` or an `idle_hours` override
    (the only allowed key, with the same validation as the default). Paths expand `~`
    and are resolved. The default `{}` allows all focus projects; a non-empty map
    restricts scouting to the listed focus projects.

  The queue must be unpaused and the project must be unpaused for scouting, with no
  queued task or non-terminal run. Both pending-draft caps and scout model eligibility still apply.

- **Implement transport.** `pi_rpc_implement` (default `false`) runs implement-stage
  pi sessions over RPC when enabled; steering is not yet available.

- **Intake model guidance.** Global `intake.avoid_models` is a list of model-ID
  patterns, default `[]`. A non-empty list adds prompt guidance naming those entries;
  it is not an enforced model-selection filter.

- **Worker settings.** `max_runs_per_project` (default 1) limits nonterminal runs per
  project (the two runs of an experiment's pair count as one); a top-level setting of
  the same name in `project.toml` overrides it. Both values must be positive integers.
  `max_parallel_runs` limits new starts by the long-running worker (`work --watch`,
  `worker start`): it counts child processes plus one for each live preflight check.
  `max_preflight_checks` (positive integer, default 2) caps running preflight checks per
  data directory. With both limits at their defaults, two checks occupy both worker slots;
  raise `max_parallel_runs` to start runs alongside them. `--max-parallel N` overrides
  `max_parallel_runs` for one invocation. `worker_poll_seconds`
  is how often it re-checks the queue while nothing is eligible. `base_sync_interval_seconds` (default 300) independently limits attempts
  to synchronize dependency-held PR bases per (project, local base branch), including
  failed or skipped attempts. Its cooldown lasts for the supervisor's lifetime.
  `worker_exclude_projects` lists repositories that `work` without
  `--project` leaves alone (foreground and background alike), for a project whose runs
  another session drives with its own `work --project <repo>`. Paths match the task
  files' `project` with `~` expanded. An explicit `--project` wins over the list.
  `worker_restart_on_code_change` (`true` by default) lets `work --watch` restart itself
  when a commit changes Helmraiser's code (see [Running the queue](#running-the-queue)).

- **Escalation ladder.** The implement model gets `max_iterations` verify iterations in
  one pi session. With a different fallback configured, its sessions are capped at the
  first `first_model_time_share` of the run (0.6 by default). A timeout or exhausted time
  share preserves partial work in a commit and escalates. Helmraiser also escalates when
  the iterations run out. The fallback gets a fresh session, the failure history and
  half the iterations. If those also run out, the run fails with `verify_exhausted`.
  After verify passes, a parsed review with findings ordinarily triggers a half-size fix
  round on the current implement model only if it has a severe finding, an `uncertain`
  or forced verdict, or an explicitly unmet evidence check. `review_feedback_rounds`
  bounds these rounds (default `1`); set it to `0` to disable review feedback. Only
  remaining severe findings can trigger the ordinary review escalation to a different
  fallback model.
- **Pool review fixes and rework.** For a run selected from the pool that has not yet
  escalated, the first eligible feedback round goes to its fallback (if different) in
  a fresh session (`<run>-implement-2`) with half the iterations, rounded up. If a prior
  escalation used session 2 before `retry --implement`, Helmraiser moves its transcript
  to `<run-dir>/sessions-before-iteration-<n>/` before starting the fix under the same ID.
  The fallback fixes the findings and simplifies the run's diff where behaviour is
  unchanged, then Helmraiser re-reviews.
  Minor-only findings qualify by default; `fix_minor: false` keeps the ordinary triggers,
  and `review_feedback_rounds: 0` disables feedback here too. The `escalated` event records
  `reason: pool_review` and the summary says “escalated to fallback”. The run's `escalated`
  flag prevents a second escalation for remaining severe findings. Already-escalated
  runs and later configured rounds use ordinary feedback in the current session.
  A pool run's rework note goes directly to its different fallback, continuing session 2
  if it exists or starting it fresh, without cutting the rework allowance.
  `retry --implement` still starts on the pool model.
- **Helmraiser's own commits.** Changes pi leaves uncommitted are committed as
  `helmraiser: iteration 2 of <task>` (also `review feedback …` and `partial work of …`).
  When most of the last 20 non-merge subjects at the run's base commit are Conventional
  Commits (`type(scope)!: subject`), the prefix is `chore(helmraiser): ` instead.
- **Cost estimate.** `budget.max_cost_usd` estimates the entire run, including reviews
  and fixes. Admission still uses it for the subscription projection below. Going over
  the estimate never stops a run.
- **Run cost safety limit.** `run_cost_ceiling_usd` defaults to $50 and must be a finite,
  positive number. Set it at the top level of the global config only, not in a task or
  `project.toml`. It counts spend since the start or the latest accepted `rework` or
  `retry`. The hand-back records the baseline in the ledger without changing lifetime
  cost or token totals. Plan and scope decisions and quota parks do not reset it.
  Historical hand-backs without a recorded reset count from zero.
- **Enforcement.** Cost, active time and iterations are checked in the implement loop.
  Cost is also checked at each streamed `message_end` in budget-enforced sessions.
  Exactly at the cost safety limit is allowed; going over stops the session and fails
  the run with `budget:cost`. Uncommitted work is kept for retry. A cost stop during an
  optional review fix instead rolls back that round and uses the existing review for
  the policy decision. Review and advisory plan sessions run without cost stops, but
  their spend still counts. If an advisory plan puts the run over the limit, implementation
  does not start. Review sessions receive at least `review_min_minutes` (10 by default),
  even when less run time remains, and can run past the time limit by that allowance.
  Time and iteration stops still use `budget:time` and `budget:iterations`. For an
  iteration stop, `budget_exceeded` includes `iterations` (used), `limit` and
  `limit_source`: `max_iterations`, or `rework_allowance` when a rework's allowance
  ran out first. See [Showing one run](#showing-one-run) for these figures.
- **Subscription usage.** Metering is opt-in: only providers named under
  `subscriptions` are metered or fetched live. Providers with a limits table are
  metered per window from the ledger; live-only subscriptions use live readings. Each model's spend counts against its own monthly limit, so
  usage is `sum(cost / (monthly_limit_of_model * window_share))` — the same one
  percentage per window the provider's dashboard shows. Windows: rolling 5 hours,
  weekly at `week_reset` and monthly at `month_reset` (UTC). A window at or over
  `warn_at` prints a warning line (usage %, the threshold, the reset time) in `caps`,
  `status`, `report` and the `work` batch summary. `stop_at` (null by default) is the
  only hard stop Helmraiser applies itself: with enforcement on, `work` skips a task
  whose implement, fallback or review model is on that subscription when any window's
  usage plus the task's projected usage (`min(max_cost_usd, projection_usd) / (limit of
  its implement model * share)`; `projection_usd` defaults to $1, because `max_cost_usd`
  estimates the whole run, including codex review and fallback) would reach `stop_at`, and
  continues with the next task. Such a task is held until the window resets. A task
  whose projected usage *alone* reaches `stop_at` in some window can never start: the
  skip reason is `never_startable:<provider>:<window>` and the log says `will never
  start`, naming the model, the projection and `stop_at`. `status` lists these tasks
  (`Never starts:` lines, `never_startable` in `status.json`), and with enforcement on
  `intake` refuses to queue one (`--propose` notes that `--yes` will refuse it); with
  enforcement off it only adds a note. Fix it by lowering the task's `max_cost_usd` or
  the subscription's `projection_usd`, raising `stop_at`, or picking a model with a
  larger monthly limit. Use
  `work --no-caps` for one invocation. Unnamed providers stay unmetered with no
  live fetches: ledger dollar-spend reporting only.

- **Routing headroom.** For each subscription window with a reading and known reset,
  Helmraiser reports `headroom = target × elapsed − used`, where `elapsed` is the share
  of the window that has passed. `routing.target` defaults to 0.95 and is clamped to
  the subscription's `stop_at`. During the final `routing.ramp_hours` (24 by default),
  headroom is instead `target − used`. A subscription has headroom only when every
  reported window is strictly greater than `routing.margin` (0.02 by default); missing
  or incomplete readings fail closed. Manual and worker-driven scouts use this
  headroom test or the optional `routing.scout.max_used` bypass when choosing the
  first eligible model, primary then fallback.
  `work --watch` uses spare child slots to scout due, auto-enabled lenses in
  `focus_projects` in worker scope, excluding `paused_projects`. It respects
  `max_pending_drafts`, `max_pending_per_lens`, the project gap, and the lens's cooldown
  when HEAD is unchanged.
- **Dispatch routing (opt-in).** `routing.plan.enabled` and
  `routing.implement.enabled` both default to `false`. When planning routing is enabled,
  a task that omits `plan` gets an unapproved plan stage if its effective plan model's
  subscription has headroom. Pacing keeps bursty use from ever showing headroom, so
  `routing.plan.max_used` (unset by default) also plans while every reported window of
  that subscription is used below that fraction, recorded as `plan_under_max_used`.
  Scouts have an independent `routing.scout.max_used` setting.
  Explicit `plan: false` (or `true`) is preserved; routing adds no plan approval and does
  not change the task's policy.
  When implementation routing is enabled, a task without its own `models.implement`
  uses the configured **fallback profile** as its initial implementer when either:
  - the implement profile's subscription has no headroom and the fallback's has; or
  - the task's `size` is exactly `M` or `L`, the fallback subscription has headroom,
    and the minimum headroom across its reported windows is strictly greater than
    `routing.implement.codex_headroom` (default `0.15`, i.e. 15 percentage points).

  The first trigger does not require `size`; tasks without size never take the second.
  Missing or incomplete fallback readings prevent selection; missing implement readings
  count as no implement headroom. Explicit implementers always win, even when equal to
  the default. A candidate matching the effective reviewer model is never selected
  (thinking level does not make it a different model). Other roles, including the task's
  fallback, are unchanged. Routing runs before provider holds and caps at fresh dispatch;
  the supervisor previews the same choices. Routed choices remain fixed on resume/retry,
  without editing the task snapshot. Each enabled lever records a `routing` event,
  including keep decisions, and a line in `summary.md`. `helmraiser log <run>` shows the
  decisions; `helmraiser log <run> --json` retains complete headroom figures.
- **Overflow implementer (opt-in).** `routing.implement.overflow` is an unset-by-default
  `provider/id[:thinking]` string, independent of `routing.implement.enabled`. A task
  without its own `models.implement` starts on this model when any window of the implement
  profile's subscription has `used >= routing.implement.overflow_at` (default `0.9`, read
  only when overflow is set), or the implement provider is under a hold. This is usage,
  not pacing headroom: codex behind linear pace does not overflow, and a missing reading
  does not count. The overflow's own subscription needs at least one measured window,
  with every measured window strictly below its target (`routing.target` clamped to its
  `stop_at`), and its provider must not be held.

  Overflow is evaluated before the two fallback triggers and wins when selectable;
  the fallback and reviewer stay as configured. The reviewer must differ from the
  overflow model (thinking level does not make it different). When the reviewer's
  provider is under a hold, the overflow task waits (`quota:<provider>`): with
  the implement profile and reviewer both on codex, a codex hold keeps the task queued.
  Selection records `reason: implement_overflow`; the `routing` event also has an
  `overflow` object with `model`, `outcome` and `trigger` (`near_limit`, `provider_held`
  or `null`). Keep outcomes are `overflow_not_needed`, `overflow_usage_unknown`,
  `overflow_no_headroom`, `overflow_held`, `overflow_same_provider`, `invalid_overflow`,
  `review_held` and `reviewer_equal`; explicit implementers and the existing provenance
  and profile guards still win.
- **Implementer pool (opt-in).** Set `routing.implement.pool` to a block like this:

  ```json
  {
    "enabled": true,
    "sizes": ["S"],
    "entries": [
      {"model": "pool-provider/model-a:low", "weight": 1, "hard_thinking": "high"},
      {"model": "pool-provider/model-b:medium", "weight": 3}
    ],
    "control_share": 0.25,
    "fallback": "fallback-provider/model-c:high",
    "month_ahead": 0.10,
    "window_max": 0.8,
    "fix_minor": true
  }
  ```

  An absent block or `enabled: false` leaves routing unchanged. The pool is independent
  of `routing.implement.enabled`. Only tasks with `risk: normal`, no explicit
  implementer, and a size listed in `sizes` are eligible. `sizes` is an optional
  non-empty list of distinct, case-sensitive values (`S`, `M`, or `L`) and defaults
  to `["S"]`. An unsized task is never eligible. Pool selection itself needs the
  implement profile and effective reviewer, not a fallback profile. However,
  `helmraiser work` and `helmraiser worker start` still require a resolved fallback
  role in their model readiness checks before routing; `pool.fallback` does not
  satisfy those checks.
  An active, unexpired experiment disables the pool for all tasks, even tasks with
  `experiment: false` and in previews that do not evaluate arms. The reviewer is
  unchanged. A `pool_selected` task can start while the reviewer’s provider is held;
  its implement provider and any required (`approve-plan-first`) or explicit (`plan: true`)
  plan provider still have to be available. If the plan lever would add an automatic
  plan on a held provider to a pool-selected task, it leaves `plan` off and records
  `plan_provider_held`. With the pool enabled, a run that reaches a held reviewer
  [parks at review](#resuming-runs) rather than failing over to a different reviewer.

  `fix_minor` is an optional boolean (default `true`): it lets minor-only findings trigger
  the first fallback feedback round. An implement escalation to a held fallback fails with
  `quota: …`. A held fallback in a pool feedback round abandons that optional round; the
  merge decision uses the reviewed verdict without a second review or a park.

  All entries must share one provider so they are paced against one subscription. That
  provider must not be held, and its month reading must have known usage and elapsed
  fractions. Usage must be strictly below `target × elapsed + month_ahead` (default
  `0.10`, or 10 percentage points), or, during `routing.ramp_hours`, strictly below
  `target` itself. The target is clamped to the subscription's `stop_at`, as above.
  Reported week and 5 h windows with known usage must each be strictly below
  `window_max` (default `0.8`). Missing short windows do not prevent selection.

  Helmraiser hashes the full task ID with SHA-256 so the worker, the claiming process,
  and previews make the same draw without sharing random state. A `control_share`
  fraction (default `0.25`, from 0 inclusive to 1 exclusive) stays on the implement
  profile without consulting overflow or the paced fallback triggers. The remaining
  fraction draws from usable entries in order, in proportion to their positive weights.
  Entries may name the same model at different thinking levels. `hard_thinking` replaces
  an entry's thinking level only for eligible `M` and `L` tasks, so it is never used
  with the default `sizes`.
  A selected entry uses the pool's required `fallback` unless the task explicitly sets
  `models.fallback`. An effective fallback matching the reviewer rules out the pool;
  entries matching the reviewer are skipped. Both comparisons ignore thinking level.
  With caps enforced, entries that would hit `stop_at` (including never-startable
  entries) are skipped using the same candidate roles, readings and time as admission.
  Weights are applied only to the remaining entries.

  Pool routing adds a `pool` object to the single `lever: implement` routing event,
  not a second event. After the existing provenance, explicit implementer and missing
  profile guards, the pool checks these outcomes in order:

  1. `pool_invalid_config`, `pool_experiment_active`, `pool_high_risk`,
     `pool_risk_unassessed`, `pool_size_excluded`, `pool_fallback_is_reviewer`,
     `pool_provider_held`.
  2. `pool_no_month_reading`, `pool_month_ahead`, `pool_week_busy`, `pool_5h_busy`.
  3. `pool_control`, `pool_reviewer_equal` (all entries match the reviewer),
     `pool_capped` (all remaining entries hit caps), or `pool_selected`.

  The object includes `outcome`, `risk`, `size`, `control` (null before a draw), the
  rendered `entry` (null when not selected), `skipped` entries with `model` and `why`,
  and pacing `windows` with `used`, `elapsed`, `target`, `in_ramp`, and `limit` once
  pacing is checked. `error` explains invalid config; a selection records the fallback
  change as `fallback: {from, to}`, even if an explicit fallback stays the same.
  The pool provider is also included in the event's regular `headroom` figures.
  Selection and control bypass the other implement levers. High-risk and unassessed
  outcomes bypass overflow but can still use either paced fallback trigger. Other
  outcomes fall through to the usual levers: if one changes the implementer, the
  top-level `reason` names that lever, while `pool.outcome` still explains the pool.

### Spend and caps

`helmraiser caps` shows per-subscription usage %, elapsed window share, routing headroom,
spend, reset time, `warn_at` and `stop_at`, plus dollar spend for unmetered providers.
`status` shows the same elapsed/headroom values compactly on its usage line. OpenCode Go
first reads Omarchy's `opencode.json` under `$XDG_STATE_HOME/omarchy/agents/usage/`
(default `~/.local/state/omarchy/agents/usage/`). Records older than 15 minutes or marked
`limitsStale` are refreshed with `omarchy-agent-usage-opencode --limits-only`; stale
records remain usable when collection fails. Without usable record windows, Helmraiser
falls back to the OpenCode Go usage API using `OPENCODE_API_KEY` or pi's
`~/.pi/agent/auth.json` key. Codex limits come from Omarchy's `codex.json` record,
refreshed the same way with `omarchy-agent-usage-codex --limits-only`.

Live values are used for warnings and stops while the ledger estimate remains visible
in the same usage cell and supplies per-model attribution. Live results are cached for
five minutes in `<data-dir>/live-usage.json`; `helmraiser caps --refresh` bypasses the
cache. Set a subscription's `live` field to null to disable its source.

`helmraiser caps on|off` stores an explicit enforcement switch in the ledger;
`helmraiser caps reset` clears the switch, and enforcement is then on. Enforcement only
matters when a subscription sets `stop_at`. All forms support `--json`.
- **Scout.** The implementer may run a read-only `pi --print` with the `scout` model for
  surveys. The implementer directives are in `src/helmraiser/pi/directives.py` and include
  the optional [Leeboard brief](#leeboard-optional).

#### Manual provider holds

```bash
helmraiser caps hold <provider> [--until <when>] [--reason <text>] [--json] [--data-dir <path>]
helmraiser caps release <provider> [--json] [--data-dir <path>]
```

Use an exact name from `subscriptions`, such as `opencode-go`. Both commands accept
`--json` for machine-readable output and `--data-dir` to select the ledger. `--until`
accepts a duration (`90m`, `12h`, `3d`), an ISO-8601 timestamp (UTC if no zone is given),
or `reset` (the default). `reset` uses the `week` window's `resets_at` from the same
subscription usage reading shown by `helmraiser caps`. If the weekly reset is unknown,
the command exits 2 and asks for an explicit `--until`. The deadline must be in the future
and at most 31 days ahead.

Manual holds act like automatic quota holds for admission, implementer pool selection,
reviewer parking, and status; neither command changes cap enforcement. A manual hold
survives `helmraiser queue resume` and an automatic write with an earlier deadline. An
automatic write with the same or a later deadline replaces the manual hold. Holds expire
at their deadline. `caps release` removes either kind of hold for the named subscription
and is safe to repeat.

`hold --json` returns `{provider, until, reason, manual}`, with a Unix timestamp in seconds,
`reason` set to `null` if omitted, and `manual` set to `true`. `release --json` returns
`{provider, released}`, with `released` set to `false` if there was no active hold.

### Stage skill folders

By default every worker pi session loads the skills pi discovers itself. A stage folder
`~/.local/share/helmraiser/skills/<stage>/` replaces that discovery for one stage. The
stages are `intake`, `scout`, `plan`, `implement` (the fallback model's sessions too) and
`review`; `work --dry-run` shows the implement flags. The review replay's own sessions
and the blind comparison judge do not read the folders.

- **No folder:** no change; pi discovers skills as usual.
- **Folder present:** the session runs with `--no-skills`, then one `--skill <dir>` for
  each child directory that holds a `SKILL.md`, sorted by name. Symlinked directories
  count; other entries are ignored. The project's own skills follow: the `.pi/skills` and
  `.agents/skills` skills from the session's directory up to its repository root,
  nearest first.
- **Empty folder:** `--no-skills` and the project's own skills only.

```text
~/.local/share/helmraiser/skills/
  plan/tdd -> ~/projects/skills-hub/tdd
  implement/tdd -> ~/projects/skills-hub/tdd
  review/            (empty: project skills only)
```

Under process isolation each passed skill directory, and every symlink target inside it,
is opened for reading (`allowRead`), so a skill linked from a project that
`isolation.projects_root` denies still loads. Credential denials, configured `deny_read`
and Helmraiser's own data stay closed.

Helmraiser ships no worker skills. A suggested starting set, not yet evaluated: `tdd`,
`diagnosing-bugs`, `codebase-design`, `domain-modeling` and `writing-for-agents` for
`plan` and `implement`; `codebase-design` for `scout`; an empty folder for `intake` and
`review`.

## Policies

The run sequence is setup → optional plan → implement → path scope check → verify → evidence → review →
policy decision. With `plan: true`, the planning model writes a detailed plan and the
implementer starts immediately; `approve-plan-first` instead parks after planning until
the owner approves.

When `paths` is declared, Helmraiser checks the cumulative net changes from the
captured base commit to the worktree after every implement iteration, before
acceptance commands run. This includes committed, staged and unstaged changes,
deletions and untracked non-ignored files; both old and new rename paths must be
allowed. Ignored untracked run artifacts are excluded naturally. Tracked files
are not exempt merely because they live in `.helmraiser` or another configuration
directory.

A scope failure skips acceptance commands and feeds every offending path and all
allowed globs back to the implementer to restore/remove forbidden changes. It
consumes an iteration like a verify failure, including normal fallback and
exhaustion behavior. Complete diagnostics are recorded in ledger events,
summaries and reports, even after repair or review-round rollback. The same gate
applies to review fixes and verify-only retries. Implementer and review prompts
both list the declared scope.

**Scope requests.** When the implementer needs a file outside `paths` (often an existing
test that encodes the old behaviour), the directive tells it not to edit the file, to
commit its in-scope work and to answer with the first line `SCOPE: <path>[, <path>…] —
<reason>`. With `paths`, the implement and plan directives also say that plan and status
files (`TASKS.md`, `CURRENT_STATE.md` and the like) belong to the queueing session after
landing, so the run neither edits them nor requests them. The review directive tells
reviewers not to expect those updates in a diff with declared paths. As a directive
exception, a task may edit a `TASKS.md`, `CURRENT_STATE.md`, `STATUS.md` or `known-issues.md`
it names literally in `paths` as the task directs; globs and directory declarations do not qualify.
In an implement iteration with no out-of-scope changes, Helmraiser commits any uncommitted
work and finishes the iteration, keeping the worktree and branch. It does not run verify.
For a run marked `queued_by: helmraiser`, a valid scope request fails the run without a
`scope_requested` event or pending approval. The failure reason is
`scope: automatic run asked for more paths: <path>, <path>`, with ` — <reason>` appended
only if supplied. For other runs, Helmraiser records `scope_requested` (`{n, paths, reason}`)
and parks the run as `awaiting_approval` with a pending `scope` approval. Requested paths
that `paths` already covers are dropped. A request whose iteration also changed out-of-scope
files fails at the path scope check (`failed`, `verify_failed: task-paths`). A request that
names no valid new relative path, or comes from a task without `paths`, fails as `blocked: …`.
`helmraiser approve <run>` adds the requested paths to the `paths:` list of the task file
with a minimal text edit (the rest of the file is left as it is), re-reads the task as
`rework` does and hands the run back at `resuming` / `implement`. `--paths a,b` approves
only those of the requested paths; any other path is refused (exit 2) and the file is
left unchanged, as it is when the edited task is invalid. `--paths` on any other
approval is refused (exit 2). The resumed run continues in the implement session that asked (the
fallback's, when the fallback asked) with the prompt `The owner approved these paths:
…. Continue the task.`, followed by the approval's `--note` if given; `run_resume`
records `"from": "scope"`.

`helmraiser approve <run> --decline --note "<why>"` instead answers no without ending the
run. It requires a non-empty, non-whitespace `--note`, refuses `--paths` and any run not
awaiting a scope approval (exit 2). It does not touch `paths:` or any other byte of the
task file. It re-reads and validates the owner's task file before deciding, so edits to
the body or verify contract become the ledger snapshot and the run's `task.md`; an
invalid file leaves the run parked without recording a decline. If the edited
`paths:` already lists a requested path, the decline is refused (exit 2) with the
`approve --paths` command that takes those paths instead. The pending scope
approval row becomes `decision: "declined"` with the note. The `handed_back` payload is
`{"stage": "implement", "scope": {"paths": [], "declined": [<requested paths>], "note": <note>}}`.
The run resumes in the requesting implement session (the fallback's when it asked),
keeping its branch's commits. Its first implement prompt starts
`Scope request declined (<paths>): <note>` (paths joined by `, `), tells it not to edit
the declined files, to find another way inside the allowed paths and to read the task
file again. The reviewer receives every approved or declined scope decision, oldest first,
under `## Owner's scope decisions`, including the actual approved subset or declined paths
and the owner's note, if given. These decisions override the task brief and acceptance
block where they conflict; following them is not a finding. Each note is limited to
16 KiB of UTF-8 text, with an explicit cut marker when truncated. `log` shows the decline
in the timeline.
If the implementer asks for the same or any other paths again, it parks as a normal new
scope request with a new pending approval; the earlier row stays `declined`. No declined
paths are remembered to refuse later requests automatically.
Unlike a decline, `helmraiser reject <run>` ends it `failed` (`rejected`).
`summary.md`, `report`, `work` and `status` show the pending request's paths and reason,
and the JSON of `work`, `report` and `status --json` awaiting rows add `scope_request`
(`{paths, reason}`).
The plan stage can also raise `SCOPE:` when it would otherwise proceed straight to
implementation. Helmraiser saves the following full plan and records no iteration, whether
the run fails or parks. Only a run that parks starts implementation with that plan after
approval or decline. With `approve-plan-first`, needed out-of-path files instead belong in
the plan's open questions for the owner; review-fix rounds still do not recognise `SCOPE:`.
A task without `paths` has no allowed paths to ask for, so its plan directives and plan
prompt mention neither `SCOPE:` nor allowed paths. If the planner of a `plan: true` task
starts its final message with a `SCOPE:` line anyway, Helmraiser drops the line, records
`scope_line_ignored` (`{line}`; `log` shows the line) and keeps the plan that follows. With
no plan after the line, the run fails with `plan: the planning session produced no plan`.
An `approve-plan-first` plan is saved as written.

Declared paths are also what lets runs of one project
overlap: above the default `max_runs_per_project` of 1, a sibling run starts only when
every nonterminal run of the project declares `paths` and their scopes are disjoint
(see [Running unattended](#running-unattended)).
Variants of one task, which compare model setups side by side from the same base, set
`variant_of: <task id>` in their frontmatter: a run of one variant that awaits approval
keeps its own worktree and branch and does not hold another variant with the same
`variant_of`. A running variant still holds as usual.

After verify passes, Helmraiser runs the evidence steps. Every file in
`$HELMRAISER_EVIDENCE_DIR` is shown to the reviewer. Text files up to 8 KiB are inline
until a 64 KiB cumulative limit; others are available by path. Oversized JUnit XML
(`testsuites`/`testsuite` roots) is supplemented by an inline summary of each suite's
`tests`, `failures`, `errors`, `skipped` and `time` totals, every failing or erroring
test with the first lines of its message, and up to 300 test names with a count of the
rest. When a summary does not fit the inline budget, the complete failure list is
written to a `.readable.txt` sidecar beside the original and an explicit excerpt is
inlined. Other oversized text with very long lines gains a line-wrapped `.readable.txt`
copy referenced in the prompt. Original evidence is never modified; malformed XML and
binary files keep the path-only fallback. A different model then reviews the
diff, the verify results and the evidence in a clean, read-only context. It answers
`pass`, `concerns` or `uncertain`. A finding is `severe` if the change misses a stated
requirement of the task or its acceptance block, or has a defect that normal use reaches.
For tests added or changed by the diff, a finding is `severe` only if a test would still
pass with the whole behaviour it names removed, or if a check was dropped or loosened and
nothing else catches what it caught. The reviewer must name the test and the break based
on reading the test and the code. A test that catches its behaviour breaking but misses
a case, branch or variant is `minor`, as are findings about test count or style, untouched
tests, and missing tests nobody asked for.
Everything else is `minor`, including cases that need a hand-edited or corrupted local
file or deliberate misuse. A `pass` requires no severe findings and every evidence check
met; minor findings alone do not prevent a `pass`. A `pass` is downgraded when an evidence
check is not met or not assessed. A missing or malformed verdict, a failed review session,
or a failed evidence step forces `uncertain`. The last `json` block in the review is the verdict; it
counts without its closing fence if the JSON is complete, and a cut-off one is malformed even when an
earlier block was whole.

When the diff moves, replaces or removes code, the reviewer is asked to read the old code
and its callers, list the behaviour they relied on, and check where the new code preserves
it. A change or loss the task did not ask for is a finding. The reviewer marks each finding
with an `origin`: `regression` if the base did not have the defect, or `pre-existing` if it
already did. This is the reviewer's own claim; Helmraiser does not check it, and it does not
affect verdicts, fix rounds or approvals. Text finding labels include recognized marks, for
example `[severe, regression]` or `[minor, pre-existing]`. Fix prompts put the mark after the
location, for example `file:line (regression): note`.

Before policy is decided, a parsed review with findings ordinarily triggers a
fix/verify/evidence/review round only if there is a severe finding, an `uncertain` or forced
verdict, or an explicitly unmet evidence check. The first fallback round for a pool run can
also be triggered by minor-only findings (see the escalation ladder under
[Model profiles and budgets](#model-profiles-and-budgets)). An eligible round sends every
finding, including minor ones, to the model fixing them. Findings from a review that does
not trigger a round, including a passing review, stay in the recorded verdict for the
approver if the run awaits approval.
`review_feedback_rounds` bounds the rounds; remaining severe findings may trigger the
fallback. If a round cannot verify, runs out of time or iterations, or exceeds the cost
safety limit, Helmraiser rolls it back to the reviewed commit.
For findings that remain after the rounds, an uncertain verdict, or your own concerns, use
`helmraiser rework <run> --note "<feedback>"` to hand a run awaiting merge approval back to the implementer
rather than fixing it by hand or ending it with `reject`.

| Policy | Outcome |
|--------|---------|
| `review` | Always `awaiting_approval`; branch and worktree are kept for `approve` / `reject` |
| `auto` | Lands (fast-forward merge into the base branch, worktree removed) only when the verdict is `pass`. Any other verdict downgrades to `awaiting_approval` |
| `approve-plan-first` | A plan session runs first and the run waits with a pending `plan` approval. `approve` records the approval, appends its `--note` to `plan.md` (which the implementer reads) and hands the run back to the worker: the run becomes `resuming` at stage `implement` and `approve` returns at once. The next `work` loop resumes the same run and worktree at the implement stage. After that, the run waits for merge approval as with `review` |

**The `auto` rule:** `policy: auto` is valid only with `isolation: process` (or `vm`)
**and** at least one evidence step. `process` isolation needs `srt` installed (see
below). `vm` is not available, so in practice `auto` means `isolation: process`.

**Delivery.** `delivery: merge` performs the local fast-forward described above.
`delivery: pr` pushes the run branch and runs `gh pr create` against the run's captured
base branch. It removes the worktree, keeps the local branch, and records the run as
`landed` with its `pr_url` as soon as the PR opens, not when it merges. PR delivery
requires `gh` on `PATH` and logged in, and does
not require the primary checkout to be clean because it does not merge into it.

During PR approval, both `approve` and `land` check the local base against its configured
upstream, fast-forwarding when safe. Approval refuses if it cannot prove the local base
contains that upstream; dirty or other-worktree checkouts are never moved by this check.

When deciding a merge approval, `approve` and `land` refuse with exit code 2 if the
run's last review has severe findings and no nonblank `--note` is supplied. The run
stays awaiting approval. Rework it or give a written reason to proceed; the note is
recorded with the merge approval. This guard does not apply to plan or scope decisions.
The single-run `land --json` refusal has `landed: false`, `error` and `steps: []`.

**Landing a pull request.** `helmraiser land <run-or-unique-prefix> [--note "<why>"] [--json]` takes a
`delivery: pr` run awaiting **merge** approval (or an already approved run with a PR)
through preflight and optional [Leeboard holds](#leeboard-optional). On first approval,
`land` opens a PR. If a reworked run already has a PR, it requires that PR to still be open
and updates it without rebasing. Plain `approve` refuses the update if the PR branch lacks
the current local base; `land` can integrate a moved base after approval.

After approval, `land` fetches `origin/<base>`. If the fetched base is not an ancestor
of the PR head, the `integrate` step merges it into the PR branch when the files changed
on each side since their merge base do not overlap and Git can merge cleanly. CI runs
on the merge commit without a new LLM review. Each integration updates the run's
`head_commit` and `base_commit` and records a `rebased` event with `by: land` before
waiting for CI. If files overlap or Git reports a conflict, `land` stops: the run stays
`landed` with its PR updated, but the PR is not merged into the base. The refusal points
to `helmraiser rework <run> --rebase`. Integration also refuses before pushing if the PR
branch is checked out in any local worktree.

For each CI wait, `land` requires GitHub to report the expected PR head before it
reads the checks. After CI it fetches the base again. If the base moved during CI,
`land` integrates and waits for CI on the new head. It integrates at most three times
per invocation; if the base keeps moving, run `helmraiser land <run>` again. Once the
fetched base is an ancestor and both the local and remote PR refs still match the head
that `land` waited on, `land` non-force pushes that exact head to `origin`'s run base,
attempts a safe local fast-forward, and confirms the PR shows `MERGED`. No `gh pr merge`,
force-push or branch deletion is used.
The base must have no upstream configured or track exactly `origin/<base>`.
Direct write permission to `<base>` is required: a protected base can reject the push,
and `land` reports git's refusal.

CI polling defaults to `--timeout 1800` seconds per head and `--interval 10` seconds;
interval `0` is allowed. Missing checks are retried for a 60-second grace before failing closed.
Use `--no-ci` only for repositories without CI: it accepts absent checks immediately,
but existing checks still must pass. A failed or timed-out landing leaves the approved
run `landed` with its PR; re-running is safe and skips approval, so no note is needed.
Each attempt on a run
whose PR is delivered is recorded, and `helmraiser show <run>` reports the last as
`last_land`: its `result` (or `land`'s exit code 0), not the run's status, says whether
the PR merged. An attempt refused before approval records no `land` event. An already
merged PR returns without refreshing the local base. Local checkout warnings do not fail a
successful remote merge; follow the printed manual command in a clean base checkout.
PR dependencies remain held until the local base contains the recorded head.

To land several pull requests, use `helmraiser land A B C`, with full run IDs or
unique prefixes. Before attempting any run, `land` resolves the references and
checks eligibility. All runs must be distinct and share a project and captured
base branch. It then attempts them in the supplied order, rechecking eligibility
before each one. `--timeout`, `--interval`, and `--no-ci` apply to each run.
A series refuses `--note` (one reason cannot cover several runs). If any listed run
needs a note to approve over severe findings, the upfront check refuses the whole
series before attempting any PR and names the run to land alone with `--note`.

Before merge approval in a series, `land` checks the local run branch against the
fetched origin base. If approval fetches a newer origin commit, `land` checks it
before pushing even when the run already has an open PR. For a new PR, it also
checks the exact local base commit that approval will rebase onto. If any file changed
on both sides since their merge base, it stops with the approval still pending,
even if Git could merge the edits cleanly. The error names the overlapping files
and points to `helmraiser rework <run> --rebase` for the coordinator to run explicitly.

The first run that does not land stops the series; later runs are untouched. You
can rerun the same command after resolving the problem: PRs that are already
merged count as successes and skip CI. Exit code `0` means all PRs are merged.
An upfront refusal returns `2`. A stopped attempt returns that run's normal
exit code: for example, `3` for a hold or `2` if revalidation fails, even when
earlier PRs merged.

Human output labels each attempt with its full run ID and ends with
`Landed: <ids or none>; stopped: <id or none>; remaining: <ids or none>`.
With `--json`, a series prints one object: `landed` is true only if all PRs are
merged; `runs` lists attempted runs in order, each with its single-run result
and full `run_id`; `remaining` lists full IDs not attempted; and `error` is
present on refusal or stop. The stopped attempt is in `runs`, not `remaining`.
On upfront refusal, `runs` is empty and `remaining` contains all resolved IDs
in input order, including repeated occurrences; unresolved references are not
included.

Before creating a **new PR run's worktree**, the host runner fetches the base branch's
configured upstream (not necessarily `origin` or the same branch name), with a
60-second timeout, and fast-forwards the local base only if it is an ancestor of
that upstream. A base checked out in the primary checkout must have no tracked
changes, including tracked `.helmraiser` files; a successful fast-forward updates
its working tree and index too. Untracked files alone do not block synchronization,
but an incoming tracked file collision can cause the update to fail safely.
An unchecked-out base is updated directly; a base checked out in another worktree
is never touched. Ahead/diverged bases, missing upstreams, and fetch/update failures
retain the local base and **do not prevent the run from starting**. Ledger and JSONL
`base_sync` events record `synced`, `skipped`, or `failed`, the reason, and applicable
from/to and upstream commits. Merge delivery and resumed runs do not synchronize.
This synchronization eligibility is separate from PR delivery's cleanliness rules.

Before selection, the worker also synchronizes queued PR tasks held **only** by
`depends_on`, when every unmet dependency is `not_in_base`. It uses the same upstream
and safe fast-forward checks, without creating a run. These no-run outcomes appear
in CLI output / `worker.log`, not ledger run events. Foreground `work` checks once
per invocation; dry runs and supervised children skip this preselection check.

Here `landed` records delivery, not inclusion in a dependent task's local base:
PR dependencies stay held until a merge containing the recorded head reaches that
local branch. Squash merges never satisfy this recorded-head ancestry check.

## Isolation

The `isolation` level applies per task:

- `none`: setup, pi, verify and evidence run as you in the worktree. They can read other
  projects. Opt in per task; the default is `process`, and intake proposals cannot
  lower it.
- `process`: every pi session runs as
  `srt --settings <run-dir>/srt-settings.json -- pi …`, that is inside
  [sandbox-runtime](https://github.com/anthropics/sandbox-runtime) (`srt`) over
  bubblewrap. The per-run sandbox settings are described below. It allows writes only to the
  worktree, the run's `sessions/` directory, `/tmp`, the primary checkout's `.git`
  (so pi can commit; `.git/hooks` and `.git/config` stay read-only) and `~/.pi/agent`
  (pi's lock files and OAuth refresh; every entry that already exists there except
  `auth.json` stays read-only), plus optional [Leeboard access](#leeboard-optional).
  Network access is limited
  to `isolation.allowed_domains` in `~/.helmraiser/config.json` (default: the OpenAI,
  ChatGPT and opencode endpoints plus `github.com`).
- `vm`: reserved. It always reports unavailable.

Helmraiser removes untracked empty srt mount-point placeholders at the worktree root after sandboxed steps, including timeouts, and before automatic commits, preserving tracked and non-empty paths.
While a step runs, the placeholders are visible to `git ls-files --others`. On a remote host,
Helmraiser lists them in the mirror's `info/exclude`, so a check for untracked files ignores them.
Locally, add them to the repository's `.git/info/exclude` if a verify step makes such a check.

Helmraiser sets repository-local `maintenance.auto=false` before fresh runs: automatic
ref packing can remove branch-ref directories bind-mounted into live sessions. The
watch worker runs `git maintenance run --auto` during its hourly sweep only when the
project has no live run, skipping projects whose directory no longer exists.
`helmraiser doctor` warns when a repository lacks the setting.

**Built-in write protections.** Whatever a task's `paths` say, `srt` never lets a sandboxed
run write these names in the worktree and below it (it looks three levels down by
default): `.gitconfig`, `.gitmodules`, `.bashrc`,
`.bash_profile`, `.zshrc`, `.zprofile`, `.profile`, `.ripgreprc`, `.mcp.json`, the
directories `.vscode`, `.idea`, `.claude/commands` and `.claude/agents`, and git's own
`.git` (a file in a run worktree, protected whole; in a nested repository its `hooks` and
`config`). A write fails with `EROFS`. `add` and `intake` therefore refuse a task whose
`paths:` entry names one of them, itself or beneath it, at any depth and in any letter case
(`.claude/agents/**`, `sub/.vscode/settings.json`, `.mcp.json`): make that edit outside
Helmraiser. Patterns that only could match, such as `**`, `src/**` or `.claude/**`, are
accepted, and a task with `isolation: none` is not checked. An `EROFS` message about
`packed-refs.lock` while a commit runs is harmless: git tried to pack refs automatically
after the commit, which needs a lock in the primary `.git` outside the session's own
branch-ref directory, and the commit had already succeeded.

**What a sandboxed pi cannot read.** Reads are allowed everywhere except:

- Credential and private locations, denied whether or not they exist: `~/.ssh`,
  `~/.secrets`, `~/.gnupg`, `~/.aws`, `~/.config/gh`, `~/.config/.wrangler`, `~/.config/rustdesk`,
  `~/.claude`, `~/.codex`, `~/.gemini`, `~/.config/opencode`, `~/.local/share/opencode`,
  `~/.config/kilo`, `~/.local/share/kilo`, `~/.local/share/keyrings`,
  `~/.password-store`, the Chromium, Chrome, Brave and Firefox profiles, `~/.docker`,
  `~/.npmrc`, `~/.pypirc`, `~/.netrc`, `~/.git-credentials`, `~/.kube`, Tailscale's
  state, `~/.helmraiser`, `~/.pi/agent/sessions` (pi's interactive sessions; `auth.json`
  and the rest of `~/.pi/agent` stay readable).
  Keep credentials an interactive agent needs but Helmraiser runs must not read in
  `~/.secrets/<project>/`.
- The data directory that holds the run directory: the ledger, the config and every
  other run. The run's own directory stays readable.
- `isolation.deny_read` in `~/.helmraiser/config.json`, then the project's
  `[sandbox] deny_read`. Both take absolute, `~` and relative paths; relative entries
  apply beneath both the primary checkout and the run worktree.
- Other projects. For each directory in `isolation.projects_root` (a path or a list),
  every top-level directory is denied except the one that holds the task's repository
  (or its worktree, run directory or git common dir). A repository at
  `<root>/alpha/app` keeps all of `<root>/alpha` readable.
  Without `projects_root`, other projects stay readable.

A denied directory that holds something the run needs, such as `~/.helmraiser` around the
run directory, is denied entry by entry around it (srt cannot re-open a write path
beneath a read-only carve-out). What pi loads from other projects stays readable: the
local paths in `~/.pi/agent/settings.json` (`packages` and the resource lists) and the
targets of symlinks in `~/.pi/agent` and its `skills`, `prompts`, `themes` and
`extensions` directories, such as the global `AGENTS.md` and linked skills, unless they
lie inside a credential or configured denial. So do the skills of a
[stage skill folder](#stage-skill-folders). See also [Leeboard access](#leeboard-optional).

```json
{
  "isolation": {
    "projects_root": ["~/projects/personal", "~/projects/work"],
    "deny_read": ["~/vault", ".env.local"]
  }
}
```

Install `srt` for `process` isolation (Linux; it also needs `bwrap`, `socat` and
`rg` on `PATH`):

```bash
npm install -g @anthropic-ai/sandbox-runtime
```

Helmraiser runs `srt` by an absolute path resolved once per process and refreshed if
the executable disappears; set `isolation.srt` in `config.json` to an absolute
executable path to override it, and use `helmraiser doctor` to see the path.
When `PATH` yields a mise shim, Helmraiser replaces it with the real executable from
`mise which srt`, run in your home directory so a project's own `mise.toml` cannot
break resolution.

Set `isolation.tmpdir` in Helmraiser's `config.json` to choose writable temporary
storage for every sandboxed session and step (default `/tmp/claude`). It accepts
an absolute path with `~` expansion; choose a directory on disk when `/tmp` is a
small tmpfs. The directory is shared by all runs and is not cleaned by Helmraiser.
If a denied path disappears before bubblewrap starts, Helmraiser rebuilds the sandbox
settings and retries once, recording `sandbox_retry`; commands that have started are not retried.

**What runs where under `process`.**

| Step | Where | Writes | Network |
|------|-------|--------|---------|
| pi sessions (implement, plan, review; intake) | `srt`, `<run-dir>/srt-settings.json` | as above (intake: its session dir and `~/.pi/agent`) | `allowed_domains` |
| `setup` | `srt`, `<run-dir>/srt-settings-setup.json`, before pi starts | worktree, `/tmp`, per-project npm/pip cache, `[setup].write` | `[setup].allowed_domains` |
| `verify`, `evidence` | `srt`, `<run-dir>/srt-settings-verify.json` / `srt-settings-evidence.json` | the worktree, `<run-dir>/evidence` and `/tmp` | `allowed_domains`, plus `127.0.0.1:<port>` of each service through a relay |
| a step with `sandbox: host` | outside `srt` | anywhere you can | unrestricted |
| project services (`[[services]]`) | `docker run` on the host, before implement | the container | published on `127.0.0.1:<port>` only |

Verify and evidence run code that pi wrote, so they get the same read denials as pi,
without the carve-outs for what pi itself loads. They cannot write the rest of the run
directory (the diff, events and summary the reviewer and you read), the git common dir
or `~/.pi/agent`. Unix sockets stay blocked (srt's seccomp filter; Helmraiser never sets
`allowAllUnixSockets`), stdin is `/dev/null`, and the environment is the one described
under Environment, without secret-shaped names. A tool that opens a Unix socket of its
own, such as the `tsx` CLI's IPC server, fails there with `EPERM`; a tool using a
model cache under a denied directory cannot see its cache. Point such a tool at the worktree or `/tmp` from `setup` or `[defaults.env]`.

Browsers: full Chromium aborts inside srt, even with `--no-sandbox`, because its process
singleton opens a Unix socket (`process_singleton_posix: socket() Operation not permitted`).
The `chrome-headless-shell` build runs: a puppeteer UI script and a Playwright suite
(`launchOptions.executablePath` pointing at
`~/.cache/puppeteer/chrome-headless-shell/…/chrome-headless-shell`) passed under the
verify sandbox settings in `helmraiser preflight`. Try a browser step there before queueing it.

`sandbox: host` on a verify or evidence step runs it outside `srt`, with the same
environment. It is valid only when the project's `.helmraiser/project.toml` sets
`require_approval = true`, and intake never proposes it. Such a step's result carries
`"sandbox": "host"`, the run records a `step_unconfined` event, and `summary.md` and the
reviewer's prompt mark it `ran unconfined (sandbox: host)`. Every verify and evidence
result records where it ran: `srt`, `host` or `none` (`isolation: none`).

Setup uses the same read denials as the other run policies, except for its owned
per-project npm/pip cache. It has no pi read carve-outs, Git/run-directory writes,
service ports or Unix sockets. It gets the environment without secret-shaped names,
plus absent-only defaults for `npm_config_cache` and `PIP_CACHE_DIR`. `[setup] sandbox = "host"` is the approval-gated, marked escape
hatch; `isolation: none` remains unconfined.

`work` refuses to start a task whose isolation level is unavailable. For `process`,
`srt --version` and `bwrap --version` must succeed and `socat` and `rg` must be on
`PATH`.

### Services for verify

A project whose tests need a database or another TCP service declares it in
`.helmraiser/project.toml`. Helmraiser runs each one with Docker on the host; verify and
evidence get the variables it `provides`:

```toml
[[services]]
name = "postgres"                    # a-z, 0-9 and '-'; container helmraiser-<run8>-postgres
image = "postgres:16"
env = { POSTGRES_PASSWORD = "helmraiser", POSTGRES_DB = "app_test" }  # expanded like [defaults.env]
port = 5432                          # the container's TCP port
host_port = 55440                    # optional: a fixed 127.0.0.1 port (default: a free one)
command = ["postgres", "-c", "fsync=off"]  # optional
ready_timeout = 60                   # optional, seconds (default 60)
ready = ["pg_isready", "-h", "127.0.0.1", "-U", "postgres"]  # optional, run with docker exec
provides = { DATABASE_URL = "postgresql://postgres:helmraiser@{host}:{port}/app_test" }

[[services]]
name = "qdrant"
image = "qdrant/qdrant:latest"
port = 6333
provides = { QDRANT_URL = "http://{host}:{port}" }
```

Projects raising their run limit must not make verify/evidence commands depend on
fixed host ports, fixed container names, or fixed Compose project names. Use
Helmraiser-provided service URLs and run-specific names instead. Explicit service
`host_port` settings remain fixed and can therefore conflict between siblings.

`{port}` is the host port Helmraiser chose (or `host_port`, for a project whose tests
hard-code one; a taken fixed port fails the run instead of moving) and `{host}` is
`127.0.0.1`. `ready` is an
argv that must also exit 0 inside the container before the service counts as ready,
for a server that accepts TCP before it accepts queries (Postgres) or to check a reply
(`["redis-cli", "ping"]`). Unknown keys, duplicate names, a variable provided twice, a
duplicate `host_port`, a port outside 1–65535, an empty image, a `ready` that is not a non-empty list of
strings or another placeholder make the file invalid.

- **Lifecycle.** After setup (and after an approved plan), before the first implement
  session, Helmraiser picks a free port on `127.0.0.1`, runs
  `docker run -d --name helmraiser-<run8>-<name> --label helmraiser.run=<run id> -p
  127.0.0.1:<port>:<container port> -e NAME … <image> <command…>` (the `env` values
  reach Docker through its environment, not its argv), reads the mapping back with
  `docker port`, and waits until the port holds a TCP connection open and, with
  `ready`, `docker exec <container> <ready…>` exits 0. A service that
  cannot start fails the run with `services: <name>: docker run failed: <Docker's error>`, one that
  does not answer in time with `services: <name> not ready after <n>s`, before any
  model time is spent. Helmraiser tries up to three free ports when Docker reports the port
  taken. A taken fixed `host_port` is not retried: the failure names what holds it, a
  running container (`docker ps --filter publish=<port>`) or else a listening process
  (`ss`), when it can tell. `helmraiser retry` accepts these failures. The run records `service_start`, `service_ready`,
  `service_failed` and `service_stop` events; `summary.md` and the outcome list each
  service with its port and the names it provides.
- **Cleanup.** Every way a run ends (landed, awaiting approval, failed, aborted, over
  budget, an error, a cancelled worker) removes the containers labelled with its run
  ID, with their anonymous volumes (`docker rm -f -v`). If that fails, the run gets a
  warning. The next `helmraiser work` removes labelled containers whose run this ledger
  knows and is over; a container of a run the ledger has never seen belongs to another
  data directory and is left alone. `helmraiser doctor` lists both.
- **Under `process`.** Each verify or evidence step's sandbox settings allow the literal
  `127.0.0.1:<port>` of each service, and the step starts behind one `socat` relay per
  service, inside srt: it listens on the same port in the sandbox and forwards through
  srt's proxy, whose address and credentials it reads from `HTTP_PROXY` at runtime.
  Clients connect to `127.0.0.1:<port>` as usual, database drivers included. The
  relays stop when the step ends; the step's exit status is kept, and relay messages
  are appended to its output without any line that holds the proxy credentials. A
  bootstrap failure (no `socat`, no srt proxy, a relay that never listens) fails the
  step with exit 125.
- **Elsewhere.** A `sandbox: host` step and an `isolation: none` task get the same
  variables and connect to the published port directly. pi sessions get neither the
  variables nor the ports. The implement directive names the provided variables, says
  that only verify and evidence get them, and tells the implementer not to start
  containers itself, nor to run the verify steps that need them or answer `BLOCKED:`
  over them, but to commit and stop. A `BLOCKED:` answer that leaves a new commit and a
  clean tree in a run with services goes to verify (event `blocked_to_verify`); if
  verify fails, the run fails with that `blocked: …` reason, with no further iteration.

Security notes:

- The private `0700` setup npm/pip cache is shared between runs of one project,
  never between projects. It is not the user's own `~/.npm` or pip cache. Only that
  project's sandboxed setup gets access; pi, verify and evidence do not.
- Unix sockets stay blocked inside srt; Helmraiser never sets `allowAllUnixSockets`.
- The Docker socket is never inside srt: Docker runs on the host, outside the sandbox.
- Only the chosen `127.0.0.1:<port>` literals are reachable; any other loopback port is
  refused by srt's proxy (`403 Forbidden`), and `localhost:<port>` does not match.
- What remains: anything else listening on an allowed port (which is why Helmraiser
  chooses the ports), srt's proxy credentials, which a step can read from its
  environment as before, and the services themselves, which the step's code can use
  as it likes.

### Trying commands in the sandbox

`helmraiser preflight <repo> [--no-wait] [--run CMD]… [-- CMD…]` runs commands as verify would, before
you queue a task that depends on them:

```bash
helmraiser preflight ~/code/myrepo -- npx tsx --test src      # one command, as argv
helmraiser preflight ~/code/myrepo --run "npm ci" --run "npm test" --json
```

`<repo>` must be the repository's primary checkout. A linked worktree (a run's worktree,
for one) is refused with exit 1, naming the primary checkout to use: preflight tries the
primary checkout's HEAD and reads its `.helmraiser/project.toml`, which a run's worktree does
not have.

Preflight checks from `preflight`, `intake --check`, and scout run one at a time per
resolved project, with up to `max_preflight_checks` (default 2) running in a Helmraiser
data directory. Separate data directories share neither locks nor capacity. A cap of 1
serializes checks across projects. Admission is not first come, first served. Each running
check occupies one worker slot.

`preflight` and `intake --check` report the first wait in plain text on stderr, even when
redirected or with `--json`; scout waits silently. The notice explains whether the check
is waiting on its project or on machine admission and, when known, names the holder's
project, task and start time. `preflight --json` returns `wait: null` if there was no wait,
or a `wait` object with the elapsed `seconds`, `reason` (`project` or `machine`) and
`holder` (`pid`, `project`, `task`, and UTC ISO `started_at` ending in `Z`, or `null` when
unknown). Status records instead use Unix seconds for `started_at`. With `--no-wait`, a
busy check emits the same notice, runs no check and exits 4. With `--json`, stdout then
contains `error` (the message) and `busy` (the `reason`, `holder`, and `message`).

Preflight uses the project's [verify-stage host](#preflight-and-acceptance-checks) when
opted in, with local fallback. A remote check holds its local slot for its entire duration.
Preflight still requires local process isolation to be available for the fallback.

When running locally it adds a detached worktree of the repository's HEAD under
`<worktree_root>/<repo-name>-<hash>` (or the project's explicit `worktree_dir`),
runs the project's `setup` under
`srt-settings-setup.json` (or its approved host escape), starts its `[[services]]` as a
run does, and runs each command under the verify command sandbox settings
(`srt-settings-verify.json`) with the verify environment, the service variables and the
relays. It uses the project's `project.toml` only: no task's `setup` or `env`. A single
argument after `--` is a shell command line; several are joined as one argv. For each
command it prints the exit code, the duration and the last `--tail` lines (40), plus a
hint for known sandbox signatures: `EPERM` on `listen`/`connect` or a `.sock`/`.pipe`
(a Unix socket; for tsx, run `node --import tsx`), `ECONNREFUSED`/"connection refused"
on `127.0.0.1` on a port no declared service provides (declare a service), `EACCES`/"permission denied" (a denied path, or one of
the names srt masks as `/dev/null` in writable roots, such as `.mcp.json`, named on the
line or the previous non-blank one, also with "not a regular file") and "operation
not permitted". A failing `setup` or service stops it before the commands. Sandboxed
setup failures with `EROFS` or "read-only file system" show the same read-only-path hint
as a run, even when `--tail` hides the diagnostic (not for timeouts or host setup).
Sandboxed setup reuses the repository's persistent npm/pip cache in the real data dir,
not the temporary run directory; the cache survives cleanup. Preflight's temporary run
directory lives in `helmraiser-preflight-<id>` under `isolation.tmpdir`, or the system
temporary directory when unset, and is removed afterwards. The services,
the worktree and the temporary run directory are removed on every exit, Ctrl-C and
SIGTERM included; nothing is written to the ledger. Exit codes: 0 when every command
passed, 1 for a failed command or preflight error, 2 without a command, 4 when busy with
`--no-wait`, and 130 when interrupted. `--timeout` (600 s) applies per command.

### Comparing a run's base and head

Use `helmraiser probe <run> [--run CMD]… [--file PATH[=LOCAL]]… [-- CMD…]` to see
whether a test or finding is new in a run. As with preflight, one argument after `--`
is a shell command line; several are quoted and joined as argv. Probe accepts
`--timeout` (600 seconds per command), `--tail` (40 lines), `--no-wait`, `--json`
and `--data-dir`.

```bash
helmraiser probe <run> --run "npx vitest run test/releases.test.tsx"
helmraiser probe <run> --file test/new.test.ts=/tmp/new.test.ts -- npx vitest run test/new.test.ts
helmraiser probe <run> --file tests/test_added.py --run "pytest -q tests/test_added.py" --json
```

As with `show`, `<run>` can be a run ID, a unique run prefix, or a short or qualified
task ID. A task ID selects its latest run (by start time, then run ID), not both runs
of a pair. Probe uses the base and head commits recorded in the ledger, not the current
branch tips or files in the run's worktree. It works while the run awaits approval and
after it ends, provided both commits are still in the repository. Probe refuses a base
that is not an ancestor of head: the run may be undergoing rework or its base may have
moved. If the range contains another landed run's head strictly between the recorded
base and head, probe warns that the difference may come from that other work. It still
runs the comparison. That warning only knows about recorded runs, so commits made
outside Helmraiser can be in the range without a warning.

Probe runs two separate preflight checks, base first, then head even if base setup
failed. Each check takes its own slot under the preflight limits and uses the project's
`.helmraiser/project.toml` setup, environment and services and the verify sandbox
settings. The run's project must be the primary checkout; linked worktrees are refused.
A warning names any task `setup` or `env` overrides that were ignored. The
project's verify host, when opted in, gets the same commits with any added files;
preflight's usual local fallback still applies. If the two checks run in different
places (one local and one remote, or on two different hosts), probe warns where each
ran and reports `unknown` for every comparison. Wait notices go to stderr, even in
JSON mode.

Probe and preflight ignore inherited Git variables that point at the caller's repository
or index. Probe also ignores the caller's `PYTHONPATH`, so it does not accidentally test
an unrelated checkout; `PYTHONPATH` from the project's `[defaults.env]` still applies.

Use repeatable `--file` to put the same reproducer in both checkouts. `PATH` alone takes
the regular file at that path from the recorded head, but follows each side's own
`.gitattributes`, so attribute changes can make the checkouts differ. `PATH=LOCAL` takes a
readable regular file, not a symlink, from the caller's filesystem (relative to the invocation
directory unless absolute). It requires Git 2.43 or later for `check-attr --source` and
`--attr-source`. The first `=` separates the names; spaces are preserved.
`PATH` must be repository-relative. Probe refuses parents written as `..`, `.git`
components, directory destinations, duplicate or overlapping destinations, and paths
below a tracked non-directory on either side. Sparse checkout is not supported with
`--file`, since it can omit added files. Probe refuses `PATH=LOCAL` if the path has a Git
filter on either side or if Git would change the supplied bytes under the repository's
checkout settings (for example, by converting line endings). This includes attributes
supplied by the overlay itself. The executable bit comes from the regular file on head,
otherwise base, otherwise the added file is not executable. Probe does not
write to the ledger or change local refs, indexes, or the existing project and run
checkouts. Adding files creates Git objects without local refs; the objects are not
removed immediately.

Text output gives a result per command with both exit codes and durations, with
side-labelled tails and hints for failures, and counts by result kind:

| Base | Head | Result |
|------|------|--------|
| Passes | Passes | `passes` |
| Passes | Fails | `regression` |
| Fails | Passes | `fixed` |
| Fails | Fails | `fails_on_both` |
| Either side did not run, timed out or could not start | | `unknown` |

A service relay that does not start counts as a command failure, not `unknown`.

**`fails_on_both` does not mean the same failure.** Compare the reported tails if the
failure itself matters. `--json` returns `run_id`, `task_id`, `project`, `files`, `base`,
`head`, `commands`, `warnings` and `ok`. `files` lists destination paths only;
`base` and `head` report each side's original commit ID, setup, services, host, error
and warnings. Each command has `command`, `result`, `base` and `head`; the latter two
are preflight command results or `null` when the command did not run on that side.

Exit 0 means every comparison was determinate and neither side had a check error:
a regression can be a successful probe. Exit 1 means an `unknown` result or a check
error, 2 means invalid input or an unprobeable run, 4 means a busy slot with `--no-wait`,
and 130 means interruption.

## Remote hosts

An opted-in project can run a governed run's verify and evidence batches on a remote
host over SSH. The host runs setup for that batch's worktree, reusing a successful
setup for the same run and command on that host. It starts and stops project services
for each batch. The local run still does its own setup and service lifecycle. Pi
sessions (including plan and review), the ledger, the primary checkout, path-scope
checks, approvals and delivery stay local, as do scout sessions and batch jobs.
Verify after `rework --rebase` is an ordinary verify batch: it uses an opted-in host
when eligible and falls back locally with `host_fallback` if the host is unavailable.

### Register and enable a host

Use a dedicated Linux account without sudo, in the `docker` group with access to the
Docker daemon. Docker group membership is privileged; use a host you trust to run the
project's code. The account's default SSH `PATH` needs `srt`, `bwrap`, `socat`, `rg`,
`git`, `python3` (Python 3.12 or newer) with `venv`, Docker and the usual Linux
utilities (including `flock` and `tar`). Authorize a dedicated SSH key for that account
and set `identity` to the private key's path on the local machine. The host's `root` must
be writable by the account. Use a dedicated root per controlling ledger: cleanup prunes
unknown run IDs.

```bash
helmraiser host add builder --ssh helmraiser@builder --port 22 --slots 2 \
  --root /home/helmraiser/helmraiser-host --identity ~/.ssh/helmraiser_host
helmraiser host check builder
helmraiser host enable builder ~/code/myrepo
```

The example enables both stages. For a project not yet opted in, use
`helmraiser host enable builder ~/code/myrepo --stage verify` to run verify remotely
and keep evidence local.

These commands use local `~/.helmraiser/config.json`. `hosts` maps each name to `ssh`
(`user@address`), `port` (default 22), `slots` (default 1), an absolute remote `root`
(`host add` defaults to `/home/<user>/helmraiser-host`), and optional local `identity`.
`remote_projects` maps each resolved primary checkout path to either an ordered list
of host names for both stages (for example, `["builder"]`) or an object with separate
ordered lists under `verify` and `evidence` (for example, `{"verify": ["builder"]}`).
An omitted stage has no opt-in. Projects are local by default.

`host enable` and `host disable` accept `--stage verify|evidence|both` (default `both`).
Their JSON output always includes `stages`, the list of stages the command applied to.
`host list --json` gives each host a `projects` list of paths that use it in either
stage and a `stages` mapping from each of those paths to the stages it serves.
In text output, single-stage paths have a ` (verify)` or ` (evidence)` suffix;
paths that use the host for both stages have no suffix. `host remove <name>` removes
the registration and its opt-ins in both stages, not files on the host.

All six commands accept `--json`. `host check <name>` probes SSH, tools and Docker,
and syncs the Helmraiser commit the local process is running. Dispatch syncs the
same commit if needed too: Helmraiser pushes it to the host's code store, builds a
venv under `code/<commit>` in the host root, and reuses that venv when the commit is
already ready.

### Batch placement and results

A batch is eligible only with `isolation: process`, no `sandbox: host` steps in the
batch, and no `.gitmodules` at the requested head. Task and service environment
values and the setup command, key, write paths and allowed domains may refer only to
`HELMRAISER_*` variables in template references, with one exception: the batch environment
value named `PATH` may also reference `$PATH` or `${PATH}`. For example,
`PATH = "/opt/node/22/bin:$PATH"` prepends a tool directory to the host account's `PATH`
when the batch runs remotely. Command lookup skips missing directories without error, so
list each machine's tool directory and install the same tool versions on all machines.
This check does not scan the verify or evidence shell bodies.

For each eligible batch, Helmraiser takes the first free slot among the project's
hosts in opt-in order for the batch's stage. Slots are local lock files at
`<data dir>/hosts/<name>/slot-*.lock`, held for one batch. A run is not pinned to a
host. Helmraiser first pushes the batch's head and base to the project's bare mirror
on the host. With a nonempty `[remote] refs` list, Helmraiser disables automatic tag
following on both pushes. The second push copies matching refs from the local repository
under their original names, without fetching. It prunes refs that are missing locally
only within those patterns, never the run refs. Other project refs aren't copied and
are absent on a fresh mirror. A verify or evidence step that needs a missing ref may
fail remotely even when it passes locally.

Helmraiser then invokes `host-exec` at the requested head. Evidence and logs are
fetched back into the local run directory; `diff.patch` is written locally. Changes
in the host worktree are not copied back. The host resets and cleans the worktree for
a later batch, keeping ignored files such as setup dependencies until cleanup.

Without an opt-in the batch runs locally without a host event. This includes a batch
with no registered host opted in for its stage, even if the other stage is remote.
An ineligible batch, no free slot, or a host operation failure (for example a mirror
push or output transfer failure) runs locally and records `host_fallback` with the
reason. A failed remote setup runs the batch locally and records `host_setup_failed`.
A completed remote batch records `host_batch`; a failed step in that batch counts
as a normal step failure and does not trigger a local rerun.

`helmraiser show <run>` prints one `hosts:` line per batch or fallback event, in
ledger order. For example:

```text
hosts: verify-3 on builder 54.2s (sync 0.3s, setup 20.8s, services 0.0s, steps 32.5s)
hosts: evidence ran locally: no free slot
hosts: setup failed on builder, ran locally
```

`show --json` has a `hosts` array with `type`, `host`, `kind`, `log_prefix`,
`seconds`, `timings` and `reason` per event. Absent fields are null; without events
the array is empty and the human output has no `hosts:` lines.

On close, Helmraiser tries to drop the run's worktree and run directory from each host
where it recorded a completed batch, unless the run is awaiting approval. Closing a
run also prunes finished and unknown run directories and their worktrees on those
hosts, retaining queued, live, resuming and awaiting-approval runs. Pruning leaves runs
dispatched from another data dir alone and skips a busy batch. If a retry requests the
same host while its old worktree is being dropped, its batch waits for the drop to finish
before using the host. Runs finished by CLI approval or rejection can therefore be pruned
on a later close that uses the same host. Cleanup leaves mirrors and local outputs in place.

With a mirror, the host first tries `git worktree remove --force`. If that fails, it tries
to unlock the worktree and retries with `--force --force`. As a last resort it repairs owner
permissions on directories and removes the tree directly, but only if the host's mirror
still lists that worktree or the worktree's `.git` file points to a worktree metadata
directory in that mirror (which Git may already have removed). If both ownership records
are gone, cleanup leaves the tree in place. It removes the run directory only after the
worktree is gone.

Look for `host_drop_failed` in `helmraiser log` for the run doing the cleanup. If recovery
fails, the reason includes the original Git exit status and diagnostic even if the retry
fails differently. Pruning counts passes in which the host refuses
a drop in the local `<data dir>/hosts/<host>/drop-<run id>.json` file. Transport failures do
not count, and a successful prune clears the file. After five refusals, Helmraiser records
one `host_drop_abandoned` naming the host and leftover run, then skips that run on later
prunes. Delete its JSON file to let a later prune retry the drop.

The host runs the same Helmraiser commit as the local process. A cleanup fix reaches the
host the next time the updated local process syncs code for a batch or a drop.

### Preflight and acceptance checks

`helmraiser preflight`, both checks in `probe`, `intake --check` and the checks that prepare
scout drafts use the project's **verify** opt-in. An evidence-only opt-in leaves them local. Acceptance checks
run verify steps followed by evidence steps as one verify batch, without collecting
evidence artifacts. They use project setup, environment and services, not task overrides.

The same fallback rules apply: an ineligible batch, no free host slot, a host operation
failure or a failed host setup sends the check to a local worktree. A failed step in a
completed remote batch does not run again locally. A local fallback says nothing about
whether the steps pass on the host.

There are no ledger events for checks. Text output from `preflight` and `intake --check`
shows `ran on <host>` with the elapsed time and sync, setup, services and steps timings, or
`ran locally: <reason>` after a fallback. In JSON, `preflight` reports `host` and a fresh
`intake --check` reports `check.host`: either `{name, seconds, timings}` for a remote batch,
`{name: null, fallback: <reason>}` after a fallback, or `null` without a verify opt-in.

On exit Helmraiser tries to drop the check's worktree and run directory on each host it
touched, even on interruption. A successful drop removes the check's local run lock file.
If a drop fails, preflight reports a warning and keeps the lock so a later prune can retry.
The host mirror stays in place and the local temporary check directory is removed.

## Monitoring

| Command | What it shows |
|---------|---------------|
| `helmraiser doctor` | Pi version and profile authentication, isolation availability, and data directory and ledger readiness. A missing ledger is informational and is created on first use, not by doctor; an existing ledger must open successfully. The reserved `vm` row is informational (`reserved; not implemented`). It includes informational [Leeboard diagnostics](#leeboard-optional). It also reports informational pnpm store filesystem and setup-write warnings without affecting readiness. It also lists the environment names stripped from runs, orphaned worktree metadata and phantom ledger runs for the current repository; phantom runs are informational until the next `work` reconciles them. When the repository declares `[[services]]`, it checks that `docker info` answers (not ready otherwise) and lists orphaned service containers |
| `helmraiser doctor --exposure [repo]` | Emits 12 stable component/probe rows (pi session, command, setup and service container × loopback, `~/.ssh` and SSH agent), or one JSON object. Loopback is a listener on a random host `127.0.0.1` (and `::1`) port, tried directly, through every proxy in the component's environment (HTTP `CONNECT`, forwarded `GET`, SOCKS5) and, from the container, through `host.docker.internal` and its gateway. Each row carries a positive control (`control: ok\|failed\|n/a`, `[control …]` in text): an allowed listener, a readable token file, or the same probe run on the host; a failed control makes the row `error`, never `blocked`. Exit 0 means every available target was blocked; 1 means exposed/error; 2 means evidence is incomplete because srt or Docker was skipped. An absent host SSH agent is a neutral skip. |
| `helmraiser status` | Queue depth, running runs, runs waiting for the worker to resume them, awaiting approvals, held tasks with their holder runs or unmet-dependency reasons, failures and landings in the last 24 h (`--json`: `failed` and `landed` lists, by when the run ended), provider spend and subscription routing headroom. It refreshes `status.json` only when its content changes |
| `helmraiser stats [--since 24h\|7d\|30d\|90d\|all] [--project PATH] [--json]` | Read-only run outcomes (including rejected pair arms), review breakdowns, cost, quality, latency, scout funnel, draft triage agreement and weekly trends |
| `helmraiser report [--since 24h\|7d\|30d] [--models [--by model\|setup\|pool]] [--json]` | Morning report: Landed, Awaiting your approval, Failed, Cost; `--models` appends a table grouped by implement model, whole setup, or implement model, task size, risk and pool control |
| `helmraiser progress <repo> [--since 24h\|7d\|30d] [--json\|--html] [--data-dir PATH]` | What moved one project: runs and spend by source, scout drafts and triage, other commits, and changes to the committed plan |
| `helmraiser progress --write [<repo>] [--json] [--data-dir PATH]` | Writes project progress pages, refreshes architecture maps and, without `<repo>`, writes a daily overview |
| `helmraiser architecture <repo> [--json\|--html\|--check] [--data-dir PATH]` | Shows the project's [architecture map](#project-architecture) from committed source code or checks its file placement |
| `helmraiser structure-note <run> [--json] [--data-dir PATH]` | Writes a [structure note](#structure-notes) and before-and-after pictures for a qualifying landed run |
| `helmraiser structure-note --pending [--project PATH]… [--json] [--data-dir PATH]` | Writes [missing structure notes](#structure-notes) for recent landings |
| `helmraiser preflight <repo> [--no-wait] [--run CMD]… [-- CMD…]` | Runs commands in a throwaway worktree of HEAD with the project's setup, services and the verify sandbox settings; prints each exit code, duration, output tail and hints for known sandbox failures. No ledger rows (see [Trying commands in the sandbox](#trying-commands-in-the-sandbox)) |
| `helmraiser probe <run> [--run CMD]… [--file PATH[=LOCAL]]… [-- CMD…]` | Compares commands on a run's recorded base and head (see [Comparing a run's base and head](#comparing-a-runs-base-and-head)) |
| `helmraiser clean [--project PATH] [--dry-run] [--json] [--data-dir PATH]` | Removes clean superseded or old failed/aborted worktrees and expires discarded review fix refs of old ended runs, keeping branches (see [Cleaning up failed runs’ worktrees](#cleaning-up-failed-runs-worktrees)) |
| `helmraiser ledger compact [--no-vacuum] [--no-run-files] [--json] [--data-dir PATH]` | Manually slims stored pi tool results and vacuums the ledger with the worker stopped (see [Compacting the ledger](#compacting-the-ledger)) |
| `helmraiser compare <run-a> <run-b> [--json]` / `helmraiser compare --variant-of <task> [--project P] [--json]` | Judges two runs blind, then reveals their setups (see [Comparing runs](#comparing-runs)) |
| `helmraiser eval implement <experiment> --out DIR --name NAME [--task ID]… [--json]` | Queues a past experiment's tasks in an eval data dir, each on a branch at its recorded base (see [Implement replay](#implement-replay)) |
| `helmraiser eval review <cases.json> --variant V… [--case ID]… [--out DIR] [--max-cost USD] [--repeat N] [--review-model M] [--skill DIR]… [--dry-run] [--json]` / `helmraiser eval report <out> [--json]` | Replays past review stages under reviewer variants and scores them against labelled defects (see [Review replay](#review-replay)) |
| `helmraiser scout <repo> [--lens NAME] [--max N] [--force]` | Runs one read-only scout session and writes validated, non-ruling candidates as draft task files (see [Scout drafts](#scout-drafts)) |
| `helmraiser drafts [--project P]` / `drafts drop <task> --reason TEXT [--class CLASS]` | Lists pending scout drafts, or retains one as dropped with its reason and optional class |
| `helmraiser drafts auto-queue <repo> [--json] [--data-dir PATH]` | Reconsiders a project's triaged scout drafts and automatically queues at most one |
| `helmraiser drafts report <task> --reason TEXT [--json]` | Keeps a draft with its reason and removes it from pending drafts |
| `helmraiser drafts promote <task> [--json]` | Returns a reported task to pending drafts without queueing |
| `helmraiser drafts close-reported [--project P] [--dry-run] [--json]` | Closes reports past the configured age, or previews what would close |
| `helmraiser drafts list --reported [--project P] [--json]` | Lists reported scout and manual tasks with their reasons and report times |
| `helmraiser drafts request <repo>…` / `drafts request --cancel <repo>…` | Requests safe worker-driven scouts for chosen focus projects, or cancels pending requests |
| `helmraiser wait <ref>` | Blocks silently until owner attention or completion; one result object with `--json`, including the current discarded review fixes for a run (see [Waiting for a run](#waiting-for-a-run)) |
| `helmraiser log <run> [-f] [--since-id N] [--json] [--type T]… [--no-session] [--reveal]` | A run's ledger events as a timeline, or JSONL with `--json`. Repeat `--type` to match any of the exact types listed. `--no-session` drops events with source `pi`, not a list of event types. Both filters combine with `--since-id` in either format, including when following. No matches produce no output. `-f` follows until the run is terminal or awaiting approval (plan, scope or merge); invoke it again after resumption to continue following. A run of an unpicked pair hides its setup (see [Blind until the pick](#blind-until-the-pick)) |
| `helmraiser show <ref> [--json] [--reveal]` | State, models, limits and discarded review fixes by run ID, short/full task ID, or unique run prefix (see [Showing one run](#showing-one-run)); a pair's two runs side by side for a task with a pair |
| `helmraiser diff <ref> [X\|Y] [--json]` | A run's diff against its base commit, by run or by task and pair label (see [`wait`, `show` and `diff` by task](#wait-show-and-diff-by-task)) |
| `helmraiser pick-packet <task> [--out PATH] [--json]` | Writes the file a judge reads to pick between a pair's runs (see [The pick packet](#the-pick-packet)) |
| `helmraiser attach <run> [--stage implement\|review\|plan] [--exec] [--reveal]` | Prints the `pi --session-dir … --session …` command that opens the run's pi session; `--exec` runs it. Refused for a run of an unpicked pair without `--reveal` |
| `helmraiser queue list\|next\|pause\|resume` | Inspect and control dispatch; `pause --minutes N` auto-resumes, and `resume` also clears automatic provider holds, not manual ones |
| `helmraiser queue remove <task>` | Take one `queued` task out of the queue by full task id (`<project-slug>:<id>`) or a unique bare id; it returns to `draft`, the file is untouched, and `intake` queues it again |
| `helmraiser caps [on\|off\|reset]` | Show subscription usage, elapsed window share, routing headroom and dollar spend, or control cap enforcement |
| `helmraiser caps hold <provider> [--until <when>] [--reason <text>]` / `helmraiser caps release <provider>` | Set a manual subscription hold or remove a manual or automatic hold (see [Manual provider holds](#manual-provider-holds)) |
| `helmraiser worker start [--project P]… [--max N] [--max-parallel N] [--no-caps] [--no-notify]` | Starts `work --watch --json` with those options in the background, detached from the terminal; stdout and stderr go to `<data-dir>/worker.log`. The pid, start time, argv, log path, project scope (`projects`: the `--project` values or `null` for all; `exclude_projects`: from config when no `--project` is given) and `max_parallel_runs` are recorded in `<data-dir>/worker.json`. Refuses a second start while a worker is running |
| `helmraiser worker status` | `running`, `exited` or `none` for the background worker, with pid, start time, argv, log path, its children against its limit (`runs: 1 of 2` and one line per child, with draft passes labelled) and the last 5 log lines |
| `helmraiser worker stop` | Writes the stop request the worker honours; it starts no new children, terminates a pending structure-note pass, lets runs, scouts, batch jobs and draft passes finish, then prints the batch summary and exits. A no-op (exit 0) without a running worker |
| `helmraiser abort <run-id> --project-dir <repo>` | Stops one exact run through its process lease (SIGTERM, then SIGKILL after a grace period); if no worker is alive, it also closes the ledger run as aborted. On one run of an unpicked pair, or with the pair's task id, it aborts both runs (see [Aborting a pair](#aborting-a-pair)) |

`<run>` accepts a full run ID or a unique prefix. `abort` needs the full UUID4.

Newly recorded pi tool results are stored as text character and image counts, not
result content, in the ledger's `run_events` table and `runs/<run>/events.jsonl`.
The `helmraiser log` timeline shows these counts for `toolResult` messages, and
`--json` shows the stored summary. The full content stays in pi's session file
under `runs/<run>/sessions/`. Existing events are not rewritten automatically.

Review fix decisions record two Helmraiser events at stage `implement`:

- `review_round_abandoned`: `round`, `reason`, `failed_steps` (names from the last
  verify in that round, or `[]` if none ran), and `ref` and `commit` for the local
  snapshot. Both snapshot fields are null when no work was saved; `save_error` is
  present only if saving failed. Older events may have only `round` and `reason`.
- `review_round_skipped`: `{"reason": "no iterations left"}`. No fix round started.

### Project progress

```bash
helmraiser progress <repo> --since 7d --json
helmraiser progress <repo> --since 7d --html > progress.html
```

`progress <repo>` reads an existing ledger and the repository's Git history. In this live
mode a subdirectory or linked worktree resolves to the primary checkout. The default window
is `24h`; it accepts `<n>h` and `<n>d` like `report`. Live bounds are inclusive. Plain text is
the default; `--json` and `--html` are mutually exclusive. Both human formats show a headline
and omit empty sections. `--html` prints a self-contained page to stdout, with light, dark and
print styles, minute-precision UTC times, and no chart in live mode. In the live example, the
shell redirection, not Helmraiser, writes the file.

The HTML header shows the project name, full path, window dates and key figures. Below it are
landed runs, live in-flight runs if any, issues and tasks that changed, drafts kept for later
and dropped (with reasons), then folded sections for other commits and triage agreement.
Text and project HTML show the title and saved automatic queueing reason of drafts still in
`draft`. “Waiting for its turn” lists drafts with a current `queue` verdict held by a pause,
an experiment, an unfinished automatic task, a weekly limit, a busy or interrupted pass, or a
base that moved before or during a check. “Left for a person” lists the other refusals, including
ones whose draft does not have a current `queue` verdict.
Empty sections are omitted.
Open a landed line for the run ID, exact spend, review rounds, diff size, reason (with inline
code) and pull request. Text and expanded HTML details show the recorded estimate beside the
landed run's spend, for example `$1.0700 (estimated $3.00)`. A run without a recorded estimate
shows only its spend. Open a reported draft's “Promote this draft” fold for its command.
Issues show the first word of each status without Markdown marks, with the full text folded
when there is more. HTML omits a reported or dropped draft if its task ID already appears in a
landing in that window. The text report, JSON lists and headline decision counts are not filtered.

Below a landed run, text and HTML show `Test that now fails when its behaviour breaks: "<name>"`
for one name in `proved`, or `Tests that now fail when their behaviour breaks: "<name>"; "<name>"`
for several. The line stays visible when the run's details are closed.
The saved structure note's title and explanation follow when available. Project HTML also
draws its before-and-after pictures. The structure facts follow:
new connections, removed connections, new dependencies, new files and removed files, omitting empty
categories. Notes and facts stay visible when the run's details are closed. A new connection that
makes the imports go both ways says “these two now depend on each other”. Each file shows its part
name in brackets (or `[unplaced]`), with up to five files per list followed by `and N more` if needed.
If the comparison is unavailable, the report shows one `Structure unavailable: <reason>` line,
muted in HTML. A null comparison adds no facts.

A task whose `source` starts with `scout` is labelled `auto` if it has `queued_by: helmraiser`
and `scout` otherwise. Other tasks are labelled `manual`. Landed runs, in-flight runs and run
spend use the ledger task snapshot for these labels. If that snapshot and the run's saved task
declaration disagree about whether the run was automatic, the run's declaration takes precedence.

The live JSON object has these fields:

- `project`: the primary checkout path. `window`: `{since, from, to}`, with UTC ISO times.
- `headline`: `drafts_proposed`, `drafts_queued_by_hand`, `drafts_queued_automatically`,
  `drafts_reported`, `drafts_dropped`, `drafts_auto_closed`, `runs_landed`, `runs_in_flight`,
  `cost_by_source_usd` (`manual`, `scout`, and `auto`), `triage_sessions`, and `triage_cost_usd`.
  Draft counts use the stored creation, queue, report and drop times. To classify a queue,
  the report applies the same source rule to the first run at or after the stored queue time.
  With no such run it uses the ledger task snapshot alone. A manual requeue that retains the
  original timestamp does not turn an automatic queue into a human decision. Text and project
  HTML show both queue counts:
  `drafts_queued_by_hand` excludes `drafts_queued_automatically`, but both kinds of scout draft
  count toward the other draft figures. Drops marked `closed_by: helmraiser` count only toward
  `drafts_auto_closed`, not `drafts_dropped`.
  Run spend includes failed and ongoing work and counts plan cost at run start, iteration
  cost at iteration end (or start), and
  remaining run cost at run end (or start), or at the start of the latest iteration if
  it is unfinished. It excludes batch, triage and structure note spend. Triage sessions and their
  recorded cost are counted separately by session start time.
- `landed`: newest landing first, with `{run_id, task_id, title, source, why, cost_usd,
  estimate_usd, review_rounds, pr_url, files_changed, insertions, deletions, landed_at, proved,
  structure, structure_note}`.
  `landed_at` is the
  landing time in UTC ISO 8601. A locally merged run uses its end time. A PR landing needs
  a current `landed` run and a successful latest `land`
  attempt not superseded by rework; it uses the merge event time, not delivery time.
  `record-landed` uses its `landed_outside` event time. `why` is the first paragraph of
  the task snapshot's `## Goal`. Longer paragraphs are cut at a word boundary at or
  before 400 characters, with `…` appended. Cost is for the whole run. `estimate_usd` is the
  estimate recorded at the run's first start, or `null` if no estimate was recorded.
  Diff counts use the range from the merge base of `base_commit` and the most recent
  non-null iteration `commit_sha` (by iteration number) to that iteration commit. If no
  iteration commit is recorded or Git cannot find the merge base, the report falls back to
  `base_commit..head_commit`. All three counts are `null` when Git cannot calculate them,
  and zero for an empty diff.

  `proved` lists test names from the run's saved task declaration (or the ledger task snapshot
  if the run has none). It takes the trimmed text after `MUTANT SURVIVED:` from `red_output`
  values that start with that marker on the task's own `verify` steps with `red_on_base: true`.
  Names are in step order, without duplicates; the list is empty if nothing qualifies. These
  declared markers identify tests that now fail against broken behaviour; the report does not
  read raw test output.

  `structure` compares the same committed endpoints with `docs/architecture/map.toml` from the
  run's last commit applied to both. Each endpoint uses its own committed import alias configuration.
  It is `null` if there is no map at that commit or no structure change, and
  `{"unavailable": "<reason>"}` if the range or relevant committed data cannot be read.
  Otherwise it has all five lists:

  - `files_added` and `files_removed`: full lists of `{path, part}` sorted by repo-relative path,
    where `part` is `{id, name}` or `null` for an unplaced file. Only regular Python, TypeScript
    and JavaScript [source files](#project-architecture) under the map's source directories count.
    A rename is a removal and an addition.
  - `links_added` and `links_removed`: `{from, to}` pairs sorted by part IDs, with `{id, name}`
    at each end. Gaining the first import or losing the last one counts; a change in the count
    while the pair remains linked does not. Added pairs also have `mutual`,
    a Boolean that is true if the reverse import exists after the change.
  - `dependencies_added`: sorted names added across committed `pyproject.toml` and `package.json`
    files. Each endpoint selects its own manifests using the newer map: root manifests and nested
    manifests with a placed or unplaced source file in their directory or below it. Paths with a
    `node_modules` component are excluded. Python names come from `[project].dependencies`,
    `[project.optional-dependencies]`, and the keys of `[tool.poetry.dependencies]` (except
    `python`), `[tool.poetry.dev-dependencies]` and `[tool.poetry.group.<name>.dependencies]`.
    Python names are lowercased and runs of `-`, `_`, and `.` become `-`. JavaScript package names
    come from `dependencies`, `devDependencies`, `optionalDependencies` and `peerDependencies`,
    exactly as written. Names are combined per language before comparison. Version changes and moves
    between dependency groups or subprojects do not count as additions.

  `structure_note` is the latest checked successful note for this run, or `null` if there is none.
  It is `{title, text, before, after}`. Each picture has `boxes` (`{id, name, detail, at, new}`,
  with `at` a zero-based `[column, row]`) and `arrows` (`{from, to, label, new}`, using box IDs).
  A failed attempt does not hide an earlier success. A note saved after the reporting window still
  describes a landing inside it. The internal weekly trend rows do not include notes.
- `in_flight`: `{run_id, title, source, status, pending}` for current nonterminal runs,
  regardless of age. `pending` is the pending approval kind or `null`. An open PR whose
  run is already terminal is not in flight or counted as landed just for being open.
- `drafts`: `reported` rows `{task_id, title, reason, promote_command}` and `dropped` rows
  `{task_id, title, class, reason, auto_closed}` (`class` can be `null`). `auto_closed` is `true`
  for automatic closures and `false` for other drops. The text and HTML reports label
  automatic closures “closed automatically”. Each list uses the latest recorded
  transition of its kind, even if the draft has since moved on. The promote command
  shell-quotes the full task ID and works only while the draft is still reported.
  `waiting_for_a_turn` lists temporary project-wide refusals, busy or interrupted passes, and
  base movement before or during the acceptance check for drafts with a current `queue` verdict;
  `left_for_a_person` lists other refusals. Both use
  `{task_id, title, reason}` for tasks still in `draft` when the report is built. They take
  `queued: false` results from `auto-queue.json` under the ledger's
  data directory, only for scouts of this project that ended in the window. Rows are ordered by
  newest scout end time, then file order within each scout. The first valid refusal per task wins
  across both lists. Missing, unreadable or malformed files and malformed items are ignored.
  Each list is empty if it has no qualifying results. Trend rows do not read these files.
- `other_commits`: `{sha, subject, committed_at}` on the primary checkout's current
  branch, oldest first by committer time. A commit is excluded if its `git patch-id --stable`
  matches a commit in a confirmed landed run's effective range (the same range used for
  diff counts), or if it is a merge commit recorded as a confirmed landing's `head_commit`.
  This applies even to runs that landed outside the window. The list is empty if no
  branch is checked out.
- `plan`: changes from the latest reachable commit strictly before the window to the
  latest reachable commit at or before the window end, both by committer time. Working-tree
  edits and later commits are ignored.
  `tasks` has `added` and `removed` lists of `{id, title}`, matched by ID from
  `T-<n>` headings in `TASKS.md`, which require a title. `known_issues` has `opened` rows
  `{id, title, status}` and `status_changed` rows `{id, title, old_status, new_status}`, from
  `KI-<n>` headings in `docs/known-issues.md`, which allow an optional title but require a
  `- Status:` or `- **Status:**` line. Both heading types accept two, three, or four hashes
  and strip one optional `—`, `–`, `-`, or `:` between the ID and title. A colon can follow
  the ID directly, as in `KI-7: Title`.
  With no earlier commit or a file absent from that commit, the baseline is empty.
  Files absent at the window end, unreadable or unrecognized files, and categories
  without changes are omitted. The plan is empty if no commit is at or before the window end.
- `triage`: all-time agreement for the project through report time, distinct from the
  windowed triage session count and cost in `headline`. The fields are `decided`, `agreed`,
  `agreement_rate`, `gate_held` (the size or risk gate would hold a draft the owner queued),
  and `queue_on_wrong` (triage would queue a draft the owner dropped as `wrong`). The
  object is `null` if the ledger has no triage tables or no project session through report
  time. With a session but no comparable decisions, `agreement_rate` is `null`. Text and
  HTML show these aggregates as “Triage agreement to date”, without printing individual verdicts
  or their reasons. The “Waiting for its turn” section does imply a current `queue` verdict.

#### Written progress pages

```bash
helmraiser progress --write
helmraiser progress --write <repo> --json --data-dir PATH
```

`progress --write` runs one publication pass using the selected data directory
(`--data-dir`, otherwise `$HELMRAISER_DATA_DIR` or `~/.helmraiser`). It selects projects with
at least one ledger task created or updated in the last 30 days, using `tasks.updated_at`.
Pass the project root to restrict the pass to one project. Write mode uses the absolute
path as registered, resolving symlinks only if that path has no ledger tasks. It does not
map a subdirectory or linked worktree to its primary checkout. Each page uses the registered
path for ledger activity and the primary checkout for Git history. `--write` cannot be
combined with `--html` or `--since`. Without `--write`, `<repo>` is required.

Project pages go in `<data-dir>/reports/<repo-name>-<hash>/`, where `<hash>` is the first eight hex
digits of SHA-256 of the project path as stored in the ledger:

- `daily-<YYYY-MM-DD>.html`: the previous UTC day, midnight to midnight.
- `weekly-<YYYY>-W<ww>.html`: the previous ISO week, Monday 00:00 UTC to the next Monday
  00:00 UTC. The filename uses the ISO week-year and week of the completed week.
- `architecture.html`: the current map from the primary checkout's `HEAD`, with activity
  measured through the time of the pass. It is refreshed before the dated pages, even when
  both dated windows are quiet or their pages already exist. Dated pages already on disk are
  unchanged. If the committed map is absent, new dated pages do not link to an old
  `architecture.html`. If the refresh fails, new pages still link to any existing regular
  `architecture.html`, and the project's `error` records the failure without stopping its
  dated pages. Neither case deletes the old file.

Written daily and weekly windows include the start and exclude the end. They omit in-flight runs, which
only describe the present. Both pages chart scout and manual landings over the seven UTC days
ending at the window's exclusive end. Automatic landings count in the scout bars. The weekly
page groups landings by UTC date, newest first, with each day folded under its date, count and
whole-run cost. Its folded “Weekly trend” table has one row per UTC date: runs landed, windowed
run spend, scout-sourced runs landed (including automatic ones), “Started automatically” (the
subset landed that day), and scout drafts queued by hand, reported, dropped by the owner or
closed automatically. The share worth queueing counts only decisions by people: queued by hand
divided by the sum of queued by hand, reported and owner-dropped. It is blank when that sum is
zero. Automatic queueing is not a decision by a person; automatic closures are excluded because
they were already counted when reported.

A missing dated project page is written only if the window contains a landing, a reported or dropped
draft to show, a draft listed under “Waiting for its turn” or “Left for a person”, a committed
issue or task change, or another commit. A listed refusal is enough on its own; a successful
automatic queue result is not.
Triage agreement, spend and earlier chart activity do not make a window active. Existing pages
are skipped, never deleted, even if the window would now be quiet.

After the project pages, `progress --write` without `<repo>` also publishes
`<data-dir>/reports/overview-<YYYY-MM-DD>.html` for the previous UTC day. A repository-scoped
command writes no overview. If another overview write is in progress, the attempt reports an
error without waiting. Daily, weekly and overview pages show the same proof line, explanation
and facts below landed runs and reuse structure comparisons within one publication pass. Only the
daily and weekly project pages draw the pictures. Existing dated pages are kept without rebuilding them.
`<data-dir>/reports/index.html` is a copy of the newest overview by report date, even if
writes finish out of order across UTC midnight. A missing or older index is repaired from
that newest page.

The overview is self-contained and records the UTC snapshot date and time. It shows a
seven-day chart of scout and manual landings, with automatic landings in the scout bars.
The headline shows counts of changes and of landed runs that needed no review fix (zero review
rounds), plus how many of that day's scout landings started automatically, if any. The overview
shows spend on runs, scouts and draft triage. The draft breakdown shows counts for “Hand-queued”,
“Auto-queued”, “Reported” and “Dropped” for the day, plus “Waiting”: scout drafts still in
`draft` at collection time, regardless of age. This is not a count of the “Waiting for its turn”
list. The overview does not list automatic queueing refusals or their reasons. Scout spend is
recorded cost for scouts started in the day, excluding those still running. Failed scouts are
listed by when they ended, and
landed runs are grouped by project with details folded. Every selected project is listed,
including quiet ones. The per-project rows omit reported and owner-dropped drafts whose tasks
landed that day, by task ID. The overall draft breakdown keeps the raw decision counts.
Links are relative and point only to existing daily pages for that date. A project whose data
cannot be fully read is named with its diagnostic and excluded from the day's activity totals.
“Waiting” still includes its draft count when the ledger is readable but Git is not.

**Needs you** combines the completed day's activity with current ledger state at the snapshot.
It still shows available ledger alerts for projects with unreadable Git data and names any
projects it could not fully check:

- Any run with a pending approval, regardless of when it started, with the approval kind
  and how long it has been pending.
- A run that failed during the day, unless its task is currently queued, has landed, or
  has a later run.
  Failure reasons for unpicked experiment pairs hide model names and worker skill paths.
- A committed `TASKS.md` task that was `waiting` at the window end but not at the start,
  with its `Summary` if present. It uses the project page's plan revisions and accepts
  `- Status:` and `- **Status:**`, and the same two styles for `Summary`.

The watching worker checks for pages during its hourly sweep, attempting one publication
per UTC day per worker process for projects in scope. It first starts a private background
[pass for missing structure notes](#structure-notes). It publishes when the pass exits (even
on error) or after 20 minutes, whichever comes first, using the UTC date of the sweep even
if the pass crosses midnight. If the pass cannot start, the worker publishes immediately.
At the deadline the pass can keep running: late notes can appear in a later weekly
publication, but an existing dated page is never rebuilt. If the next day's sweep finds
that pass still running, it won't start a second one in parallel or wait more than 20 minutes
from the new sweep.

The worker selects projects for both the project pages and the overview before starting
the note pass, so a task starting during the pass cannot remove its project from either.
If project discovery fails, the worker still attempts the overview, and it logs written
paths and errors separately. Manual `progress --write` does not start a note pass. It
prints results by project, with `Overview` last when written unscoped.
`--json` returns project entries `{project, written, skipped, quiet, error}`. `written`,
`skipped` and `quiet` are lists of paths; `error` is a string or `null`. Each `quiet` path is
where a page would have been written had something moved. Text output says `Nothing moved`
for each such path. The final overview entry has `project: null` and no `quiet` field.
A project's failure does not stop the remaining projects, and an overview failure does not
suppress project results. The command exits 1 on error, after printing the full list if
project processing completed.

Reports are private local files in mode `0700` directories, written atomically and never
committed by Helmraiser. Existing dated project pages are skipped before building their reports.
Dated publication considers only the previous day and previous week; there is no backfill or
per-run page.

### Project architecture

```bash
helmraiser architecture <repo>
helmraiser architecture <repo> --json
helmraiser architecture <repo> --html > architecture.html
helmraiser architecture <repo> --check
```

The command reads the map and source files from `HEAD` in the named checkout, including a linked
worktree or a subdirectory. Uncommitted and staged edits do not appear. Text is the default;
`--json` returns data and `--html` writes a self-contained SVG map with foldable part details.
The HTML title uses the primary checkout's folder name. These modes open the ledger read-only and
use the canonical primary checkout path for its project key. Choose the ledger with
`--data-dir PATH` (otherwise `$HELMRAISER_DATA_DIR` or `~/.helmraiser`). A missing ledger or a
default ledger hidden by the sandbox leaves activity unavailable; it does not prevent reading the
map. No ledger is created.

`--check` does not open the ledger. It exits 0 for a valid map with no unplaced files or stale
patterns, or 1 with the placement diagnostics or a keyed error. An unparsed file is listed in
reports, but does not by itself fail the check. A missing committed map prints a plain
message and exits 2 in every mode. Other map and read errors exit 1 (`--json` emits an error object).

Define parts and arrows in the committed UTF-8 `docs/architecture/map.toml`. See
[Helmraiser's map](architecture/map.toml) for a complete example:

- `[parts.ID]`: 1–16 parts, with IDs of 1–48 ASCII letters, digits, underscores or hyphens.
  Each requires `name` (up to 64 characters), `summary` (up to 160), `at = [column, row, width]`,
  and a nonempty `files` array. Use zero-based columns and rows, positive widths and
  nonoverlapping positions inside the four-column grid. Optional `shared = true` puts the
  part at the bottom of the map and omits its arrows.
- `[[flows]]`: up to 24 arrows, each with `from` and `to` part IDs and an optional `label`
  (up to 64 characters). These arrows describe how work flows, not which parts import each other.
- File patterns are case-sensitive, repo-relative exact paths or directory paths ending in `/**`,
  up to 512 characters. An exact path wins over a directory match. Two different parts may not
  claim the same file at the same rank. Tracked regular source files under those directories
  (including the parent directories of exact paths) are checked for placement. Unclaimed files
  are unplaced; patterns matching no such file are stale. A shadowed match is not stale.
  Exact paths cannot contain `[` or `]`; use a containing directory pattern such as `pages/**`
  for a route file like `pages/[id].tsx`.
- Source extensions are `.py`, `.ts`, `.tsx`, `.js`, `.jsx`, `.mts`, `.cts`, `.mjs` and `.cjs`.
  For TypeScript and JavaScript only, declaration files (`.d.ts`, `.d.mts`, `.d.cts`) and tests
  (`.test` or `.spec` before the extension, or anywhere under `__tests__` or `__mocks__`) do not
  count as sources or import targets. An exact pattern naming one of them is stale.

Import counts come from Python syntax, including imports inside functions, and resolve against
committed Python files, not installed packages. A relative import starts in the importing file's
directory and goes up one level per extra dot, stopping at the repository root. An absolute import
first tries the parent of the outermost ancestor directory with a committed `__init__.py`, without
climbing above the repository root. If no such ancestor exists, it starts in the importing file's
directory. The repository root and conventional `src/` layout remain fallbacks. At each step of a
dotted name, the first module or initialized package wins.
If neither exists, the search continues in all matching plain directories. A `from` import
uses the first complete match for its base. Without `src/__init__.py`, both
`from src import worker` and `import worker` can link to `src/worker.py`. With that initializer,
`src` is a package, not a source root. An explicit package re-export counts as a link to its
`__init__.py`, even if a submodule has the same name.

For TypeScript and JavaScript, the map reads literal specifiers in imports, re-exports, `import()`
(including in types), and `require()`. Relative paths start at the importing file's directory and
cannot climb above the repository root. The first matching committed script source wins:

1. The TypeScript source for a JavaScript extension: `.js` tries `.ts` then `.tsx`; `.jsx` tries
   `.tsx`, `.mjs` tries `.mts`, and `.cjs` tries `.cts`.
2. The exact path.
3. The path with each script extension appended, in the order listed above.
4. An `index` file under the path, with the same extension order.

Other specifiers can match `compilerOptions.paths` aliases. The search walks up from the importing
file and uses the first directory with a valid `paths` object in a committed `tsconfig*.json` or
`jsconfig.json`. It combines the configurations in that directory in filename order, keeping the
first definition of each alias. An exact alias wins; otherwise the matching `*` pattern with the
longest prefix wins, with ties going to the first definition. Targets are tried in order using the
same file lookup, relative to the config directory or that file's `baseUrl`. Configs can contain
comments and trailing commas. `extends` is not followed; it can refer to an uncommitted package.
An unreadable or invalid config encountered during the search is ignored and listed under
`unparsed`, as are script sources that are not valid UTF-8.

Script resolution never looks in `node_modules` or at checkout files. Unresolved specifiers
(such as unaliased packages or assets) and links to unplaced files are ignored. Python and script
files do not link to each other. Each directed file pair counts once, grouped by the two parts
involved. Activity counts runs that landed in the seven days through the report time and touched
source paths in the part in their own Git range. Each run counts once per part; ranges that could
not be read are reported separately.

### Structure notes

```bash
helmraiser structure-note <run> [--json] [--data-dir PATH]
helmraiser structure-note --pending [--project PATH]… [--json] [--data-dir PATH]
```

You can run either mode by hand after landing. The watching worker also runs `--pending`
for projects in its scope before [publishing progress pages](#written-progress-pages).
A run qualifies when the progress report has structure facts: an added or removed connection
between parts, an added direct dependency, or an added or removed source file, including an
unplaced file. A run with no structure change or no committed
map is skipped. A PR must be merged, not just opened. In single-run mode, an unknown or unlanded
run, an unpicked experiment pair, or unavailable structure data is an error. An explicit run
requests a fresh note even if it already has one. Only checked notes written after the latest
rework request (if any) are current; progress pages show the latest current success.

The prompt uses the same run-owned Git endpoints as the progress facts, not the current branch tip
or checkout edits. It contains part names and summaries from the run's last committed map, the
structure facts, the ledger task snapshot's body, and the patch for changed regular Python,
TypeScript and JavaScript sources under the map's source directories and changed manifests selected
by the same rule as the [structure facts](#project-progress). Lock files are left out. The task
body and patch are redacted using known values from the task's declared environment. The patch is
cut at 60,000 characters after redaction, and the prompt says when that happened. Patch generation
requires a Git version with `--attr-source` support so it can use committed attributes; older
versions are asked to upgrade rather than falling back to checkout attributes.

Each attempt uses the project's configured Pi `review` profile, not the run's recorded
model or the task's override. The command skips a held provider or one at or above `stop_at`.
The session runs for at most five minutes in a private temporary directory with the intake sandbox
policy, no tools, skills, saved session or context files. A quota error holds the provider as in
scout triage. A Pi usage contract error pauses queue dispatch, without changing the landed run.

Each structure note text may be up to 50% longer than the prompt asks for, rounded down to a whole
character, but exceeding that limit fails the whole note.

Every attempt appends one `structure_note` run event from `helmraiser` with `outcome` (`succeeded`
or `failed`), `model`, `cost_usd`, `tokens_in`, `tokens_out`, and either a checked `note` or an
`error`. An invalid reply is a failed attempt; the raw reply is not saved. Note spend stays in that
event and is not run spend. The run's status, verdict and cost are unchanged. Quota and
interruption failures carry `failure_kind: "quota"` or `"interrupted"`. A provider skip records
no event, nor does a single-run refusal before Pi is attempted. In a pending pass, a per-run
preparation failure (or interruption before the Pi attempt) records a failed event without model or usage.

For a single run, exit 0 means success or a reported skip; a refusal or failed attempt exits
nonzero. Text output prints the title and explanation, or the skip/error reason. `--json` returns
one object: `run_id` plus the attempt payload (or `outcome: "skipped"` and `reason`), or an `error`
on refusal.

**Pending pass.** `--pending` looks at runs that landed in the last eight days in registered
projects, newest landing first. Repeat `--project PATH` to select projects explicitly. Without
`--project`, the pass leaves out `worker_exclude_projects`, as `work` does. Projects whose
directories are gone are omitted. `--project` is only valid with `--pending`, and `--pending`
cannot be combined with a run ID.

The pass omits runs with a current note, runs in unpicked pairs, runs without structure changes,
and runs with two counted failures since their latest rework. It tries a run at most once per
pass. A bad reply, timeout, or other counted failure gets one retry on a later pass. Provider quota
and interruption do not count toward those two failures: neither tells you whether a note can be
written for the run. The pass makes at most ten Pi calls. Skips for a held provider or `stop_at`
do not use that allowance, so the pass can still try a run that uses another provider.

Only one pending pass runs per data directory. A second waits up to ten minutes, then checks the
ledger again after acquiring the lock. A lock timeout or another pass-level error exits nonzero.
A completed pass exits 0, even with failed rows or nothing to do. SIGTERM or Ctrl-C stops the pass,
reports the partial results, and exits 130. Text prints one line per attempted run, provider skip,
or failure. `--json` prints one object, `{"notes": [...]}`, with `run_id` and `project` on every row
alongside the result payload. Runs that need nothing are not listed.

### Compacting the ledger

Run `helmraiser ledger compact` by hand. First run `helmraiser worker stop` and
check `helmraiser worker status` until the worker has exited. Stop or wait for any
live runs and running batch jobs. Keep the worker, manual runs, and batch jobs
stopped until compaction finishes. If you use `--data-dir PATH`, use the same
path for the worker commands. If compaction reports a pending ledger upgrade,
resolve the reported reason before retrying.

Compaction replaces historical pi tool results with text character and image
counts in `run_events` and its `runs/<run>/events.jsonl` mirrors. It leaves pi's
full session files under `runs/<run>/sessions/` untouched. Use `--no-run-files`
to leave the mirrors untouched too.

SQLite `VACUUM` runs by default. Compaction sets SQLite's `temp_store_directory`
to the resolved database file's directory and restores the previous setting
when done. It skips `VACUUM` if the filesystem has less free space than the
current main database file size. A low-space skip is not an error; `--no-vacuum`
skips this step explicitly. Reported sizes cover only the database and WAL, not the
mirrors: the human output uses MB and `--json` reports bytes. If compaction
fails partway through, completed batches of rows and replaced files stay changed.
It is safe to rerun the command; already slimmed results are left unchanged.

### Waiting for a run

```bash
helmraiser wait <ref> --json
helmraiser wait <ref> --until end --timeout 600 --interval 5 --json
```

An exact existing batch job ID takes precedence (see [Waiting for a batch job](#waiting-for-a-batch-job)).
Otherwise `<ref>` resolves in this order: exact run ID, task ID, unique run-ID prefix.
A task ID is either the full `<project-slug>:<id>` (including a leading `-`,
without needing `--`) or a bare ID unique across all projects. Ambiguity errors
list the matching full task IDs or run IDs. Run refs stay pinned to that run;
task refs follow the latest run by `started_at`, re-read on each poll. If a task
starts out `queued`, all its existing runs are ignored as history: wait for a
new run. A nonqueued task without a run is an error naming its status.

`--until attention` (default) stops at `awaiting_approval` (plan, scope or merge)
or a terminal status. `--until end` stops only at `landed`, `failed` or `aborted`.
In particular, `starting`, `aborting` and `resuming` keep waiting. A run parked for
reviewer quota is `resuming` at `review`, not a failure or a request for approval.
`--timeout` defaults to unlimited; zero checks once without sleeping. `--interval` defaults to 10 seconds.
Both accept finite seconds; timeout must be nonnegative and interval at least 1.
The condition is checked before sleeping, and sleeps never pass the deadline.

Waiting only reads the ledger: it writes no status file, starts no work and takes
no owner action. There is no intermediate output. On return, `--json` prints one
object with these fields; errors instead print `{"error": "…"}`. Ctrl-C is silent.
Human output summarizes the run, optional details and approval guidance. For a run
awaiting merge approval at the rework tripwire, it adds a rethink hint after the
approve line. A human timeout notice goes to stderr.

| Field | Type | Meaning |
|-------|------|---------|
| `run_id` | string or null | Followed run; null while waiting for a new run |
| `task_id` | string | Full task ID |
| `status` | string | Run status, or task status (`queued`) without a new run |
| `pending` | string or null | `plan`, `scope` or `merge` while awaiting approval, otherwise null; absent approval records default to `merge` |
| `verdict` | string or null | Review verdict |
| `cost_usd` | number or null | Run cost rounded to four decimal places |
| `failure_reason` | string or null | Failure reason, including `rejected` |
| `branch_name` | string or null | Run branch |
| `pr_url` | string or null | Pull request URL |
| `stage` | string or null | Run stage |
| `project` | string or null | Project path |
| `started_at` | ISO-8601 string (UTC) or null | Run start time |
| `ended_at` | ISO-8601 string (UTC) or null | Run end time |
| `timed_out` | boolean | Deadline elapsed before the condition was met |
| `discarded_fixes` | array | Current [discarded review fixes](#discarded-review-fixes), empty without a run or while blinded |
| `scope_request` | object, optional | Pending scope request `{paths, reason}`, when available |
| `coordinator_reworks` | integer, optional | Feedback reworks, excluding rebase-only requests; present only when `pending` is `merge`, including zero |
| `rethink_task` | boolean, optional | At least two coordinator reworks; present only when `pending` is `merge` |
| `parked` | object, optional | `{provider, until}` for `resuming` at `review` while the reviewer's provider hold is active. `until` is epoch seconds and `provider` is `hidden` for a blinded run |

A task timing out without an eligible new run keeps `task_id`, `status: "queued"`
and `timed_out: true`. `discarded_fixes` is `[]`; all other required fields are null.
Optional fields are omitted.

A task whose latest run is one of a pair is waited for as the pair, and its object has
one more field, `pair`: see [`wait`, `show` and `diff` by task](#wait-show-and-diff-by-task).
Each poll reads the ledger in one snapshot. The `failure_reason` of a run of an unpicked
pair names no model (see [Blind until the pick](#blind-until-the-pick)).

`wait` has different exit codes from other commands:

| Code | Meaning |
|------|---------|
| 0 | Condition met without failure: awaiting approval or `landed` |
| 1 | Run ended `failed` or `aborted`; rejection is `failed` with reason `rejected`. For an unpicked pair: both runs ended so |
| 2 | Unknown/ambiguous ref, nonqueued task without a run, unreadable/incompatible ledger, or invalid option |
| 124 | Timeout elapsed first |
| 130 | Interrupted (Ctrl-C), silently |

#### Waiting for a batch job

```bash
helmraiser wait batch-9bac0123 --json
helmraiser wait batch-9bac0123 --until end --timeout 600 --interval 5 --json
```

Use the exact ID returned by `batch submit`. If the ledger has batch tables but there
is no matching job, `wait` falls back to run and task resolution. Each poll uses one
ledger snapshot, with the same `--interval` and `--timeout` rules as for runs.

`--until attention` (default) stops when the job ends or pauses, except for `quota`
and `usage` pauses, which the worker resumes automatically. `--until end` stops only
at `done`, `failed`, or `cancelled`. `--json` prints one [batch job object](#manage-and-read-jobs)
with `timed_out`, or an `error` object. Human output shows status, item progress,
and cost, with a reason when available and a `helmraiser batch resume` hint for pauses
that do not resume automatically.

| Code | Meaning |
|------|---------|
| 0 | `done`, or a pause that needs attention with `--until attention` |
| 1 | `failed` or `cancelled` |
| 2 | Unknown or ambiguous ref after fallback, unreadable ledger, ledger upgrade pending for a batch-shaped ref, or invalid option |
| 124 | Timeout before the condition was met |
| 130 | Interrupted (Ctrl-C), silently |

### Showing one run

```bash
helmraiser show <ref>          # run id, task id or unique run prefix
helmraiser show <ref> --json
helmraiser show <ref> --reveal # the setup of a run of an unpicked pair
```

References resolve in order: exact run ID, task ID (short ID or full
`<project-key>:<id>`), then unique run prefix. A task reference selects its most recent
run by start time, breaking ties by run ID, even when the task is queued again. A task
with no runs fails immediately. Unknown or ambiguous references fail with exit 1 and
name the accepted forms; `--json` returns `{"error": "…"}`.

`show` reads global config, the ledger and the run's own task snapshot (`task.md` in its
run directory, else the ledger's copy: never the task file, which may have changed).
It writes nothing but the mark of `--reveal`.
Human output begins with `pr: <url>` when available; JSON keeps the unchanged `pr_url`
field. PR approval also ends its human output with the bare URL, so
`helmraiser approve <run> | tail -1` returns it (approval JSON is unchanged).
The text uses `label: value` lines (null fields are left out; `worktree_path` ends with
`(exists)` or `(missing)`). For a reworked run, `rework_rounds` and `coordinator_reworks`
are followed by one `  round <n> note:` block per request, in ledger order. Each note
prints literally on the lines after its header, preserving line breaks. Without rework
history, neither the counts nor the note blocks appear. A `next:` rethink hint appears
when the run is at the tripwire and awaiting merge approval. The limits follow:

```
iterations: 3 of 4 (max_iterations)
cost_usd: 4.1200 (estimate 3.0000, stops at 50.0000)
minutes: 12.0 of 90.0
```

`--json` prints one flat object. `worktree_exists` is true when `worktree_path` is a
directory now. `pending_approval` is `plan`, `scope` or `merge` only while an approval is
pending, otherwise null. `approved_over_severe` is always present: it is null if no
approved merge decision was made over severe findings, otherwise `{severe, note, at}`
for the latest such approval. `severe` is the number of severe findings in the last
review at or before that decision (ties between reviews use event ID); `note` is the
recorded text or null for an absent or blank note, and `at` is the approval time in
ISO-8601 UTC. This includes approvals made before notes were required. Text prints
`approved_over_severe: <n> severe finding(s), note: <text>` after `pending_approval`,
collapsing the note to one line, or `…, no note`; a null entry prints nothing.
`rework_rounds` counts all rework requests; `coordinator_reworks`
excludes rebase-only requests. `rethink_task` is true at two or more coordinator reworks,
regardless of run status. All three fields are always present. `reworks` is the complete
list of rework requests in ledger order, in the same shape as the requests for active runs
in `status --json`, or `[]` without rework history. These fields and note blocks belong
to the single-run view, not the side-by-side pair view.
`landed_outside` is `{commit, note}` for a run recorded with `record-landed`, otherwise null.
`last_land` is the last `helmraiser land` attempt on a run whose PR is delivered, since its
latest rework: `{result, step, error, at}`, with `result` `merged`, `failed` or `blocked`
(`step` and `error` are null when merged), otherwise null. Text:
`last_land: merged (<at>)` or `last_land: failed at sync: <error> (<at>)`.
`review` is the run's last `review_verdict` event as `{verdict, findings}` (`[]` for findings
when none), or null before a review; it is JSON only. Findings may include `origin`. JSON
preserves findings as the reviewer recorded them, and a missing or unrecognized `origin`
does not change behaviour.
`warnings` explains unknown values. An unreadable task snapshot leaves the time and
iteration limits null, but the cost safety threshold is still known. An unreadable or
invalid global config leaves all limits null. Neither erases a recorded cost estimate;
for older runs without one, the estimate falls back to the snapshot or is null if it
cannot be read. Text shows `unknown` for null limits and estimates.
`hosts` reports [remote batches and local fallbacks](#batch-placement-and-results).
`verify_steps` is the ordered list of `{name, source}` objects (`source` is `task` or
`project`) recorded in the latest `run_start` event. It lists the steps selected at start,
not the current `project.toml` or changes on later resumes. JSON returns `null` if the
latest start did not record the list or there is no start event; text omits the line in
either case. Otherwise text prints, for example, `verify_steps: lint, types, import-weight (project)`.
The list is also visible in a blinded single-run view.

| `limits` key | `used` | `limit` |
|--------------|--------|---------|
| `iterations` | Iterations recorded for the run | The ceiling the runner enforces on the run's latest segment, or on its next one after a hand-back, with `limit_source`: `rework_allowance` is a rework's `iterations_before` plus its allowance, from its hand-back to the end of the segment that took it up; anything else, a budget retry's cumulative count included, is `max_iterations` |
| `cost_usd` | Lifetime cost, rounded to four decimal places | Current lifetime safety threshold: `run_cost_ceiling_usd` plus the cost recorded at the latest retry or rework, or plus zero without a reset; rounded to four decimal places. This object also has `estimate`: the `max_cost_usd` recorded in the first `run_start` event, or the task snapshot's estimate if none was recorded. |
| `minutes` | Completed active minutes, plus the current segment while the run is `running` | `max_minutes` plus every rework's extra minutes |

The remaining fields are `run_id`, `task_id`, `project`, `status`, `stage`,
`failure_reason`, `verdict`, `policy`, `delivery`, `base_branch`, `base_commit`,
`head_commit`, `branch_name`, `pr_url`, `worktree_path`, `started_at` and `ended_at`
(ISO-8601 UTC), and the run's setup:

- `models`: the models the run recorded, `{plan, implement, fallback, review}`; `plan`
  is null without a plan stage, `fallback` when the task had none. Text:
  `models: plan=- implement=<model> fallback=<model> review=<model>`.
- `arm`: the run's `experiment_arm` event, `{name, overrides, replaced}`; null for a run
  without an arm (no `arm:` line in text).
- `pair`, only for a run of a pair: `{task_id, label, picked, awaiting_pick, unblinded}`.
  Text: `pair: X of <task> (unpicked)`.

For a run of an unpicked pair, `models` and `arm` read `hidden` and the failure reason
names no model, unless `--reveal` is given: see
[Blind until the pick](#blind-until-the-pick). For a task whose latest run is one of a
pair, `show <task>` prints the pair instead: see
[`wait`, `show` and `diff` by task](#wait-show-and-diff-by-task).

#### Discarded review fixes

When Helmraiser abandons a review fix round, it tries to keep the round's changes as a
local commit under `refs/helmraiser/fixes/<run-id>/<name>`. It then tries to restore
the reviewed commit and results, whether or not saving succeeded. If Git refuses the
reset, the run fails with `review_round_reset_failed` instead of awaiting approval.
Any saved ref is still recorded and shown. The ref is not pushed.

If Helmraiser could not capture the worktree before the round, it still attempts to
save the final state. The snapshot's message warns that it may include earlier changes.
Snapshots do not hold the contents of submodules or nested Git repositories, untracked
files ignored at snapshot time (including by rules the round added), or edits outside
a sparse checkout's selected folders.

`show --json` and `wait --json` return `discarded_fixes` in ledger order, oldest first,
since the latest rework request (including rebase-only requests), or from the start.
Each entry is `{round, reason, failed_steps, ref, commit, save_error, at}`. `at` is the
event time in ISO-8601 UTC. Older events default to `[]` for missing `failed_steps` and
null for missing `ref`, `commit` and `save_error`. A skip has null `round`, `ref`, `commit`
and `save_error`, and `failed_steps: []`. The list is `[]` when there are no entries or
the run is blinded (`show --reveal` can display it).

`show` text and the run's summary show one line per entry, for example
`discarded fix: round 1, verify_exhausted (failed: full-suite); kept at <ref>`. If saving
failed the line shows the diagnostic instead. When at least one entry has a ref, they
print one inspection instruction: run `git diff <reviewed commit> <ref>` in the project.
The snapshot's commit message records the reviewed commit. Removing the worktree does
not remove the ref. A recorded ref may no longer exist after [age cleanup](#cleaning-up-failed-runs-worktrees).

### Models table

`helmraiser report --since 7d --models` appends a `# Models` section: one row per
implement model among the runs that started in the window, sorted by run count
(`--json` adds the rows as `"models"`).

`--by setup` groups by the run's whole model setup instead; a setup is the plan
model (`none` when the run had no plan stage), the implement model, the fallback
model (the configured fallback, whether or not the run escalated; `none` when the
task had none) and the review model. Each row gets a `setup` object in `--json`
(`plan`, `implement`, `fallback`, `review`; `null` for none) next to the
unchanged columns, and the markdown table shows the setup as a label such as
`plan=none impl=<model> fb=<model> rev=<model>` in place of the `model` column.
`--by` needs `--models`. The runs of an unpicked pair whose arms differ in a model
are one row, `hidden` (see [Blind until the pick](#blind-until-the-pick)).

Columns: `runs`, `planned` (runs with a plan
stage), `landed`, `awaiting`,
`failed` (failed + aborted, excluding deliberate rejections), `rejected`
(runs left `failed` by `helmraiser reject`), `first_pass` (runs whose first iteration
verified), `escalated` plus `escalation_reasons` counts, `review_rounds` (runs with review
cycles), `severe_first_review` (first review had a severe finding),
`avg_iterations` and `avg_minutes` (ended runs), `cost_usd` (whole-run cost),
`plan_cost_usd`, `cost_per_run`,
`cost_per_landed`, `tokens_per_run` (in + out), and
`opencode_go_share_per_landed` — the fraction of the opencode-go monthly
allowance the model's iteration costs used, per landed run.

#### Pool grouping

`helmraiser report --since 7d --models --by pool` compares implementers on tasks
of the same size and risk, with control runs in separate rows. Add `--json` for
machine-readable rows under `"models"`. Only runs that **started** in the window
count. Each row groups by `(model, size, risk, control)` and rows with the most
runs appear first.

`size` and `risk` come from the frontmatter in the run directory's `task.md`.
If that snapshot can't be read, the report uses the ledger's task snapshot;
it never reads the live task file. A readable run snapshot takes precedence
even when a field is missing. `control` is true only if a recorded `routing`
event has `lever: implement` and `pool.outcome: pool_control`. All other runs
are false, including pool-selected runs and runs whose implementer was decided
outside the pool. Use `helmraiser log` to see the specific routing outcomes.

| Column | Meaning |
|--------|---------|
| `model` | Recorded implement model, including its thinking suffix. Unpicked pairs with different recorded models use `hidden` as above. |
| `size` | Recorded task size, or `-` if missing. |
| `risk` | `high`, `normal`, or `not assessed` if neither was recorded. |
| `control` | Whether the implement routing event recorded `pool_control`. |
| `runs` | Number of runs in the group. |
| `landed` | Runs that landed. |
| `failed` | Failed or aborted runs, excluding deliberate rejections. |
| `review_rounds` | Runs with automated review feedback, counted once per run. |
| `escalated` | Runs marked as escalated, including pool fix rounds recorded as escalations. |
| `escalation_reasons` | Counts of recorded escalation events by reason. `pool_review` marks a pool fix round on the fallback model rather than a regular escalation. |
| `severe_first_review` | Runs with a severe finding in the first review. |
| `reworks` | Total owner rework requests after a run reached approval, separate from automated review feedback. |
| `avg_active_minutes` | Mean completed active time of ended runs, or `null` if none ended. Uses `run_start`, `run_resume` and `run_end` events to exclude time waiting for approval or a held provider. Unlike this measure, `avg_minutes` in the other groupings is elapsed wall time. Historical runs without usable segment events fall back to elapsed time. |
| `cost_usd` | Whole-run cost of all runs in the group. |
| `cost_per_landed` | Group cost divided by the number of landed runs, or `null` if none landed. |
| `cost_per_landed_by_provider` | Cost on each provider across all runs in the group (including failures and unfinished runs), divided by the number of landed runs, or `null` if none landed. |

The provider split charges iterations (including fallback iterations) to the
models that ran them, plan cost to the recorded plan model, and the remainder
to the recorded review model. Blinded runs' spend is attributed to `hidden`
without revealing provider names. JSON keeps full provider names and rounds
dollar amounts to four decimal places. Markdown uses short provider labels and
two decimals for the split (e.g. `go=0.41, codex=0.88`), or `-` when there is no
split.

### Comparing runs

`helmraiser compare <run-a> <run-b>` asks the `judge` profile to compare two runs of
one task blind. It costs one pi call, with no tools, context files or repository
access, in a temporary session without a sandbox wrapper. The project's `[models]
judge` overrides the config profile. Nothing is stored in the ledger or data
directory; the judge cost is printed, not recorded, and a failed call is not retried.

Run references accept full IDs or unique prefixes. A and B follow argument order.
Both runs must be in the same project and be `landed`, `failed`, `aborted` or
`awaiting_approval`. `--variant-of <task>` instead finds exactly two tasks declaring
that `variant_of` in snapshot frontmatter, sorts their task IDs ascending (A first),
and selects each task's latest run by `(started_at, run_id)`, even if unfinished.
If variants exist in several projects, pass `--project P` to select one repository.

The prompt contains A's snapshot body (not frontmatter), each run's outcome,
iteration count, whether it escalated, automated review verdicts and diff (cut at
80,000 characters). Model names and setup metadata are omitted. Differing task
briefs produce a warning and A's brief is used. After judging, the output reveals
each run's setup alongside the verdict, confidence, scores, defects and merge advice.
Position bias is not corrected; swap the arguments to check it manually. The setup of
a run of an unpicked pair is not revealed: each stage reads `hidden`, and `pick` decides
that pair.

`--json` returns `judge` (`model`, `cost_usd`), `runs` (A/B facts with setups, without
brief, reviews or diff), `verdict`, `winner_run_id` (`null` for a tie), and `warnings`;
`variant_of` is included only in variant mode. Exit codes: 0 on success, 1 for an
unknown/ambiguous run or a failed judge session/invalid answer, 2 for invalid
arguments or unusable selections.

### Review replay

`helmraiser eval review <cases.json> --variant <name>…` reruns only the review stage
of past runs under reviewer variants and scores how well each finds known defects. Keep
the case file and `--out` (default: `out/` beside the case file) under `~/.helmraiser`,
which the reviewer's sandbox cannot read: they hold labels and other variants' results.

The case file is `{"name": …, "cases": [...]}`. Each case has `id`, `run_id`, `review`
(which review of the run, from 1), `bucket` (`miss`, `found`, `undercall`, `seeded` or
`clean`), `axis` (`spec`, `standards` or null), a `label` (`summary`, `file`,
`severity_expected`, `rule`: `source`, `text`, `written`; none for `clean`), `seed.patch`
(an absolute path, `seeded` only) and an optional `meta`. Unknown buckets are refused.

For each case the replay takes the stored `prompt-review-1[-<n>].md` of review N (the
ledger's review stage starts and review retries give the order), the stored
`directives-review.md`, and copies of the run's `evidence/` and `logs/` files. Any path
ending in `/runs/<run_id>` (also under an older data dir) is pointed at
the replay's run dir, and the run's worktree path, or any path ending in a
`worktree-…-<run_id>` directory, at the replay worktree. A later step (a rework's evidence)
rewrites those files, so a file last written (by mtime) after review N's `review_verdict`
is withheld; the prompt still names it, as stored, and the reviewer finds it missing.
Each result line and dry-run pair lists `evidence_files_copied`, `evidence_files_withheld`
and `unresolved_paths`: paths the prompt or directives name under the replay run dir or
worktree that do not exist there. It looks for the reviewed commit among the run's
iteration commits and head, and keeps the one whose `git diff <base>..<commit>` is the
diff in the stored prompt (above 200 KB, only the size is checked). `meta.reviewed_commit`
and `meta.review_prompt` are tried first; a case fails when they disagree with the
ledger. The reviewer works in a detached worktree at that commit, removed afterwards; a
seeded case applies its patch there and its diff replaces the stored one. The model is
the project's current `review` profile, not the run's. `--review-model
<provider/id[:thinking]>` replaces it in every reviewer session (Spec and Standards
included; the judge keeps its profile) and makes the variant `<name>@<model>` in results
and report columns, so it never shares resume state with the profile model's results.

`--skill <dir>` (repeatable) names a skill directory, one that holds a `SKILL.md`, for the
skill variants (`v2-skills`, `v4-twoaxis-skills`). Their reviewer sessions get each one
through pi's `--skill`, before the project's own discovered skills, and the sandbox can
read it. `~` is expanded and the path is stored absolute. A chosen skill variant without
`--skill`, or a `--skill` directory without `SKILL.md`, is refused before anything runs.
Other variants ignore `--skill`.

| Variant | Reviewer sessions |
| --- | --- |
| `v0-baseline` | The live review argv without a `review` [stage skill folder](#stage-skill-folders): review tools, `--no-context-files`, pi's skill discovery on |
| `v1-noskills` | v0 with `--no-skills` |
| `v2-skills` | `--no-skills` and `--skill` for the `--skill` directories and the project's `.pi/skills` and `.agents/skills` skills |
| `v3-twoaxis` | A Spec session (the live directives plus three spec questions), then a Standards session (a draft directive in `loop/eval_review.py`: cited breaches of the project's documented standards, plus a code-smell baseline that is always `minor`), both `--no-skills` |
| `v4-twoaxis-skills` | v3 with v2's skills |
| `v5-procedure` | v1 with a four-step review procedure (`REVIEW_PROCEDURE` in `loop/eval_review.py`) appended to the directives |
| `v6-twoaxis-procedure` | v3 with the same procedure appended to the Spec directives only |
| `v7-conventions` | v1 with a project-conventions section (`REVIEW_CONVENTIONS` in `loop/eval_review.py`) appended: read the project's convention files, compare added lines with their neighbours, check help, docs and errors against changed commands and values, and keep added setup scoped |
| `v8-reading` | v1 with a reading section (`REVIEW_READING`) appended: read every changed file and changed test file in full, and the code that calls or consumes what the diff changes |

Sessions run one at a time under the scout's read-only process isolation, with
`allowRead` carve-outs for skill paths that the other-project denial hides. A two-axis
verdict is the worse of the two (`uncertain` > `concerns` > `pass`), and each finding
keeps its `axis`. Evidence checks are not forced as the live loop forces them. For a
positive case with findings, a blind `judge` session (no tools, as `compare`) gets the
label and the findings and says whether one names the defect; severity and axis come from
the matched finding. A clean case records its finding and severe-finding counts.

`--repeat N` (default 1) runs each (case, variant) N times as reps 1..N. Each run appends
one line to `<out>/results.jsonl` with its `rep` (verdict, findings, sessions with cost,
tokens, seconds, `files_read` (distinct paths through `read`) and `tool_calls` by tool,
summed over a two-axis pair, judge answer and cost), and the pair's run dir (prompt,
directives, review texts, pi sessions, sandbox settings) goes to
`<out>/pairs/<case>/<variant>/<pair>/`. A rerun skips (case, variant, rep) whose latest
line is `ok` and retries the others; a line without `rep` is rep 1. `--max-cost` stops before a pair whose estimated cost (the mean of
that variant's finished pairs, else of all) would take this invocation's spend past it.
A quota or contract error stops the evaluation. `--dry-run` builds each worktree, prompt
and argv, prints them and calls no model; it writes no results.

`helmraiser eval report <out>` writes `<out>/report.md` from the latest line of each pair:
per variant, recall per positive bucket (`found` is a regression check), severity given
on `undercall` and `miss` cases, `standards` cases split by written and unwritten rule,
findings and severe findings on clean cases, total and median cost and seconds, a
Reading table (median distinct files read, tool calls and input tokens, positive and clean
cases apart; rows from before these were recorded are left out), then the number of
evidence files withheld per case (`evidence_withheld`). With several reps, recall is the
mean of each rep's recall with its min..max, severity counts are summed, clean-case counts
are per rep, and a Hits per case table shows each case found in k of N reps. It reads only
`<out>`, so a held-out case file with its own `--out` gets its own report.

Exit codes: 0 on success (also when `--max-cost` stops, reported as `stopped`), 1 when a
pair failed or the sandbox is unavailable, 2 for an invalid case file, variant, case id,
unknown run, missing models, or a skill variant without a valid `--skill`.

### Implement replay

`helmraiser eval implement <experiment> --out <dir> --name <name> [--task ID]… [--json]`
queues the tasks of a past experiment's pairs again, in a separate eval data dir
`<dir>`, so a new experiment can compare implementation setups on known tasks. Each
task gets a local branch `helmraiser-replay/<name>/<id>` at the base commit its pair
started from, and its snapshot as dispatched (before any arm) is queued with `base:`
set to that branch and no `depends_on`. The source ledger (`--data-dir`) is only read;
a branch that already points elsewhere is refused (exit 1).

Run the replay as a live experiment in that directory: set `experiment` in config,
`helmraiser experiment start --data-dir <dir>`, `helmraiser worker start --data-dir <dir>`,
then judge each pair blind (§12 of the helmraiser-tasks skill), using
`helmraiser pick-packet <task> --data-dir <dir>` to get the packet. Use the judge's `X`,
`Y`, or `tie` as `<choice>`. After a successful pick, use the winner run ID it reports
(even on a tie) and the same replay `<dir>` for `reject` to free the project's slot:

```sh
helmraiser pick <task> <choice> --reason "<the judge's reason>" --judge "<judge identity>" --no-deliver --data-dir <dir>
helmraiser reject <winner-run-id> --data-dir <dir>
```

`helmraiser experiment report --data-dir <dir>` scores the replay. Reject removes the
worktree; the run branches and replay branches stay in each project until removed.

### Omarchy widget

[`omarchy/zsolt.helmraiser/`](../omarchy/zsolt.helmraiser/README.md) is an Omarchy 4 bar
widget. It shows running and awaiting-approval counts from `status.json` and turns
urgent when the queue is paused or a run awaits approval. It keeps the file fresh by
running `helmraiser status --json` on a timer. Its panel lists runs and failures and
has Approve and Reject buttons. See its README for installation, settings and IPC.

### Stats

```sh
helmraiser stats [--since 24h|7d|30d|90d|all] [--project PATH] [--json] [--data-dir PATH]
```

The JSON is the contract for dashboards; dashboards need not read SQLite. Default
window: `7d`. Unknown windows exit 2. Stats opens an existing supported ledger
read-only, without upgrading it (missing or unsupported ledgers exit 1). It never
refreshes status files or reads run directories. Project paths are expanded and
resolved and filter every section. SQLite may create WAL reader sidecars; no
ledger rows are changed.

Plain-text output covers every section: overall and per-project run counts, cost
by stage, estimates compared with landed-run costs, review and quality breakdowns,
coordinator reworks, scope requests,
remote-host usage, failure classes, latency, a weekly table, and a scout-cohort
summary, with a `reported=N` line for each project/lens cohort with reported drafts.
Rates print as whole percentages, money to cents, and unavailable values as `-`.
`Estimates:` shows the overall comparison and the rows by size and source. If no landed
run in the window recorded an estimate, it shows `Estimates: no recorded estimates (not recorded=N)`.
After the scout lines, stats prints one `Triage:` line per project with selected triage
sessions, followed by its disagreements:

```text
Triage: <project> agreed=<agreed>/<decided> (<rate>) queue-on-wrong=<n> gate-held=<n> undecided=<u> sessions=<s> (failed <f>) cost=<money>
  <task_id>: triage <decision> — <reason> | owner <decision>[/<class>] — <reason or (no reason)>
```

Text joins reason line breaks with spaces and shows `(no reason)` for a blank or missing
owner reason. JSON preserves stored reasons. Projects without qualifying triage sessions
produce no triage lines.

Maintenance rows follow triage: `Idle maintenance:` gives each project's
available idle hours and scout count. Indented lens lines show scouts, drafts written,
`queued_ever`, landed, reported (if positive), dropped by class, first-review pass as
`passed/reviewed`, and cost per landed draft (`n/a` when none landed).

All sections are always present. Rates are fractions rounded to three decimal
places, or `null` for a zero denominator. Timestamps are UTC ISO strings.

- `window`: `since` is the selected window; `since_seconds` is its duration, or
  `null` for `all`; `generated_at` is the captured computation time; `project` is
  the resolved filter or `null`. Run and scout cohorts use their `started_at`.
- `runs`: `overall` and sorted `by_project` rows (each with `project`) contain
  `landed`, `failed`, `aborted`, `awaiting_approval`, `active`, and `pair_rejected`
  counts. Active includes every other nonterminal status. A run counts as
  `pair_rejected` instead of `failed` only if it is the unchosen run of a decided
  pair and is `failed` with `failure_reason` exactly `rejected`. For a tie, the
  unchosen run is the sole arm with that outcome. An arm with a real failure
  remains a failure even when the other arm won by failure; a plain reject of an
  unpaired run also remains a failure.

  Rejected arms are counted separately in `runs` and `weekly`. They are excluded
  from failures, quality, latency, review, other weekly run outcomes, and the run
  history used for first-time-right and draft outcomes. `severe_approvals`,
  `reworks` and `scope_requests` also exclude them. `remote_hosts` uses all runs in the window,
  including rejected arms. Their spend stays in `cost`.
- `quality`:
  - `first_time_right`: `{count, rate}` among landed runs. A qualifying run has
    exactly one iteration, no merge `rework` decision, no scope approval row
    (including pending) or `scope_requested` event, and no earlier run of the same
    task, including outside the window. Equal starts are ordered by run ID.
  - `rework_rate`: runs with a merge `rework` decision divided by runs with a
    nonpending merge decision.
  - `scope_request_rate`: runs with a scope approval row or `scope_requested`
    event divided by all runs.
  - `retried_tasks`: task identities with more than one run in the window.
  - `review_verdicts`: counts of `pass`, `concerns`, `uncertain`, and `none`
    (no recorded verdict).
- `review`: a session is one `review_verdict` event. `runs_reviewed` counts runs
  with at least one such event. `rounds.mean` is sessions per reviewed run rounded
  to two decimal places (or `null`), and `rounds.distribution` counts runs with
  `1`, `2`, `3`, and `4+` sessions.
  - `first_pass` contains `count` and `rate` among reviewed runs. Only a first
    session with verdict `pass` counts, regardless of its trigger. `by_project`
    and `by_model` give sorted `reviewed`, `passed`, and `rate` breakdowns by
    project and the run's review model (`unknown` when missing).
  - `by_trigger` always contains `first`, `feedback`, `rework`, `rebase`, and
    `other`, each with `sessions` and `cost_usd`. Events are processed in ledger
    ID order per run. `review_feedback` or an escalation with reason `review`
    sets the next session's trigger to `feedback`; `review_round_abandoned`
    clears a pending `feedback` trigger. A rework request sets `rebase` for a
    rebase-only request (the rebase flag plus either the mechanical flag or the
    fixed rebase note used by older requests) and `rework` otherwise. A rebase
    with coordinator feedback is a `rework`. Each verdict consumes the pending
    trigger, or counts as `first` if it is the first verdict and `other` if it
    is a repeat without a trigger, for example after a park or retry.
    Review `message_end` spend is joined to verdicts by session ID within each
    run. Spend without a matching verdict goes to `other` without adding a session.
- `severe_approvals`: `{approvals, with_note, without_note}` counts approved merge
  decisions, not distinct runs, for runs started in the window, excluding rejected
  pair arms. A decision counts if the last review at or before it contained a severe
  finding (ties between reviews use event ID). Historical approvals count too; absent
  or blank notes count toward `without_note`. Text follows the review block with
  `Severe approvals: total=<n>, with note=<n>, without note=<n>`, including zeros for
  an empty window.
- `reworks`: `by_count` buckets runs by the number of coordinator rework requests
  (`0`, `1`, `2`, and `3+`). Each bucket gives `runs` and the sum of their full run
  costs (`cost_usd`). Rebase-only requests do not count toward the buckets: they
  have the rebase flag and either the mechanical flag or the fixed rebase note
  used by older requests. `rebase_only` counts those `requests` and the `runs`
  with at least one. `tripwire` gives the `threshold` (2) and the number of `runs`
  at or above it.
- `scope_requests`: `total` counts `scope_requested` events; `by_stage` always
  contains `plan` and `implement`, with zero counts when there are no requests.
  Requests use the event stage, or `unknown` if missing. For each run, the i-th
  request by event ID is matched to the i-th `scope` approval by approval ID.
  Each stage row has `requests` and counts of `approved`, `declined`, `rejected`,
  `pending`, and `unknown`. A missing approval or unrecognized decision counts
  as `unknown`.
- `remote_hosts`: `batches.remote` counts `host_batch` events;
  `batches.fallback_local` counts `host_fallback` events, when a batch ran locally
  after trying a host or being refused one. Purely local batches on projects not
  opted in for remote use leave neither event and are not counted.
  - `by_kind` always has `verify` and `evidence`, with `remote`, `fallback_local`,
    and remote-only `seconds` (`median` and `p90`, both `null` without samples).
    Other kinds count in the totals but do not get a `by_kind` row.
  - `by_host` lists named hosts in host-name order, with remote `batches`,
    `seconds_total`, `peak_busy_slots`, and `drop_failures`. A fallback without a
    host still counts but does not create a host row. `drop_failures` counts
    `host_drop_failed` events, including repeated failures
    on retries, both per host and overall.
  - `peak_busy_slots` is the largest per-host overlap of remote batch intervals
    reconstructed as `[event time - seconds, event time]`. Touching endpoints do
    not overlap, and the peak is zero when there are no batches. Read it as
    "at least this many busy slots": batch timings approximate how long slots
    are held, and stats does not read configured slot counts.
  - `fallbacks` gives `total` and `by_reason`. A reason class is the trimmed
    prefix before the first colon (or the whole trimmed reason if there is no
    colon), with an empty reason or prefix counted as `unknown`.
- `failures`: failed and aborted runs grouped by class. The class is the trimmed
  prefix before the first colon in `failure_reason`, or the trimmed whole reason
  without a colon; empty reasons or prefixes become `unknown`. Each class contains
  `count` and up to three newest `run_ids`, ordered by start time then run ID.
- `cost`: `total_usd` sums run costs; `plan_usd` sums plan costs;
  `implement_usd` sums iteration costs; `review_usd` sums review `message_end`
  costs, including spend without a matching verdict. These sums include rejected
  arms. `pair_rejected_usd` is their share of `total_usd`, not an additional stage.
  `other_usd` is the unattributed remainder (total minus plan, implement, and
  review, floored at zero). `per_landed_usd` is total cost divided by landed
  count, or `null`.
- `estimates`: compares each landed run's first recorded estimate with its lifetime cost,
  including retries and reworks of that run. It counts only landed runs that started in the
  window, excluding rejected pair arms. Landed runs without a recorded estimate only count
  in `not_recorded`.
  - `overall`, `by_size`, and `by_source` give rows with `runs`, `estimated_usd` and `cost_usd`
    (sums), `cost_to_estimate: {median, p90}`, and `over_estimate` (the number of runs whose
    cost is strictly greater than their estimate). Group rows are keyed in sorted order by
    size (`none` for no size) or source (`manual`, `scout`, `auto`) recorded at first start.
  - Percentiles linearly interpolate at `(n - 1) × p` over per-run cost divided by estimate,
    not over ratios of sums. A zero estimate counts in the sums and run counts but gives no
    ratio sample. Both percentiles are `null` if the row has no samples.
- `latency`: `active_minutes` and `approval_wait_minutes.{plan,scope,merge}` each
  contain `median` and `p90`, or null values without samples. Active samples sum
  numeric `run_end.active_minutes` per landed run, not wall-clock time; missing
  recordings are not zero. Approval waits pair each awaiting-approval `run_end`
  with its next unconsumed nonpending approval before the next wait episode;
  the approval row determines the kind. Unanswered waits have no sample.
  Percentiles linearly interpolate at `(n - 1) × p`.
- `scouts`: grid rows for every lens and every configured focus project or project
  with historical scouts; an explicit project filter returns only that project's
  complete lens grid. Each row contains:
  - `project`, `lens`, `in_focus`; `auto` and `cooldown_hours` from lens settings.
  - Window scout counts `scouts`, `succeeded`, `failed`, `running`: `running`
    counts scouts whose outcome is neither succeeded nor failed, so
    `scouts = succeeded + failed + running`. `drafts_written` counts the cohort's
    `scout_drafts` rows, including drafts written by scouts still running (before
    their final written-ID list is saved). `cost_usd` sums scout costs.
  - Current draft outcomes for that scout cohort: `pending` (not ever-queued under
    the definition below), `queued` (queued, running or awaiting approval),
    `landed` (any landed run), `dropped`, and `failed_drafts` (latest run failed
    or aborted, no landed run). `reported` counts drafts currently in that status
    instead of any other outcome and is present only when positive. `failed`
    counts scouts, so the draft failure outcome uses `failed_drafts`.
  - `dropped_by_class`: counts for `wrong`, `unwanted`, `duplicate`, `unusable`,
    and `unclassified`, using the same cohort and dropped outcome (landed takes
    precedence). Missing or unrecognized stored classes count as `unclassified`.
    All five keys are present, even when zero.
  - `queued_unchanged`, `queued_changed`, `queued_unknown` classify **all
    ever-queued drafts**, including landed ones. Unknown means no baseline hash.
    SHA-256 covers only verify, evidence, paths, budget and body of the final
    scout-prepared snapshot (initial rendering if preparation never succeeds).
    Canonical compact JSON sorts mapping keys, preserves list ordering and
    values, uses empty lists for absent/null verify/evidence/paths and an empty
    mapping for absent/null budget. Body line endings become LF and outer
    whitespace is stripped; internal whitespace is preserved. Exact paths in
    `intake.related_tests_added` and `intake.co_change_added` are removed without
    expanding globs; status, origin, intake stamps and other fields are ignored.
    Comparison uses the ledger's current task snapshot;
    immutable queue history and later re-intake edits cannot be reconstructed.
    For these counters and draft outcomes, **ever-queued** means the task is
    currently `queued` or has at least one run. A draft queued and then dequeued
    before any run starts counts as `pending` if still a draft, not in any queued hash counter.
    No queue-history storage is maintained.
  - `last_scout_ended_at`, `last_scout_ok` (succeeded), `last_scout_error` (or
    null), `last_scout_drafts` count describe the latest scout regardless of the
    window. All four are null with no scout.
  - `next_eligible_at` comes from the project gap and the lens's unchanged-HEAD
    cooldown. A never-run lens can have a finite due time from another lens's success.
    Null with no successful scout in the project means there is no timing wait.
    Finite elapsed times remain timestamps. This does not check other start gates.
    An unavailable repository has null next eligibility and a short `scheduling_error`;
    healthy rows have null `scheduling_error`. Other projects' rows still return.
- `triage`: one row per project with qualifying triage sessions, sorted by `project`
  and limited to the explicit `--project` when supplied. The window uses the session's
  `started_at` from the cutoff through the captured computation time, inclusive. `all`
  removes the lower bound but still excludes future starts. A draft counts only if its
  latest stored triage verdict belongs to a selected session. The comparison uses the
  current ledger task status, not the status at the cutoff. Scout start, verdict time,
  and owner decision time do not constrain the cohort. Returns `[]` if no sessions
  qualify or the supported ledger predates triage. Each row contains:
  - `project`, `sessions` (all selected sessions), `failed_sessions` (outcome exactly
    `failed`), and `cost_usd` (sum of their triage spend, separate from scout, run,
    maintenance, and weekly costs).
  - `triaged` counts drafts with selected verdicts; `undecided` counts those in `draft`
    status and automatic tasks without a later owner decision. `decided` counts owner-decided drafts excluding gate-held drafts;
    `agreed` counts matching verdicts among them. `agreement_rate` is `agreed / decided`,
    or `null` when `decided` is zero.
  - `confusion`: counts of all owner-decided drafts for all nine `triage->owner` pairs,
    including zeros: `queue->queue`, `queue->report`, `queue->drop`, `report->queue`,
    `report->report`, `report->drop`, `drop->queue`, `drop->report`, `drop->drop`.
  - `queue_on_wrong` counts only `queue` verdicts on drafts the owner dropped with
    a class of exactly `wrong`.
  - `gate_held` counts `report` verdicts on drafts the owner queued whose current ledger
    snapshot does not declare `size: S` or declares `risk: high`. The automatic gate would
    hold these drafts regardless of value. They remain in `triaged` and `confusion` but
    are excluded from `decided`, `agreed`, `agreement_rate`, and `disagreements`.
  - `disagreements`: one record per differing decision among `decided` drafts, in
    `task_id` order, with `task_id`, `title`, `triage_decision`, `triage_reason`, `owner_decision`,
    `owner_drop_class`, and `owner_reason`. Missing owner classes and reasons are `null`.
- `maintenance`: idle-only scout cohorts, using the same window and project
  filter. An idle scout has both a scout row and an idle marker in the ledger.
  The window selects scouts by start time; drafts come from their linked
  `scout_drafts` rows, even before the scout saves its final draft list.
  - `projects` is sorted by `project` and includes configured focus projects,
    projects with selected idle scouts, and projects with idle time in the
    window. Each row gives `project`, `idle_hours_available`, `idle_scouts`,
    `succeeded`, `failed`, `running`, `drafts_written`, and `scout_cost_usd`.
    `running` counts all scouts not yet succeeded or failed, and `scout_cost_usd`
    sums the selected scouts' spend.
  - `idle_hours_available` is sampled by the running watch worker only while
    `routing.scout.idle.enabled` is true. The project must meet its HEAD idle
    threshold and have no queued tasks or nonterminal runs; no scout has to
    start. The first idle observation sets a baseline. Consecutive idle
    observations credit the elapsed seconds up to 120 seconds or twice the
    worker poll interval, whichever is greater. A non-idle observation or an
    observed queue pause breaks that baseline. The worker credits the UTC hour
    of the later observation, and stats sums whole buckets, including the hour
    containing the cutoff. `all` has no lower cutoff. Hours are rounded to two
    decimal places; stats cannot reconstruct time the worker did not sample.
  - `lenses` is sorted by `project` and `lens`. A row appears only if it has a
    selected idle scout. Along with those two keys, each row has the same scout
    and draft counts and scout cost as a project row (`idle_scouts`, `succeeded`,
    `failed`, `running`, `drafts_written`, `scout_cost_usd`), but no idle-hours
    field. `queued_ever` counts the grid's ever-queued drafts: the task is
    currently queued or has had a run. `pending`, `queued`, `landed`, `dropped`,
    `failed_drafts`, and `reported` use the grid's current outcomes, so a drop after
    landing still counts as landed and `reported` appears only when positive.
    `dropped_by_class` always has `wrong`, `unwanted`,
    `duplicate`, `unusable`, and `unclassified`. The drop class for “not worth
    it” is `drafts drop --class unwanted`; `--reason` remains free text.
  - Each lens row's `first_review` takes the earliest run of each ever-queued
    draft's task, ordered by run start time then run ID, and that run's first
    `review_verdict` event by event ID. `reviewed` counts drafts with such a
    verdict, `passed` counts `pass` verdicts, and `rate` is `passed / reviewed`
    or `null` with none reviewed. Later verdicts or retries cannot change the
    first-review result.
  - `run_cost_usd` sums all runs of the lens's draft tasks, regardless of when
    they started or how they ended, including retries, reworks and rejected
    pair arms. `cost_per_landed_usd` divides `scout_cost_usd + run_cost_usd` by
    `landed`, or is `null` with none landed.
- `weekly`: oldest-first UTC Monday ISO-week buckets, including zero weeks,
  capped at the newest 26 overlapping weeks. `week` is `YYYY-Www`; `landed`,
  `failed`, `pair_rejected`, and `first_time_right_rate` use run-start cohorts and
  the definitions above. `review_rounds_per_run`, `first_review_pass_rate`, and
  `review_usd_per_run` give the mean review sessions, first-review pass rate,
  and mean review spend for that week's reviewed runs, excluding rejected arms.
  Spend includes unmatched review costs on those reviewed runs. All three
  fields are `null` when no eligible run was reviewed. `drafts_written` and
  `drafts_landed` use originating scout-start cohorts; the latter includes any
  draft with a landed run, even if currently reported. `all` starts at the
  earliest selected run/scout (current week on an empty ledger).

## Status contract

`helmraiser status` reports the ledger state and refreshes `status.json`. The file is
written atomically to `$XDG_RUNTIME_DIR/helmraiser/status.json` when
`XDG_RUNTIME_DIR` names an existing directory, or to
`$HELMRAISER_DATA_DIR/status.json` otherwise. A `--data-dir` other than the default
(such as an eval's) always writes its own `<data-dir>/status.json`, so it never replaces
the runtime file the widget reads. The work loop also refreshes it at each stage change,
and commands that change queue, draft, run, caps or scout state publish it after success.
The file is rewritten only when its content changes, ignoring `updated_at` and the
routing headroom windows' `elapsed` and `headroom` fields. Those paced values can lag
in the file; `helmraiser status --json` always prints current values.

The `status.json` object has these fields:

| Field | Type | Meaning |
|-------|------|---------|
| `updated_at` | ISO-8601 string (UTC) | When the file's content last changed |
| `queued_count` | integer | Tasks with status `queued` |
| `drafts_counted_kinds` | array | `["scout", "manual"]`: both kinds count toward `drafts` and safety caps |
| `scouts.lenses` | object | Per-lens `auto`, `cooldown_hours`, and `source.auto` / `source.cooldown_hours` (`ledger`, `config`, `default`), as in drafts settings |
| `drafts` | object | Sorted mapping of project paths to counts of tasks with status `draft`; reported and dropped tasks are excluded |
| `queue_next` | list | The first five queued tasks in dispatch order, not just startable tasks: `task_id`, `id`, `title`, `priority`, `project`, `origin`, and `held_by`. `held_by` is `null` or a project/dependency hold payload. Project-run holds contain `{run_id, status, pending}` (`pending` is `plan`, `merge` or `scope` for a run awaiting approval, else `null`). Dependency holds contain `{reason: "depends_on", unmet: [{id, reason, text}]}`; combined holds retain both sets of fields. Other admission skips do not affect this list or its `held_by` values |
| `held` | list | Ledger-based admission skips in queue order, reported even while paused, followed by the running worker's last surveyed Leeboard holds for tasks that are still queued and have no other `held` row. Every row has `task_id`, `id`, `title`, `project`, and `origin`. Project and dependency holds have the unchanged `queue_next[].held_by` payload and no `kind` or top-level `text`. Other reported skips carry their skip payload plus `kind` (`invalid`, `provider`, `caps`, `never_startable`, or `leeboard`) and `text`. Leeboard rows also carry `checked_at` |
| `never_startable` | list | With caps enforced, every queued task whose pre-routing projection alone reaches `stop_at`: `task_id`, `id`, `title`, `project`, `reason` (`never_startable:<provider>:<window>`), `model` (whose monthly limit is used), `projected` (fraction of the window), `projection_usd`, `stop_at`, and `text` (what to change). Empty with caps off |
| `running` | list | One object per run that is neither terminal, awaiting approval nor resuming: `run_id`, `task`, `project`, `id`, `title`, `stage`, `iteration` (count so far), `cost_usd`, `minutes` since start. `id` and `title` are the task's short id and title from the ledger, or `null` when the task row is missing. Rows with rework history include `rework_rounds`, but not the requests |
| `resuming` | list | One object per run handed back to the worker (see [Resuming runs](#resuming-runs)): `run_id`, `task`, `project`, `id`, `title`, and `stage`, where the worker resumes it (`start`, `implement`, `verify` or `review`; `new` for a pair's second run that has not started, see [Forking a task into a pair](#forking-a-task-into-a-pair)). `held_by` is `null` when no project-admission hold prevents resuming, otherwise the hold preventing this run from resuming now, using the same shape as `queue_next[].held_by`. Rows with rework history include `rework_rounds`, but not the requests |
| `resuming[].parked` | object, optional | `{provider, until}` only while the recorded reviewer's provider is held for a run resuming at `review`. `until` is epoch seconds; `provider` is `hidden` for a blinded run |
| `reworks` | list | Reworked active/awaiting runs and terminal runs from the last 24h: `run_id`, `task`, `status`, and `rework_rounds`. Only nonterminal runs include the `reworks` key with ordered requests and full notes. Terminal runs omit the key |
| `awaiting_count` | integer | Count of runs waiting for `helmraiser approve`, `reject`, or merge `rework`; rows are in the CLI's `awaiting` list |
| `awaiting_pick_count` | integer | Count of pairs that wait for `helmraiser pick`: no pick yet, both arms awaiting merge approval or over, and at least one awaiting merge approval. Both arms of such a pair are also counted in `awaiting_count` while they await approval |
| `running[].pair`, `resuming[].pair`, `reworks[].pair` | object | Only on a paired run's row: `{task_id, label, picked, awaiting_pick}`. `label` is the run's blind label (`X` or `Y`), never its arm; `picked` says whether the pair has a pick; `awaiting_pick` is as counted by `awaiting_pick_count`. See [Pairs in the status output](#pairs-in-the-status-output) |
| `failed_24h_count` | integer | Count of runs that ended as `failed` in the last 24 hours; rows are in the CLI's `failed` list |
| `spend` | object | Provider → rolling `5h`, `7d` and `30d` ledger spend in USD. The provider `hidden` holds the spend of the runs of unpicked pairs whose arms differ in a provider (see [Blind until the pick](#blind-until-the-pick)) |
| `usage` | object | Per subscription and window: `fraction`, `spend_usd`, `resets_at`, `warn_at`, `stop_at` |
| `routing` | object | `headroom` maps every configured or reported subscription to `has_headroom` and its available `5h`, `week` and `month` windows. Each window has `used`, `elapsed`, `target` and `headroom`; unavailable numeric values are `null`. `has_headroom` is true only when at least one window is present and every window's headroom is strictly above the configured margin |
| `scouts` | object | Scout routing and activity: `lenses`, `focus_projects`, `paused_projects`, `pending`, `running`, `recent`, and `idle` as described below |
| `batches` | object | `queued_count`, `running_count`, `paused_count`, `active`, and `recent`. `active` lists queued, running and paused [batch job objects](#manage-and-read-jobs) in queue order, each with `wait_reason`. For queued jobs the reason is the admission skip if any, otherwise `queue paused`, then `slots busy` if a running worker's slots are full, otherwise `null`. It is `null` on running and paused jobs. `recent` lists jobs that ended in the last 24 hours, newest first, without `wait_reason`. Without batch tables the counts are zero and the lists are empty |
| `caps_enforced` | boolean | Whether `stop_at` enforcement is active: the `helmraiser caps on` / `off` switch, otherwise on |
| `paused` | `null` or `{reason, until}` | Queue pause state; `until` is a Unix timestamp or `null` |
| `held_providers` | object | Provider → `{until, detail, manual}` for active provider holds; `manual` is a boolean, `until` is Unix seconds, and `detail` is the reason or `null`. Expired holds are omitted |
| `preflight_check` | object or `null` | Earliest live check in this data directory, or `null` if none. Same record shape as `preflight_checks` |
| `preflight_checks` | list | Live checks in this data directory, oldest first, or `[]`. Each record has `pid`, `process_start_token`, `repo` (repository root), `started_at` (Unix seconds), and `task` (short task ID or `null`). Legacy records may omit `task` |
| `worker` | object | The background worker: its `worker.json` record (`pid`, `started_at`, `argv`, `log`, `projects`, `exclude_projects`, `max_parallel_runs`) with `state` `running` or `exited`, or `{"state": "none", "leeboard_holds": []}` without a record. A running worker also has `children`: one `{pid, project, run_id, kind, started_at}` per child in flight (`kind` is `run`, `scout`, `batch`, or `drafts`; scout children also have `scout_id`; batch children also have `job_id`, with `project` set to `batch:<job_id>`; batch and drafts children have `run_id` set to `null`; `run_id` is available for fresh runs after registration via their task lock and child PID, and for selected resumptions), and `errors`: one `{project, stage, error, since, retry_at}` per project whose work currently fails (`stage` is `reconcile`, `task`, `start`, `run` or `scout`; `since` and `retry_at` are Unix timestamps). A running worker also has `skips: [{task_id, reason}]` for all current scheduler skip reasons (invalid tasks, quota, caps and optional [Leeboard holds](#leeboard-optional)), not skip history. The record also carries `code` (`{commit, snapshot}`: the commit of the code snapshot the worker runs, and its directory), `restarted` (`{at, from, to}`, the last restart on new code, commit hashes) after one, and `exit` (`{at, reason, error}`) once the worker has ended: `reason` is `stopped`, `max_runs`, or `error` with `error` saying why |

`worker.leeboard_holds` is the last pass's survey from `worker.active.json`: rows have
`task_id`, `text`, Unix `checked_at` (seconds), and `leeboard_hold: [{id, title, release, until}]`
(with hold keys only when set). The field is `[]` without a matching running worker's
survey or if the survey is missing or not a list.

Status never invokes `lb` and does not report missing model configuration in `held`. The
Leeboard rows in `held` come from `worker.leeboard_holds`, not `worker.skips`. They are
normally at most one `worker_poll_seconds` interval old (default 30 seconds) while the
worker is polling. A paused pass clears the survey, as does stopping polling after a
stop request or on reaching `--max`. Rebuilding status without a running worker ignores
the last survey on disk. See the [reader limits below](#why-a-task-is-not-starting).
The separate `never_startable` list checks the queued models before routing,
while a `never_startable` row in `held` reflects the admission check after routing. The
warnings can overlap, but need not: an overflow implementer can reach its projection cap
when the queued implementer does not.

The `scouts` object also includes `lenses` as described above. For example, the
activity fields can look like this:

```json
{
  "focus_projects": ["/abs/repo", "/abs/paused"],
  "paused_projects": ["/abs/paused"],
  "pending": [{"project": "/abs/repo", "lens": "state", "requested_at": "<iso>", "wait_reason": "project busy"}],
  "running": [{"project": "/abs/repo", "scout_id": "<id>", "lens": "docs", "started_at": "<iso>", "idle": true}],
  "recent": [{"project": "/abs/repo", "scout_id": "<id>", "lens": "tests", "ended_at": "<iso>", "ok": true, "drafts": 2, "report": "/abs/path/scout.md", "error": null, "idle": false}]
}
```

`focus_projects` includes configured projects even when they are also in
`paused_projects`; consumers subtract the latter when offering new requests. Pending
requests are oldest first. `wait_reason` is `queue paused`, `project busy`, `draft cap`,
`no headroom` (neither scout model is usable), `slots busy`, or `null` when the request
can start on the next worker tick. `running` includes both ledger scouts and a newly
spawned child before it creates its ledger row. `recent` contains scouts that ended
in the last 24 hours, newest first. Both `running` and `recent` rows have an `idle`
boolean indicating whether the scout has an idle mark, even if idle scheduling is now
disabled. Human status prints one `Scout pending:` or `Scout running:` line per active
scout and does not print recent scouts. `recent[].drafts` counts drafts written by that
scout, not currently pending drafts.

`scouts.idle` is `{"enabled": false}` when idle scouting is off and
`{"enabled": false, "error": "<message>"}` when the idle settings are invalid. When on,
it has `enabled: true`, the default `idle_hours`, `max_per_day`, `started_24h` (retained
starts strictly newer than 24 hours ago across all projects), `lenses` in config order,
and `projects`. The project list is sorted by resolved path and contains unpaused focus
projects allowed by the idle allowlist, regardless of the worker's invocation scope.

Each project row has `project`, its effective `idle_hours`, `idle` (the recorded HEAD
is old enough, the queue is unpaused and the project has no queued or non-terminal
work), `idle_since` (when the worker first observed this HEAD, in UTC ISO format, or
`null`), `next_lens` (the next due lens, or `null`), and `wait_reason`. A reason of
`null` means ready. Otherwise it is `project busy` for in-flight project work or a
scout, `slots busy` when the worker's slots are occupied, or a lens or gate reason:
`cooldown`, `queue paused`, `project busy` (queued or non-terminal work), `draft cap`,
`not idle`, `window used`, `daily cap`, `no headroom`, or `blocked` when no reason is
available. Status uses recorded HEAD observations and cached usage. After observing
HEADs, the worker refreshes the snapshot only if the `scouts` object changed. This
includes changes in idle eligibility even when no scout starts.

When idle scouting is enabled, human status prints one `Idle scout: <project> ready
(next lens <lens>)` or `Idle scout: <project> waiting (<wait_reason>)` line per project.

Human status also prints one `Batch queued:`, `Batch running:`, or `Batch paused:`
line per active batch job and does not print recent jobs. `Queue:` still counts only tasks.

For each run in `reworks`, human status prints one summary line (`Rework:` or
`Reworked (24h):`), without the notes. When there are any such runs, it prints
`helmraiser show <run> has the notes.` once after the last summary line.

```bash
helmraiser status --json | jq '{queued_count, awaiting_count, running: (.running | length), paused}'
```

`helmraiser status --json` also returns these CLI-only lists (not persisted in
`status.json`), plus the `queue` counts and `status_path`:

| Field | Meaning | Corresponding count |
|-------|---------|---------------------|
| `awaiting` | List of runs awaiting approval | `awaiting_count` |
| `failed` | List of runs ending as `failed` in the last 24 hours | `failed_24h_count` |
| `landed` | List of runs ending as `landed` in the last 24 hours | No corresponding landed count key |

Each row carries the same identity keys — `run_id`, `task`, `project`, `id` and `title` —
plus its own fields. An `awaiting` row also names where to review the run: `worktree`,
`branch` and `base_commit`. Awaiting rows with rework history carry `rework_rounds`,
`coordinator_reworks` and `rethink_task`; the last two are the feedback rework
count and whether it has reached two. Human status gives a rethink hint for each
merge-pending run at the tripwire, except arms of unpicked pairs. It offers `merge rework:`
only if a merge-pending run that can be reworked is below the tripwire.
A paired run's row in any of the three lists has the same `pair` object as in `running`.
A `failed` row's `reason` names no model while the run is one of an unpicked pair.

The Omarchy widget reads the count keys `queued_count`, `awaiting_count` and
`failed_24h_count`.

Every task or run row in `queue_next`, `held`, `never_startable`, `running`,
`resuming`, `awaiting`, `failed`, and `landed` includes `origin`, either
`{"kind": "claude-code" | "fo", "session": "…"}` or `null`. Queued-task rows read
it from the immutable ledger task snapshot; run rows read the run's `task.md` snapshot.
Human status shows it only in the Awaiting your approval table, shortened to
`(origin: <kind>:<first 8 session characters>)`.

## Running unattended

Plain foreground `work` drains eligible tasks until none are left or the queue is
paused. `work --watch` waits for more and, like `work --max-parallel`, also starts
batch jobs when no `--project` filter is set (see [Running the queue](#running-the-queue)).
Before starting queued work it resumes a run handed back to it, if any (see below). It runs
one run per project at a time by default: a queued task whose project has a run that is
not terminal, including one awaiting plan or merge approval or one waiting to be resumed,
is **held**, and `work` takes the next task of another project instead. Raising
`max_runs_per_project` allows siblings only below that limit, when the candidate and
**every** nonterminal sibling declare `paths`, their scopes are conservatively disjoint,
and neither depends directly or transitively on the other via `depends_on`. Wildcards
are compared by literal segment prefixes: patterns that could overlap are held, even
`src/file*.py` versus `src/file*.txt`. Running, resuming and parked approval runs all
consume project capacity. Missing or invalid declarations fail closed. A task's
ledger snapshot is frozen while any of its runs is nonterminal: `add`, re-intake
and direct snapshot updates cannot change its scheduling declarations until the
run settles. Identical snapshot updates are no-ops and cannot requeue an active task.
Higher-limit holds retain the holder fields and add `reason` (`project_busy` for
capacity or missing paths, `paths_overlap`, or `depends_on`), `other_task_id`, and
`detail` when declarations are missing/invalid. Concurrent dependency holds also
include `unmet` explanations naming the sibling. When only held tasks are left, `work` exits as
for an empty queue and names them: `no eligible task` and one `held: <task> by run
<run8> (awaiting merge approval)` line each, or `"held"` rows (`task_id`, `run_id`,
`status`, `pending`) in the `--json` object and in the batch summary. `queue next` previews
the first fresh queued task eligible under the [reader's inputs](#why-a-task-is-not-starting).
Unlike foreground `work`, which stops on a missing required model or an unloadable task
snapshot, `queue next` continues past those errors and can name a later task. It keeps
`held` for project and dependency holds and reports other reasons in `skips` in JSON
(`task_id`, `kind`, `text`, and skip payload) or as `skipped <task_id>: <text>` lines in
text, even when it names a task to start. `approve` and `reject`, once they settle a run,
list that project's queued tasks that are now eligible (`"eligible": {"task_ids", "worker", "worker_serves_project",
"project"}` with `--json`) and say whether a running background worker serves that
project; they do not start one. Provider quota holds can skip tasks whose models use that
provider; see [Why a task is not starting](#why-a-task-is-not-starting). After running at
least one task, skipping one, or honouring a
`worker stop` request, `work` prints a
`Batch:` summary with outcome counts, total cost and time, each run, skipped tasks,
provider holds, and any pause. `summary.counts` includes `resuming` only when at least
one outcome parked at review; the human summary counts it as `resuming` too.
Each `work --json` run outcome includes `coordinator_reworks`, the number of feedback
reworks (zero for a fresh run). The compact batch summary rows do not include this field.
`work` also sends that one-line summary through
`notify-send` when available. Set `"notify": false` in `~/.helmraiser/config.json` to turn
desktop notifications off, or pass `--no-notify` for one invocation.

### Dependency holds

`depends_on` holds only the dependent task, unlike the default-limit active run's
project-wide hold. `queue next`, foreground `work` and the background worker skip it and consider
later tasks of the **same project**, as well as other projects. Held tasks remain
`queued` and still count toward queue depth.

A dependency is satisfied by a `landed` run whose recorded delivered `head_commit`
is an ancestor of the dependent's **local** base branch: task `base`, applicable
project default, or the primary checkout's current branch when unset. A detached
checkout without an explicit/default base cannot satisfy dependencies. PR delivery
requires a merge commit containing that head **and local base catch-up**; a merge
on GitHub alone does not release the task. **Squash merges never satisfy the
recorded-head ancestry check**, even with identical content.

For queued PR tasks held only because delivered heads are `not_in_base`, the worker
attempts local base catch-up before selection, at most once per
`base_sync_interval_seconds` per (project, base). Foreground `work` checks once before
selection. Thus even an all-held PR queue can catch up automatically after an
upstream merge. Dependency evaluation itself remains read-only; other unmet reasons
and merge-delivery tasks do not trigger synchronization.

Unknown same-project IDs, dependencies without landed runs, and latest runs that
failed or aborted hold the task with explanations. A latest failed/aborted run
overrides an earlier landed run (latest means `(started_at, run_id)` descending).
A dependency with a picked pair is judged without the run its pick did not choose: the
rejected arm, though it may have started last, does not hold the dependents.
When the work of such a run reached the base outside Helmraiser, [`helmraiser record-landed`](#recording-work-merged-outside-helmraiser) ends the hold; editing the task files does not, since dependencies come from snapshots.
Cycles hold their members and tasks whose dependency path reaches the cycle;
the reason includes the cycle path. Missing heads, unavailable bases, malformed
snapshots and git errors also hold rather than silently dispatching.

Dependencies come from **ledger task snapshots**, not edits to live task files.
Eligibility is reevaluated on every selection/status call and worker polling
cycle; adding a previously unknown task or advancing the local base can release
a hold without restarting the worker. Evaluation never fetches, pulls, queries
GitHub, merges, or changes task status.

For example, human status prints:

```text
Held: <project-slug>:compose-app depends_on: compose-network: not landed (queued); compose-services: unknown dependency id
```

The corresponding hold payload in `queue_next[].held_by` (and alongside the task
identity in `held`) is:

```json
{
  "reason": "depends_on",
  "unmet": [
    {"id": "compose-network", "reason": "not_landed", "text": "compose-network: not landed (queued)"},
    {"id": "compose-services", "reason": "unknown", "text": "compose-services: unknown dependency id"}
  ]
}
```

### Why a task is not starting

A hold is a reason a queued task is skipped for now while later tasks may start.
In `queue next --json`, `held` is reserved for the legacy project and dependency rows;
`skips` can also contain holds, such as provider quota or Leeboard. `work` reports the reasons
it encounters while looking for tasks to start. The background worker surveys Leeboard
holds separately, even when every slot is occupied.

| Kind | `work` | `queue next --json` | `status.json` |
|---|---|---|---|
| `project` | Hold in held output | `held` | Untagged `held`, `queue_next[].held_by` |
| `dependency` | Hold in held output | `held` | Untagged `held`, `queue_next[].held_by` |
| `invalid` | Validation skip; an unloadable snapshot is an error | `skips` | Tagged `held` |
| `models` | Configuration error | `skips` | Omitted |
| `provider` | Skip for provider quota | `skips` | Tagged `held` |
| `caps` | Skip when spend caps are enforced | `skips` | Tagged `held` |
| `never_startable` | Skip when the projection alone reaches the enforced cap | `skips` | Tagged `held` when this is the admission reason; legacy `never_startable` remains |
| `leeboard` | Skip when the optional check blocks | `skips` | Tagged `held` from the running worker's last survey, for still-queued tasks without another `held` row |

Only tasks actually selected by the implementer pool are exempt from a reviewer quota hold.
Control, high-risk, unassessed, pool-off, and other nonselected tasks still report
`quota:<provider>` when their implement or review provider is held. A pool-selected task
still reports that skip for a held implement provider or a held plan provider when the plan
is required by policy or explicitly requested.

Both readers' admission checks use the persistent caps switch, not a `work --no-caps`
override. Neither applies the running worker's project scope, worker-only in-flight
exclusions or error backoff, or experiment arms in its own checks. Ledger-visible project
holds still count. Neither reader resumes runs or performs base catch-up. `queue next`
checks Leeboard directly; status only reads the running worker's survey.

### Resuming runs

`approve` on a pending plan or scope request (including `--decline`), `rework` on a pending merge
or an open PR-delivered run, and `retry` on a failed run do not run pi themselves.
They mark the run `resuming`, with the stage to resume at in the run's `stage`
(`implement` after a plan or scope approval, decline, rework, or `retry --implement`, `verify`
after an ordinary retry, or `start` for a retry without committed work),
and return. The text output describes what the worker does next (a base update and
verify for `rework --rebase` without a note, still recorded at `implement`) and whether
a background worker that serves the run's project is running (a worker whose
`--project` values do not include it gets
`helmraiser work --project <project>`, as does one whose config excludes the project; no
worker gets `no worker is running: helmraiser worker start (or helmraiser work)`). A running
worker picks the run up within `worker_poll_seconds`. `--json` prints `{"approved": "plan", "run_id",
"task_id", "project", "status": "resuming", "stage", "worker", "worker_serves_project"}`
(`retry`: `"retried"`, the previous failure reason, in place of `"approved"`, plus
`"restarted_without_commits": true` only for a restart at `start`;
`rework`: `"reworked": "merge"`, plus `"rebase": true` only for a rebase request;
a scope approval adds `"approved": "scope"` and the approved `paths`; a decline instead
adds `"declined": "scope"` and `"paths": [<requested paths>]`, with no `approved` key), with
`worker` `running`, `exited` or `none`. `work` (with `--once`, `--max`, `--watch`
and `--project` too) resumes such runs before it picks a queued task, oldest first.
At the default limit a resuming run waits while another run of its project is running
or awaiting approval, and holds that project's queued tasks meanwhile. At higher
limits resumption reuses its existing slot and requires safe paths and dependency
independence from every sibling; a resuming run handed back later never holds it, so
when more runs are resuming than the limit allows, the oldest resume first. Lowering
the limit does not terminate existing runs. The resumed run is
the same run and worktree: after a plan approval it continues exactly as a run does
after its plan; after a retry see below. `work --dry-run` does not resume runs. `reject`
also accepts a resuming run that the worker has not picked up yet.

With the implementer pool enabled, a run that reaches a held reviewer or gets a quota
error during review parks as `resuming` at `review`, without ending the run or asking for
approval. `status` and timeout results from `wait` show the active hold. `log` records
`run_parked` and then `run_resume` with `from: "park"`. A hold already known at review
start costs no review call; a newly discovered hold can cost one failed review attempt.
There is no cap on repeated parks. If the worker detects an abort before handing the
run back, including one requested during service shutdown, it ends the run as `aborted`.

The worker or next `work` pass can pick up the same run, worktree and recorded reviewer
when the automatic 30-minute hold expires or `helmraiser queue resume` clears it. A manual
hold lasts until its deadline or until `helmraiser caps release <provider>` removes it;
`queue resume` does not clear it. No other reviewer substitutes. The run continues from the
saved review inputs, or from verify if an evidence result is missing or duplicate step names
make the saved results ambiguous. It also resumes from verify if the worktree's HEAD changed
while parked or it has uncommitted changes. The time spent waiting does not count against the
run's active budget, and resuming from a park does not reset the cost safety allowance.
The parked run still occupies a project slot: with the default `max_runs_per_project: 1`
the project's queue stays held until the run can continue.

### Cleaning up failed runs’ worktrees

For worktree removal, only `failed` and `aborted` runs qualify: either a later run of the same task
landed (`superseded`), or the run ended more than seven days ago (`age`, by default).
Dirty worktrees, including untracked files, are kept. Removal never uses force;
branches and commits remain. Each removal records a `worktree_cleaned` ledger event.

```bash
helmraiser clean --dry-run --json
helmraiser clean --project /path/to/repo --dry-run
helmraiser clean --project /path/to/repo --json
```

The same sweep removes refs under `refs/helmraiser/fixes/` for runs in the project's
ledger that ended as `landed`, `failed` or `aborted` strictly more than seven days ago
by default. It leaves refs of runs awaiting approval and of unknown runs alone. A fix
ref does not require a worktree and is not deleted just because its worktree was removed.
`--dry-run` reports eligible worktrees and refs without deleting either.

Watch workers also sweep at most hourly, only while the queue is unpaused and only
for projects in their scope with no running child (including scouts). Manual
`clean` works even while paused. JSON returns
`{"dry_run": false, "runs": [...], "discarded_fixes": [...]}`. `runs` still lists only
worktrees. `discarded_fixes` lists `{project, run_id, refs}` for each affected run, with
`refs` entries `{ref, action, detail}` (`removed`, `would_remove` or `kept`). Missing
project folders are skipped silently. If an existing project cannot be inspected,
`discarded_fixes` has one `{project, refs: [], detail}` entry for the project, no
`run_id`; text shows the diagnostic once for that project. Text lists each action
with its ref or worktree and any diagnostic, then prints the
unchanged removed/would-remove/kept counts for worktrees. The watch worker reports ref
removals separately under `cleaned_fixes`.

Set `cleanup.failed_after_days` to a positive integer in `~/.helmraiser/config.json`,
or disable age cleanup with:

```json
{"cleanup": {"failed_after_days": null}}
```

`null` keeps discarded fix refs and disables worktree cleanup by age; superseded worktrees
still qualify. Once a run's worktree is cleaned, it cannot be retried: queue the task
again instead. Ledger history and session transcripts remain.

### Retrying a failed run

`helmraiser retry <run> [--json]` is for a run that ended `failed` with `blocked: …`,
`verify_exhausted` or `verify_failed: …` because the task's own verify (or evidence)
step was wrong, while the implementation may be fine. It also takes a `budget:…` failure
(see [Retrying after a budget failure](#retrying-after-a-budget-failure)) and a
`services: …` failure, which resumes at `verify` where the services start again when the
run has commits. A `setup: …` failure is also
retryable, but only when nothing was committed (see [Restarting without commits](#restarting-without-commits)).
Fix the task file if needed; a cost stop alone does not require an edit. `retry` then:

- refuses a run that is not `failed`, one that failed for another reason, one whose task
  has been queued or run again since (only the task's latest run, while the task is
  `failed`; the run that a pair's pick did not choose never counts as the latest), one
  arm of an unpicked pair (see [Retrying a pair](#retrying-a-pair)), or one whose
  worktree, branch or worktree metadata is gone;
- re-reads the task from the file it was registered from, validates it with the same
  loader and rules as a queued task (`policy: auto` is refused when the project sets
  `require_approval`), and replaces the ledger's task snapshot and the run's `task.md`
  with it, so a corrected `verify` or `evidence` block takes effect;
- hands the run back to the worker at stage `verify`, except for a restart at `start`
  when there are no commits and the worktree is clean (or the failure was in setup or
  starting the services). Either form of retry starts a fresh cost safety allowance;
  cost and token totals continue to accumulate on the same run.

For an ordinary retry, the worker then commits any uncommitted changes in the worktree
(`helmraiser: uncommitted work of <id> (retry)`, with the `chore(helmraiser):` prefix
when the history is Conventional Commits), runs verify, and on a pass runs
evidence, the review and the policy decision as usual, so the run usually ends
`awaiting_approval` and `approve`, `reject`, `status` and `report` treat it like any
other run. There is no implement session or review-feedback round unless the retry parks
at review for quota, in which case it resumes with the usual review-feedback rounds. The
same exception applies to a mechanical rebase that parks at review. The retry's verify
result replaces the last iteration's in the ledger. When verify fails again the run ends
`failed` with `verify_failed: <step names>`, which can be retried again.

`helmraiser retry <run> --implement [--json]` is for a run whose branch needs more work
rather than a re-check: on 2026-09-30 a run's tests were wrong because the implementer
wrote them while its database was unavailable. It has the same eligibility checks and
re-reads the task file the same way. Except for a restart without commits or a budget
failure, it also refuses
a run that has no failed verify result in the ledger (one blocked with uncommitted edits
before its first verify, say), and hands the run back
at stage `implement` (`"stage": "implement"` in the JSON). The worker then continues the
implement loop on the same branch and worktree, with earlier commits and any
uncommitted changes kept:

- the first prompt, in the run's first implement pi session (`<run-id>-implement`, so the
  implementer keeps its conversation), says the owner handed the run back after it
  failed (with the reason), asks it to re-read the task file, and carries the last
  verify results as a normal failed iteration's feedback: each failed step's excerpt
  and the path of its full log;
- iterations get a fresh budget: the implement model has the task's `max_iterations`
  again (the ledger's iteration numbers carry on), and the active time budget restarts.
  A run that has had a budget retry only gets the time and iterations that remain;
  the cost safety allowance starts fresh either way;
- the escalation ladder starts again: the implement model first, then the fallback
  with half the iterations, even when the failed run had already escalated;
- evidence, the review, the review-feedback round and the merge decision follow as
  for any run. The run event `run_resume` records `"from": "retry"` and the stage.

After rebasing the run worktree onto its recorded base branch outside the run, use
`helmraiser retry <run> --adopt-base` (also accepts `--implement` and `--json`). This
records that branch's current tip in the ledger and worktree metadata and adds a
`rebased` event; it does not perform a rebase. It refuses an unfinished rebase, a base
tip that is not an ancestor of the worktree's `HEAD`, or an unchanged recorded base
("nothing to adopt"). Ordinary retry does not auto-detect a host rebase.

#### Retrying after a budget failure

A `budget:cost`, `budget:time` or `budget:iterations` failure can be retried if the task
file leaves room for both iterations and active time. `max_iterations: 12` means 12 in
all, not 12 more. `retry` compares the file with what the run has used and, without room,
exits 2 before replacing its snapshot, naming what was used, the limit and the file to edit:

- `max_iterations` must exceed the run's iterations so far;
- `max_minutes`, plus the extra minutes of its reworks, must exceed its cumulative active
  minutes.

No cost edit is needed. The retry can spend the full global safety allowance again,
regardless of the estimate or how much the run has already spent.

Time and iterations remain cumulative in later resumes, including a plan or scope
approval. The `run_resume` event records `"budget_retry": true`, and the implementer's
directives state the remaining minutes and iterations. Only a later rework has its own
iteration allowance. The approval policy does not
change. The plain form verifies, collects evidence and reviews the branch without an
implement session. Work the stopped session left uncommitted is committed first, in both
forms (`… uncommitted work of <id> (retry)`), so the branch is what gets verified and
reviewed. `--implement` needs no failed verify result: without one, the prompt asks the
implementer to compare the branch with the task and finish what is missing, and if that
first session changes nothing, Helmraiser verifies the branch as it stands. A run with no
commits and a clean worktree restarts with time and iterations still cumulative.

#### Restarting without commits

When `HEAD` still equals the run's base commit and the worktree is clean, `retry`
restarts the run's work instead of trying to verify an empty branch. A `setup: …` or
`services: …` failure also qualifies with uncommitted setup debris; a `setup: …` failure
with commits remains refused.
`--implement` means the same thing here and does not require a failed verify result.
A dirty worktree with any other failure still follows ordinary retry behavior:
verify by default, or `--implement` only when a failed verify result exists (or the
failure was a budget).
Other failure reasons (including isolation, auth, worktree and
`error:` failures) do not become retryable.

After the task file is re-read, the worker resumes the same run id, branch, worktree
and ledger history at `start`, in this order:

1. Run setup unless the latest recorded attempt passed with the same effective command.
   Missing, failed, timed-out, unfinished or changed setup runs again; a skipped setup
   records `setup_skipped` with `{"reason": "passed earlier"}`. Another setup failure
   ends with the usual `setup: …` reason and can be retried again.
2. Reuse an existing plan and its approval state; otherwise plan only when `plan: true`
   or `approve-plan-first` requires it. The latter waits for plan approval as usual.
3. Implement, verify, collect evidence and review as a normal first iteration, including
   review feedback and the policy decision. The first prompt explains the failed reason,
   says nothing was committed, and asks the implementer to read the possibly changed
   task file and start from the beginning. It carries no old verify results.

The worker does not repeat preflight, worktree creation, materialisation or base sync.
The implement conversation stays in `<run-id>-implement`. Allowances are identical to
`retry --implement`: fresh `max_iterations` on the implement model, continued ledger
iteration numbers, restarted active time, a fresh cost safety allowance, and a fresh
escalation ladder even if the failed run had escalated. After a budget failure,
iterations and active time stay cumulative.
The `handed_back` and `run_resume` events include `"stage": "start"` and
`"restarted_without_commits": true`; `run_resume` keeps `"from": "retry"`. Retry JSON
includes that extra key only for this case. Text output also explains that the worker
restarts the run from its start.

### Recording work merged outside Helmraiser

`helmraiser record-landed <run> --commit <rev> --note "<why>" [--json]` is for a `failed` or
`aborted` run whose branch reached its base branch without Helmraiser: an agent finished it
by hand and the branch was fast-forwarded. The run stays `failed`, so a task that
`depends_on` it stays held (`latest run <id> failed`), and editing task files does not
help, since dependencies come from ledger snapshots. This command records the fact. It
moves no git ref and does not touch the base branch.

It reads the task from the ledger snapshot, not the task file, and refuses, writing
nothing, when:

- `--commit` or `--note` is missing, or the note is blank (exit 2);
- the run is not `failed` or `aborted`: a running, awaiting-approval, resuming or
  landed run goes through its normal path (exit 2);
- the run is not the task's latest run, or the task no longer has the run's status (exit 2);
- `<rev>` is not a commit in the run's project (exit 2; the ledger stores the full SHA);
- the commit is not an ancestor of the tip of the run's `base_branch`
  (`refs/heads/<base_branch>`, exit 2). A dependency hold compares a landed run's
  `head_commit` with the dependent's base, so a commit outside it would release nothing;
- the run has no recorded base branch, the base branch no longer exists, the task
  snapshot cannot be read or git fails (exit 1).

Then it:

- makes the run and its task `landed` and sets the run's `head_commit` to the full
  commit. `failure_reason` is cleared, as for every landed run; `ended_at` is kept, the
  end of the run's work, so durations and spend windows do not move;
- appends a `landed_outside` event with `commit`, `note`, `previous_status`,
  `failure_reason`, `branch` and `previous_head_commit`, so the original failure stays
  recorded; `helmraiser log` shows it on one line;
- adds a first bullet to the run's `summary.md` saying the landing was outside Helmraiser
  and not verified or reviewed by it. The sections below it still describe the run as it
  ended, and `report` marks the entry (`landed_outside` with `commit` and `note` in
  `--json`);
- removes the run's worktree when it is clean, with a `worktree_cleaned` event whose
  `reason` is `landed_outside`, because the cleanup sweep only looks at `failed` and
  `aborted` runs. A dirty worktree, untracked files included, is kept and reported
  (`dirty: N paths`), and the sweep will not take it later. The branch is always kept;
- lists the queued tasks that can now start, as `approve` does.

It writes no approval row: nothing in Helmraiser approved the merge. Earlier failed or
aborted runs of the same task count as `superseded` for `helmraiser clean`. A later
`retry` of the run is refused, as it is no longer `failed`. Helmraiser does not check that
the commit contains the run's work.

With `--json` the result is `recorded: "landed_outside"`, `run_id`, `task_id`,
`status`, `previous_status`, `failure_reason`, `commit`, `base_branch`, `branch_name`,
`note`, `worktree` (`action` `removed`, `kept` or `absent`, plus `path` and `detail`) and,
when there are any, `eligible` as for `approve`. A refusal is `{"error": "…"}`.

### Reworking a run awaiting merge approval

`helmraiser rework <run-or-unique-prefix> [--note "<feedback>"] [--rebase] [--json]` accepts
`awaiting_approval` with a pending **merge** approval, not a pending plan. A run of an
unpicked pair is refused: see [`rework` on a pair](#rework-on-a-pair). It also accepts
`landed` runs with `delivery: pr`, a recorded `pr_url`, and a PR that
`gh pr view <url> --json state` reports as `OPEN`. Closed or merged PRs and non-PR
landed runs are refused (exit 2); gh failures or invalid responses are reported (exit 1).
One of
`--note` and `--rebase` is required. Supplied empty or whitespace-only notes and
ineligible states are refused (exit 2); missing
worktree, branch or metadata is an operational error (exit 1). Valid notes are
preserved verbatim. The request closes that approval as `rework` and atomically records
`rework_requested` with the note, last review's findings, round and time and iteration
allowances. It hands the same run back at `resuming` / `implement`, without spawning pi.

At the second coordinator rework, Helmraiser advises rethinking the task at merge
approval instead of recommending another rework: reject the run with a note, then
rewrite or split the task file before queueing it again. Any rework with feedback
counts, including `--rebase` with `--note`; `--rebase` alone does not. This tripwire
is advisory: `approve` still delivers the run as it is, and `rework` is not blocked.

For an open PR, reopening retains the run ID, branch and PR URL without changing historical
approvals. It fetches the published branch from `origin` and restores a removed worktree
at that head; local-ahead or divergent branches and dirty trees are refused, never reset.
If `land` recorded a newer base already contained in the published head, reopening keeps
that base even when the local base branch is behind.
A recreated worktree runs setup again before base integration or implementation. The
ledger records `rework_reopened` and clears the delivered head. Dependents stay held
during rework and until the newly delivered head is in their local base. The same notes,
governed gates and bounded allowances below apply. A successful subsequent approval updates
the **original PR branch** with a non-force fast-forward push, without opening another PR.

`--rebase` (alone or with `--note`) is for a run whose base branch moved, including
one parked by `finalize_refused`. It is refused (exit 2) when the local base branch
is already contained in the run branch; use plain `rework --note` then. The target
is the local base branch for both `merge` and `pr` delivery; base integration does not
fetch that base (reopening does fetch the PR branch).

With `--rebase` alone, `rework_requested` carries `mechanical: true`. The recorded
note is `Rebase the run branch onto the current base branch.` and no old findings
are carried. The worker rebases an unpublished branch, or merges the base into a
published PR branch without rewriting its commits. Verify checks that the branch
contains the current local base tip, adopts that tip as the run's base commit, and
records `rebased` with `mechanical: true` for worker integration. Path scope is
checked against the adopted base. If verify passes, the worker runs evidence and
review and returns the run to merge approval without an implement session or a
new iteration. Failed evidence makes the verdict `uncertain` without starting implement.

The worker checks that the expected worktree is on the run branch before setup and
again before integrating. If a merge or rebase is already in progress, it fails the
run as blocked and leaves the operation untouched, including a rebase with detached
HEAD. If the worktree has staged edits, unstaged edits or non-ignored untracked files,
it hands them to implement without changing them. The base update instructions still
come first; the rework note in the prompt asks the implementer to preserve the work.
If Git integration fails or times out, the worker aborts its attempt and checks that
it restored the original branch, commit and clean worktree with no integration
in progress. It hands off the conflict paths or Git diagnostic only after successful
restoration; otherwise the run fails rather than starting implement.

If integration succeeds but verify fails, the worker hands the implementer the failed
verify results without undoing the integration. Verify checks cleanliness again before
running acceptance commands: for example, a base update that exposes a previously
ignored file fails `worktree-clean`. The ledger records `rebase_mechanical_fallback`
with the base branch, a detail, and reason `conflict` (integration failed or was
skipped due to uncommitted work) or `verify_failed`. If the
verify gate has not adopted the base (for example, it moved again), the prompt still
includes the base update instructions.

With `--rebase --note`, the implementer integrates the base from the start. For
an unpublished branch the prompt starts with `git rebase <base branch>` instructions;
for a published branch it asks for `git merge --no-edit <base branch>` instead.
These same instructions apply when the worker hands off an integration failure.
Resolve conflicts preserving both sides' intent and complete the rebase or merge;
if resolution is impossible, abort it and answer `BLOCKED: <reason>`. The `rebase`
verify gate checks the integration before other verify steps. Published commits
must not be rewritten or force-pushed. For unpublished branches, `approve` still
rebases automatically when it can. Neither `approve` nor `land` rebases published
commits during approval. If the reworked PR branch lacks the current local base,
`approve` refuses with a hint to use `land` or `rework --rebase`. `land` can update
the PR and then integrate the fetched base before CI.

Like `retry`, rework first re-reads the task file and makes it the run's snapshot, so
edits made since reach the run; an invalid file refuses the rework (exit 2). The worker
keeps the branch, worktree and delivery mode (`merge` or `pr`). When an implement
session is needed, its first prompt contains the approver's note (after any rebase
request), then all findings from the last review, then task context and acceptance
commands. Minor findings are required feedback on rework even if they did not trigger
an in-run fix. Only a verify failure from worker-led integration
adds verify feedback to that first prompt. Notes do not change declared paths or
acceptance commands; the task file does. The reviewer gets every recorded rework
note of the run, oldest first, under `## Owner's rework requests`, as amending
the task brief and acceptance block. Approved plans remain available. If the run enters
implement, it ordinarily starts a fresh escalation ladder, with the fallback used only
within the remaining allowance. A pool run with a different fallback starts directly on
that model (see [Model profiles and budgets](#model-profiles-and-budgets)). Normal
verify → evidence → review runs again, and the same in-run fix rules apply after the new
review. Success returns to merge approval, **even under the original `auto` policy**;
only a subsequent `approve` performs delivery. Failure follows the usual failure path.

For original task iteration cap `N`, each accepted request grants `A = min(2, N)` new
iterations beyond those already used. This is **one shared cap** across primary,
fallback and in-run review fixes. Unused iterations from earlier rework
requests do not carry forward. Each request adds `max_minutes × A/N` minutes (fractional
minutes are not rounded up). Completed active-run minutes count; approval and worker-queue
waits do not. Each accepted rework starts a fresh global cost safety allowance at the
recorded lifetime cost. New requests grant no extra dollars; any extra dollars recorded
in historical requests are ignored. The reviewer retains its timeout floor and exemption
from cost termination, while its usage still accumulates. Plan and scope decisions and
quota resumes retain the recorded allowances without granting another one.

`summary.md`, `report` and single-run `show` show ordered rework rounds and full notes.
Report JSON adds `rework_rounds` and `reworks` only for reworked entries. Reworked entries
in its awaiting lane also include `coordinator_reworks` and `rethink_task`: the count
excluding rebase-only requests and whether it has reached two. At the tripwire the
report's merge-approval guidance replaces the rework offer with a rethink hint.
Status text summarizes rework history. Status JSON reads it independently of summary
files and includes full requests only for nonterminal runs.

### Running the queue

`helmraiser work` runs the queue in the foreground, in a terminal, one run at a time,
and exits when nothing is eligible. `--project <repo>` (repeatable) limits it to those
repositories; without it, `work` serves every project but those in
`worker_exclude_projects`. A `work` loop reconciles orphaned runs of the projects it
serves only.

`helmraiser work --watch` keeps running instead: it is the long-running worker. It runs
each run in its own child process (`python -m helmraiser work --once --json --project
<repo>` with the same data directory and caps flag). Before starting a child, it compares
`max_parallel_runs` with the number of children plus one for each live preflight check in
its data directory. A scout doing preflight counts in both roles; a supervised draft pass and
its own acceptance check together count as one slot. Already-running children continue.
Independently, `max_runs_per_project` limits each project's
nonterminal runs (default 1); higher limits permit only opted-in,
disjoint, dependency-independent tasks. The two runs of an experiment's pair take one of
those project slots together and a child each. A fresh child temporarily blocks further
starts of its project until its run is registered through its task lock and PID. Each time a slot is
free it starts projects with a run handed back to the worker first (a plan approval,
`rework`, or `retry`), then takes eligible tasks and batch jobs by priority, oldest
first within each priority. An exact tie goes to the task. Each batch job runs as
`python -m helmraiser batch run JOB --json` with the same data directory and `--no-caps`
flag if set. It takes one global child slot, no project slot, and does not increment
`--max N`'s task run count. Provider holds and `stop_at` caps can defer a batch job;
project Leeboard holds do not apply. Workers with `--project` neither start nor resume
batch jobs. After runnable work is exhausted, a watching worker considers
[waiting scout drafts](#managing-drafts) before it considers eligible scouts. It starts at most one
`python -m helmraiser drafts auto-queue <repo> --json` child at a time across all projects it
serves, using the same data directory. A draft pass does not count towards `--max N` or the
per-project run limit, so runs can start in its project while it is active. It cannot overlap a
scout of that project started by the worker, and the worker excludes the project from base sync.
A scout is a supervised `python -m helmraiser scout <repo> --json` child. It uses effective
per-lens automation, occupies one parallel slot without incrementing `--max N`, and never
overlaps another worker child for its project. Foreground `--max-parallel` drains neither start
draft passes nor scout. The worker starts nothing
while the queue is paused, for a task that `work` would skip (invalid, provider out of
quota, over the spend caps, or under an optional [Leeboard hold](#leeboard-optional)), or for a project outside its scope. When nothing is eligible
it waits and re-checks every `worker_poll_seconds`, and at once when a child ends; it exits only on `worker
stop`, after `--max N` runs, or on an error outside any one project (the ledger, the pi
version check at startup). A run child that ends without a run (an error such as
unavailable isolation, or another worker took the run first) keeps its project out for
5 minutes. `--max-parallel N` without `--watch` runs the same way but exits once
nothing is running and nothing is eligible. `--watch` and `--max-parallel` cannot be
combined with `--once` or `--dry-run`.

Dependency-held PR base checks run on polling ticks even when unrelated projects
occupy all slots. They respect project scope and never run while the queue is paused,
while that project has any nonterminal run (including awaiting approval or resumable
runs), while it has a child, or while it is backing off. Merge delivery is excluded.
Sync failures are logged without stopping the worker and retried after the per-base
interval; successful synchronization lets normal selection re-evaluate the hold.
Stop requests prevent further checks.

An error in one project's work does not stop the worker: reconciling that project's
orphaned runs (`stage` `reconcile`), loading and checking its next task, which reads the
project's `.helmraiser/project.toml` (`task`; a key the running code does not know fails
here), starting its child (`start`), or a child that exits non-zero without a run
(`run`), or spawning/running a scout (`scout`). The worker prints a `project_error`
event, lists the error under `worker.errors` in `status --json` (and in `status` and
`worker status`) until that step works again, and leaves the project out for 5 minutes
while it serves the others. Existing siblings continue; a sibling started before a
run infrastructure error cannot clear it merely by finishing successfully. Orphans
and restored children are tracked by run identity, not collapsed by project.
A failed scout does not stop the worker. Once
per distinct error it also writes the traceback, when there is one, to its log and
sends a desktop notification.

Draft-pass check, start and completion errors do not hold back the project's other work or
appear under `worker.errors`. The worker logs the error, sends one desktop alert per project and
distinct error text, and retries on the ordinary draft-pass cadence. An eligibility refusal is not
an error. If the worker cannot reload draft-pass settings, it logs the error once per consecutive
distinct message and does not use stale settings. A busy ledger during the eligibility check
follows normal busy handling and can be retried on the next tick without starting the cooldown.

`work --watch` runs committed Helmraiser code only, so uncommitted edits in the checkout
never reach its runs. Started from the checkout (the editable install), it exports
`src/helmraiser` of HEAD with `git archive` into `<data-dir>/code/<commit>/` (through a
temporary directory renamed into place; an existing snapshot is reused), checks that
the snapshot imports, and re-execs itself with the same argv and pid, with
`PYTHONPATH=<snapshot>/src` in front and `HELMRAISER_CODE_SNAPSHOT=<commit>` and
`HELMRAISER_SOURCE_REPO=<checkout>` set. Its run, scout, batch, drafts and structure-note
children inherit that environment, so they import the same snapshot. On its snapshot it records the commit as `code` in
`worker.json` (`worker status` shows `code: 30f784a (snapshot)`, `status` shows it on
the `Worker:` line), prints `{"code_snapshot": {commit, path}}`, and deletes older
snapshots except those still used by running children and the two most recent other
snapshots. When HEAD does not import it does not start
(`cannot serve from a code snapshot of …`), and when the markers are set but `helmraiser`
does not load from the snapshot it refuses to serve. Setup, verify and evidence steps,
and the run's own git commands (so the project's git hooks), get the environment
without the snapshot entry and markers, so they test the worktree's code. A Helmraiser installed outside a git checkout runs as it is. Interactive commands
(`work --once`, `status`, `approve`, …) always run from the checkout.

`work --watch` restarts itself on new Helmraiser code. Every `worker_poll_seconds` it
reads, with `git rev-parse`, the tree of `src/helmraiser` at HEAD of the checkout (the
committed state only). When a commit changes that tree (a merge into the checkout; not
a docs-only commit, and not an uncommitted edit), it exports a snapshot of the new
commit, checks that it imports, and immediately re-execs onto it without waiting for
runs, scouts, batch jobs or draft passes to finish. Children keep running on their original snapshots.
Before re-exec it saves a private `restart_children` handoff in `worker.json`; the new
image adopts those children before scheduling or orphan reconciliation. They keep their
parallel slots and any project scheduling constraints. The handoff preserves batch job
IDs, so the new worker will not start another child for a job before its adopted child
claims it. Output and completion notices are
handled normally when children finish. Missing or reused child pids release their slots;
unfinished runs are reconciled and orphaned batch jobs are paused.

The argv and pid, and so `worker.json`, stay the same; the record gains `restarted`.
It notifies `worker restarted on new code (<old> → <new>)`. `worker stop` still starts
nothing new and waits for runs, scouts, batch jobs and draft passes, adopted ones included;
a pending stop takes precedence over restart. When the new snapshot does not import or re-exec fails,
it stays on its old snapshot with those children, keeps serving, notifies why, and tries
again only after the next change. It does not restart under `--max`, outside a git checkout,
or with `"worker_restart_on_code_change": false`.

A structure-note pass uses no parallel slot, blocks no project and is not listed as an
active child. On stop, SIGTERM or before restart the worker terminates and reaps the pass,
giving it 10 seconds after SIGTERM before sending SIGKILL. A successful restart drops a
waiting publication; the new worker checks for pages in its own sweep. If restart fails,
the old worker still publishes those pages unless a stop was requested.

`helmraiser queue pause` stops the worker from starting new runs, scouts, batch jobs, draft passes
and structure-note passes, and from automatically requeuing paused jobs. Existing children
continue, and a publication already waiting still goes ahead. `queue resume` permits
starts again; see also [Leeboard holds](#leeboard-optional).

The background worker never ends silently: when it exits for any reason but `worker
stop` (an error, SIGTERM, `--max N` done), it records `exit` in `worker.json`, which
`helmraiser status` shows as `Worker: exited (error: …)`, and sends a desktop
notification (`worker exited (error: …)`). A SIGKILL cannot be recorded. A ledger
still locked after SQLite's 30-second busy timeout does not end it: the tick or the
`status.json` rewrite that hit the lock is dropped, the worker prints `ledger_busy`, and
the next tick tries again; its reconcile closes a run whose child died on the same lock.
Other SQLite errors outside project-local checks still end the worker. The ledger and each project's `state.db` run
in WAL mode with `synchronous=NORMAL`: a commit does not fsync, so a slow disk does not
hold the write lock, and a power loss can drop the last commits but cannot corrupt the
file.

With `--json` the worker prints one line per event: `{"started": {pid, project,
run_id, kind, started_at}}`, `{"finished": {…, "exit_code", "runs": [outcome…], "output":
[the child's other lines]}}`, `{"scout_started": {…}}`, `{"scout_finished": {…,
"exit_code", "scout_id", "outcome", "drafts", "report", "output"}}`,
`{"drafts_started": {…}}`, `{"drafts_finished": {…, exit_code, reason, results, error?}}`
(`reason` and `results` are the command's payload, or `null` and `[]` without a valid result;
`error` is present on a nonzero exit or invalid result),
`{"drafts_error": {project, stage, error}}` (`stage` is `check`, `start` or `settings`;
`project` is `null` for `settings`),
`{"batch_started": {…, "job_id"}}`, `{"batch_finished": {…, "exit_code", "job_id",
"outcome", "items_done", "items_failed", "cost_usd", "results_path"}}`,
`{"batch_resumed": {job_id, reason}}`, `{"batch_start_error": {job_id, error}}`,
`{"batch_check_error": {job_id, stage, error}}` (`stage` is `admission`, `resume` or
`reconcile`), `{"scheduling_error": error}` when configuration cannot be reloaded
(the worker skips that pass rather than using stale caps),
`{"batch_child_error": {…, "exit_code", "job_id", "error"}}` for a failed child without
an outcome (exit 5 is a refusal, not an error),
`{"structure_notes_started": {pid}}`,
`{"structure_notes_finished": {pid, exit_code, written, failed, skipped, errors}}`
(counts and diagnostics, not note text), `{"structure_notes_start_error": error}`,
`{"skipped": task, …}` (once per task and reason; see [Leeboard events](#leeboard-optional)),
`{"base_sync": {project, status, reason, base_branch, remote, upstream,
from_commit, to_commit, upstream_commit, …}}` for no-run base attempts (with `detail`
on failures; foreground `work --json` emits this shape too),
`{"paused": …}`, `{"reconciled": […]}`, `{"project_error": {project, stage, error,
since, retry_at}}`, `{"ledger_busy": {stage, error}}` (`stage` is `tick` or
`status`), `{"code_snapshot": {commit, path}}`, `{"code_changed": {from, to,
running}}`, `{"restarting": {from,
to}}`, `{"restart_failed": {to, error}}`, `{"stopping": true, "running": N}`, and the
usual final `{"runs", "paused", "held_providers", "summary"}` object. It sends one
desktop notification per finished run (`<task>: landed — $0.42, 12.5 min`) instead of
a batch notification, plus the error/restart notifications above. A scout that writes
drafts normally sends `N drafts for <project> — helmraiser drafts`; a zero-draft scout
normally sends no draft notice. A successful scout among the project's first three
retained [idle starts](#idle-time-maintenance) sends the idle-specific notice instead,
even with zero drafts. Batch outcomes `done`, `failed` and `paused` get their own
notification and do not appear in the final run summary. Current task skips are also
available under `worker.skips` for the recorded background worker. `--no-notify` or
`"notify": false` turn notifications off.

To keep the worker running after the terminal closes, start it in the background:

```bash
helmraiser worker start              # work --watch in the background
helmraiser worker start --project ~/Work/a --project ~/Work/b --max-parallel 3
helmraiser worker status             # running/exited/none, active children and errors, log tail
helmraiser worker stop               # lets active children finish, then stops
```

`worker start` spawns `python -m helmraiser work --watch --json` detached (it survives the
terminal), appends its output to `<data-dir>/worker.log`, and records the pid, start
time, argv, log path, project scope and parallel limit in `<data-dir>/worker.json`; a
second start is refused while a worker is running. The running worker publishes its in-flight
children, project errors, scheduling skips and `leeboard_holds` survey in
`<data-dir>/worker.active.json`. `worker status --json` and `status --json` read this file
when it belongs to the running worker. `worker status` labels active draft passes and prints
the last five log lines as one short line per event (a finished draft pass shows an error, a
pass reason, or considered and queued counts). Lines are cut to 120 characters;
`worker status --json` keeps them raw in `tail`. `worker stop` only asks: the worker starts
nothing new, terminates the structure-note pass if running, lets runs, scouts, batch jobs and
draft passes finish, and prints the usual batch summary (`stopped: on request`).
Use `helmraiser abort <run-id>` for an immediate stop of one run. The worker
lowers its own soft `RLIMIT_CORE` to 0 at startup, so it and every child process it
spawns write no core dumps.

Use `helmraiser work --dry-run` first to print the first spawn's argv, directives and
prompt without running anything. If another worker already holds a queued task's lock,
`work` skips it without failing the task and continues to the next queued task.

## Leeboard (optional)

Leeboard (`lb`) optionally adds holds that pause fresh runs or landing, a brief in
implementer directives, and run-authored entries in reports. Without `lb` on PATH,
the integration is not in use: scheduling and landing proceed silently, directives
and reports omit its context, and doctor labels it optional. An installed but failing
executable remains fail-soft with the diagnostics described below.

### Leeboard holds

`helmraiser land` checks `push` and then `merge` holds before approving or changing refs;
an active hold exits 3. Missing `lb` silently continues; broken `lb` warns and continues,
as below.

An active Leeboard (`lb`) hold whose `blocks` contains **`helmraiser-run`** skips fresh
queued tasks in its scope. The task stays `queued`: no run row, worktree, pi session,
or failure is created. A watching worker starts it on the first scheduling pass after
release or expiry, without re-intake. Foreground `work` exits when all tasks are skipped;
watch mode keeps polling. Running and resumed runs are unaffected. `--no-caps` does not
bypass a Leeboard hold; release the hold instead.

Helmraiser checks the task's own project directory. Global and machine holds apply to
all projects; project-scoped holds require the project to be registered in Leeboard
with `lb project add`. Other projects may still start. The console (or background
`worker.log`) names the reason:

```text
skipped <task>: leeboard hold: [hold-id] Tunnel open (release: close tunnel)
```

The supervisor announces each task once while the reason is unchanged, and again when
the hold set changes. The recorded background worker publishes the skips it encounters
while selecting tasks to start, including quota, caps and invalid tasks, as
`worker.skips: [{task_id, reason}]` in `status --json` and `status.json`; human status prints
`Skipped: <task>: <reason>`. This list does not include every queued task's reason.
Foreground `work --watch` has console output only. These are live reasons, not durable
ledger history (D8); skips have no run to attach events to. No hold-specific desktop
notification is sent.

With `--json`, worker `{"skipped": task, …}` events (once per task and reason) for
Leeboard carry `"leeboard_hold": [{id, title, release, until}]`, keys only when set,
with a capped raw `"text"` fallback when holds cannot be parsed. The worker emits
`{"warning": text}` when an installed Leeboard check is unavailable (also emitted by
foreground `work --json`). Unlike the global queue pause, a hold tagged `helmraiser-run`
skips fresh queued tasks in its scope, not scouts.

After selecting starts, the worker surveys the queued tasks in its configured project
scope, even when there are no free slots. Tasks skipped for an earlier admission reason
(such as a project or dependency hold) do not reach the Leeboard check. The survey and
start selection share a cache, so there is at most one `lb check` per project per pass
(normally every `worker_poll_seconds`, default 30 seconds; child completion may trigger
another pass). The background worker publishes the survey as `worker.leeboard_holds`,
separate from `worker.skips`. A paused pass or an unexpected survey error clears it.

Each supervised child checks again: if a hold appears between parent and child,
the child exits 0 without a run and the existing five-minute no-run backoff applies.
Checks time out after five seconds per project. Missing `lb` silently schedules normally.
An installed but broken `lb` **warns and schedules normally**, once per unchanged failure
streak; a changed failure or failure after recovery warns again. `helmraiser doctor`
reports informational executable and store path/existence diagnostics without affecting
readiness; an absent executable says `not installed (optional)`, so an owner can notice
an unavailable gate. Only exit 3 holds tasks, even with malformed output; no Leeboard
store is created or changed by Helmraiser's checks.

### Leeboard brief

Helmraiser generates a Leeboard brief in its host process with `lb brief --cwd <worktree>`,
falling back to the task's project if there is no worktree yet. Leeboard resolves a
worktree to its primary checkout's registered project. The source is owner- and
agent-authored holds, grants, rules, references, inbox and repo state in `$LEEBOARD_HOME`
(or `~/.leeboard`), with `LEEBOARD_HARNESS=helmraiser` and `LEEBOARD_SESSION=<run id>`.

The brief appears under `## Leeboard` after project notes in implementation directives
only, not plan, review or scout directives. It is advisory context: the task file and
directives win on conflict. The implementer is told to skip other brief or recall steps
and not run `lb brief` again. This context is distinct from project notes and from the
scheduling Leeboard hold gate, which can skip a fresh task before a run starts.

Scout inputs include the project's Leeboard hold, grant and rule titles from `lb brief`
when `lb` is available.

With an available brief, implementers get guidance for rare writes: entries must change
an agent's actions, be unavailable from the repo or tools when needed, and have an author
and end condition. Progress, code facts and unfixed defects belong in the final message.
Workers may hand off context beyond the diff and final message only to a validated Claude
Code origin session, ask unresolved questions via
requests while continuing useful work, or record lasting rules learned the hard way.
Coordination lifecycle changes belong to the owner and interactive sessions; workers must
not retry or bypass exit 6 (not permitted), or put credentials in titles or bodies.
Entries created by a run appear in `helmraiser report`.

Fetching has a 15-second timeout. Text is capped at 8000 characters, including the
`… brief truncated` marker when Helmraiser must cut at a line boundary. Missing `lb`
produces no Leeboard context or writing guidance. An installed but failing `lb` is
fail-soft: directives instead say `Leeboard is unavailable (<reason>): skip brief
and recall steps.` Successful empty output still enables writing guidance. Each active run instance caches
its first result across iterations, including empty or unavailable results; a resumed
instance fetches on its first directive write. Dry-run previews never fetch a brief,
because `lb brief` can move the session's Leeboard cursor.

### Leeboard entries in reports

For each listed landed, awaiting-approval or failed run, `helmraiser report` shows
its current Leeboard entries in a `### Leeboard entries` section next to the run's
verdict. Each item includes its id, kind, current status, scope and title; released
or superseded entries remain attributed to their authoring run. Titles are
single-lined and clipped to 200 characters in text output.

Reports query the CLI, not store files: one
`lb list --session <run id> --harness helmraiser --json` per included run,
sequentially, on every report. This costs about 80 ms per run, so a large
`--since 30d` window can add seconds. Each run shows at most 20 entries in Leeboard's
newest-first order, with a count of any remainder (`leeboard_more` in JSON).
`--json` includes a `leeboard_entries` list on every run, empty when none.

Lookup is fail-soft: missing `lb`, errors or invalid replies show no entries,
indistinguishable from a run that wrote none. After a missing executable or a
10-second timeout, remaining runs are not queried; other failures affect only
that run. No Leeboard section is added to `summary.md`.

### Leeboard access

The host-generated brief reaches the implementer through its directives; this delivery
does not change sandbox read permissions.

Setup, verify and evidence commands strip `LEEBOARD_HARNESS` and `LEEBOARD_SESSION`
(the worker's interactive identity) from the worker's environment. pi's allowlist
includes `LEEBOARD_HOME` when set (otherwise `lb` uses `HOME/.leeboard`).
pi sessions also receive `LEEBOARD_HARNESS=helmraiser` and
`LEEBOARD_SESSION=<run_id>` (scouts use their supplied scout ID), not the worker's
inherited Leeboard identity. Setup, verify and evidence do not receive this injected
identity.

Ordinary pi sessions also reopen the resolved `lb` install's nearest package root
(containing `package.json`) read-only when other-project filtering hides it. This
includes its `dist/`, `node_modules/` and other package files, not the rest of the
sibling project. Credential, configured and data-directory denials still win.

Ordinary pi sessions can write the whole existing effective store
(`LEEBOARD_HOME`, else `~/.leeboard`), including entry directories, `log.jsonl` and
session cursors. An existing store `.git` is denied writes to prevent planting hooks
for the owner's later unconfined commits. Helmraiser neither creates nor grants a
missing store. These additional store-write and install-read grants do not apply to
readonly (intake) sessions, setup, verify or evidence.

Whole-store writes and environment attribution are not a security boundary against
direct entry-file edits or deliberate `LEEBOARD_HARNESS` overrides. Explicit task/project
`env` overrides still win over the injected identity and inherited store location.

## Troubleshooting

- **Ledger schema version.** Schema version 13 adds `batch_jobs` and `batch_calls` to
  the ledger (`$HELMRAISER_DATA_DIR/helmraiser.db`). Versions 11 and 12 upgrade
  directly to 13 on an upgrade-enabled writable open while no run is `starting`,
  `running`, `verifying`, `reviewing` or `aborting`. One upgrader at a time holds the
  sibling `helmraiser.db.upgrade.lock` from before the backup through migration.
  Other would-be upgraders wait, then skip the backup if the ledger is already current.
  The backup is saved as `helmraiser.db.v11-<UTC time>.bak` or
  `helmraiser.db.v12-<UTC time>.bak`. `status`, `doctor` and `drafts list` never
  upgrade an existing ledger and can work at the older supported version.
  While the upgrade is pending (for example, `ledger upgrade to version 13 pending:
  N runs still running`), ordinary task and run operations still work. Version 11
  lacks both experiment and batch tables; version 12 still supports experiments but
  lacks batch tables. Versions other than 11, 12 and 13 are refused (`ledger … has
  schema version N; this Helmraiser expects version 13`).
- **Verify fails in the worktree but passes in your checkout.** A run's worktree
  (`<worktree_root>/<repo-name>-<hash>/worktree-<id>-<run>` by default) is a fresh checkout without
  `.venv`, and your editable install points at the primary `src`. Give the task or
  `project.toml` a `setup:` that builds a venv in the worktree, and call `.venv/bin/...`
  in verify.
- **Coverage threshold fails a verify step that runs a test subset.** `pyproject.toml`
  enforces `--cov-fail-under`, so run subsets with `--no-cov` (for example
  `pytest -q --no-cov tests/cli`).
- **The queue stopped with `paused`.** This is a global manual or timed queue pause;
  inspect `helmraiser status` and use `helmraiser queue resume` to clear it. Provider quota
  errors instead hold only that provider for 30 minutes. An implement-stage quota
  immediately escalates to an unheld fallback on another provider when available;
  otherwise the run fails with `quota: …`. A pool-selected task can still start during
  a reviewer hold, subject to its implement and mandatory plan providers. With the pool
  enabled, review waits on quota as `resuming` at `review`; the worker retries the same
  reviewer once the hold clears. Use `helmraiser status` to see the hold and
  `helmraiser queue resume` to clear it early.
- **`finalize_refused: …`.** Landing is a local `git merge --ff-only` in the primary
  checkout. It is refused when that checkout is dirty (outside `.helmraiser/`), detached,
  on another branch, or has moved since the run started. The run stays
  `awaiting_approval`. Clean up or reset, then `helmraiser approve <run>`. If only the
  base branch moved, `approve` automatically rebases the run branch onto it and merges;
  a conflicting rebase is aborted and refused. With `helmraiser rework <run> --rebase`,
  the worker integrates the local base and runs verify, evidence and review before the
  next `approve`. It calls the implementer only if integration or verify fails; adding
  `--note` uses the implementer from the start. Nothing is re-verified after the rebase
  in the automatic `approve` path.
- **Headless Chrome aborts in verify or evidence with `process_singleton_posix.cc …
  socket() failed: Operation not permitted`.** Google Chrome and Chromium, including
  `--headless=new`, create the profile's singleton Unix socket at start and abort when
  srt's seccomp filter refuses it; no flag turns that off. Use `chrome-headless-shell`
  (Chrome for Testing's headless build), which has no singleton and runs under the
  verify and evidence policy unchanged. Install it outside srt (its download host is not
  in `allowed_domains`), from `setup` or once by hand into a directory that is readable
  in srt, for example `~/.cache/puppeteer`. With puppeteer-core launch it with
  `executablePath` set to that binary, `headless: 'shell'`, `--no-sandbox` and a
  `userDataDir` under the worktree or `/tmp`. A page served on `127.0.0.1` from inside
  the step loads, over the DevTools WebSocket or `pipe: true`.
- **`skipped …: held by run …`.** Only one run per task at a time. `work` leaves the
  task queued and tries the next task; abort the holder or wait for it to finish.
- **`auth: …` or a pi version error.** Log in with pi for the profile's provider, or
  make sure `pi --version` (the `pi_bin` setting) prints a version.
- **`pi_contract: …` and `Queue paused: pi <version> broke the JSON usage contract`.**
  The installed pi stopped reporting readable usage on assistant messages. Cost accounting
  and the safety limit depend on those reports. In any stage (plan, implement, fallback,
  review fix, review), the run fails at once with no retry, next iteration or escalation.
  Its branch and worktree are kept and the usage recorded so far stays. The queue pauses
  for every project, so the worker starts nothing else. Check pi's changelog against `pi/adapter.py` and
  `pi/events.py`, fix Helmraiser, then run `helmraiser queue resume`. A `pi_contract`
  failure is not retryable: re-intake the task to queue a new run if needed. `intake` reports the same failure as
  `intake session failed (contract): …`.
- **`protocol` errors after a pi update.** pi's JSON output changed in some other way
  (for example no `agent_settled`). An implement session is retried once after 30 s,
  then counts as a failed iteration. Check pi's changelog against `pi/adapter.py` and
  `pi/events.py`.

## Development

```bash
make install-dev   # pip install -e ".[dev]"
ruff check src tests && black --check src tests && mypy src/helmraiser
python -m pytest -q -p no:cacheprovider      # coverage floor 70 %
```

The pre-commit hooks run black, `ruff --fix` and mypy. The test suite never runs a real
model. pi is replaced by `tests/mocks/fake_pi.py`, a scripted `pi` on `PATH`, or by
`tests/mocks/scripted_pi_adapter.py`. Do not use paid agents (Claude) in automated
pipelines; Helmraiser is pi-only. See [AGENTS.md](../AGENTS.md) and
[CONTRIBUTING.md](../CONTRIBUTING.md).

## Documentation

- [Execution model](architecture/execution-model.md): the governed loop, ledger vs project state, abort, run directory
- [GLOSSARY.md](../GLOSSARY.md): the words Helmraiser uses for its concepts
- [CURRENT_STATE.md](../CURRENT_STATE.md) and [TASKS.md](../TASKS.md): where things stand and what comes next
- [CHANGELOG.md](../CHANGELOG.md): release history

## License

MIT (see [LICENSE](../LICENSE)).
