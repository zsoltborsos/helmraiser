# Helmraiser — Current State
<!-- state-files: 1 -->
As of: 2027-01-01 (main @ f2d8c18)

What is built and true now. Planned work is in [TASKS.md](TASKS.md), bugs in
[docs/known-issues.md](docs/known-issues.md), and designs and measurements in
[docs/design/](docs/design/).

## Summary
Helmraiser is a governed, pi-only task runner. A task is checked at intake and queued; a
model implements it in its own sandboxed worktree; deterministic commands verify it; a
second model reviews it; and it is delivered (merge or pull request) under owner policy.
Working: the queue and worker, plan, scope and merge approvals, rework and retry, PR
delivery with `land` (series and moved-base integration), scouts that draft tasks, live A/B
experiments with blind picks, batch jobs of one-shot prompts, remote hosts for verify and
evidence, the review replay, an opt-in OpenCode Go implementer pool, manual subscription
holds, and the Omarchy bar widget.
Next: the improvement cycle (`docs/design/improvement-cycle.md`), switching on the
implementer pool (owner's decision), steering live runs, and the evaluation pack.
Main gaps: no live steering, experiment-pair edge cases (below), and the open bugs in the
known-issues file. The repository is public since 2026-11-24.

## Built

`helmraiser experiment start|stop|status` validates and freezes A/B definitions and reports pair counts; internal per-run arm application overrides models/thinking, skills and implement RPC, rejects merged implement/review model ID conflicts before sessions, records one `experiment_arm` event (with what the arm replaced), names an arm's implement model in that run's implement `routing` event, and survives continuation.

While an experiment is active, a queued task forks into a pair when a worker claims it (`loop/experiments.py` `fork_decision`): the claiming run X records run Y (`resuming` at stage `new`), the pair and Y's arm in one ledger transaction, Y runs the whole pipeline from X's base commit, both runs share one `max_runs_per_project` slot, and the task's status follows both runs.

Tasks with `experiment: false`, plan-approval-first tasks, excluded projects and tasks that already have a pair do not fork; at or above the quota brake (or without a codex weekly reading) a task runs unpaired on arm A.

A pair reaches a decision (`loop/pairs.py`, `cli/pick_commands.py`): `helmraiser pick <task> X|Y|tie` records the pick, rejects the other arm, delivers the picked one (or, with `--no-deliver`, leaves it awaiting merge approval for `rework` then `approve`; when its last review still names severe findings it refuses unless `--note` gives the reason or `--no-deliver` is set) and reveals the arms; an arm whose other arm failed is picked automatically (by failure) and left awaiting merge approval; `approve` and `land` refuse an arm of an unpicked pair, a paired run never lands by policy `auto`, `retry <task>` runs a failed pair again as the same pair, `abort` aborts both arms, the experiment ends at `end_pairs` decided pairs or at `end_at`, a dependent of a picked task is judged by the picked run, and `status` carries each paired run's label and `awaiting_pick_count`.

Until its pick a pair is blind (`loop/blinding.py`): `show`, `log`, `status`, `wait`, `report`, `compare` and `attach` hide which arm, models and skills a run used, `--reveal` on `show`, `log` and `attach` shows them and marks the pair unblinded (`pick` and `experiment report` say so), `wait <task>`, `show <task>` and `diff <task> X|Y` take the task as the unit, `pick-packet <task>` writes the judge's file without models, skills, arms, run IDs or paths (`loop/packet.py`), `rework` is refused on an arm of an unpicked pair, and `pick` reports a `delivery: pr` winner as a pull request opened.

The next step printed for a pair awaiting its pick puts a blind review of the chosen arm before `pick`, and `show --json` carries each run's last review (`review`: verdict and findings). With `paths`, the implement and plan directives leave plan/status files (`TASKS.md`, `CURRENT_STATE.md`, …) to the queueing session.

The ledger records `experiments` and `pairs` tables for live experiments, and batch-job tables (version 13), written by `helmraiser batch submit|pause|resume|cancel` (input snapshot under `<data dir>/batches/<job>/`, size and cost estimate from pi's models store, `stop_at` refusal) and executed by hand with `helmraiser batch run JOB` (`loop/batch_run.py`: one no-session pi call per item on the job's model, results appended to `results.jsonl`, usage in `batch_calls` counted by spend; Ctrl-C drains in-flight calls and pauses the job).

`batch run` paces itself: a 429 or overloaded call waits out its retry hint (else 60 s, up to 5 retries); a usage-limit error holds the provider and pauses the job (kind `quota`); `--max-calls`, `--max-cost` and the provider's `stop_at` (checked at most every 30 s, skipped with caps off or `--no-caps`) pause it (kinds `limit` and `usage`); ten consecutive errors fail it. Calls already in flight finish, so a limit can be passed by up to `concurrency` calls.

The unfiltered worker (`work --watch` / `--max-parallel`, no `--project`) starts queued jobs as `batch run JOB --json` children, one global slot each, in priority and queue order with tasks, under provider holds and `stop_at` caps (project Leeboard holds do not apply); a job refused with exit 5 is not restarted for 60 s.

It rereads subscription settings read-only each pass (skipping the pass if the config cannot be parsed), requeues `quota` pauses once the provider hold expires and `usage` pauses once usage is below `stop_at`, and pauses a claimed job whose child died (kind `system`). Restarted workers adopt batch children with their job ids.

`status` and `status.json` show jobs under `batches` (counts, `active` jobs with a `wait_reason` for queued ones, jobs ended in the last 24 h under `recent`), and `helmraiser wait <job>` waits on a job; a ledger read error at any point of `wait` gives the `{"error": …}` object and exit 2, never a traceback (attention ignores `quota` and `usage` pauses, which the worker resumes).

The bar widget shows running plus queued batch jobs as a `≣` count, marks a job paused for a reason other than quota or usage as urgent, and lists active jobs and those ended in the last 24 h in a read-only BATCH JOBS panel section.

A version 11, 12 or 13 ledger is backed up beside itself (`helmraiser.db.v<N>-<UTC time>.bak`) and upgraded directly to version 14 on the first upgrade-enabled writable open with no live run (`starting`, `running`, `verifying`, `reviewing`, `aborting`), and until then opens at its old version with `Ledger.upgrade_pending` saying why.

One process upgrades at a time under a file lock (`helmraiser.db.upgrade.lock`) taken before the backup, so other openers wait and then find the ledger already upgraded instead of copying it. `helmraiser status`, `doctor` and `drafts list` open with `upgrade=False` and never upgrade.

The pi adapter can run a call with `--no-session` and a replacement `--system-prompt` file (`PiRequest.no_session`, `system_prompt_replace`); `batch run` uses them.

`Ledger.close_run` writes a run's final or parked status and its task's status in one transaction; the runner's close, `approve`/`reject`/record-landed, abort and reconcile all use it.
`loop/transitions.py` `settle_run` settles every run in one order: ledger close, pending approval, project state and lock, a `run_end` event, pick by failure, summary restamp, `status.json`. Approve, reject and record-landed now emit `run_end`; abort, reconcile and record-landed record `active_minutes: 0`; abort releases a dead worker's lock; a pair abort signals the live arm before it writes status once. Takeover, reconcile and abort classify a lock holder with one rule, `storage/state.py` `lock_holder` (absent, alive or dead by PID and start token); abort checks the run's own lock.

The bar widget runs `drafts list --json` only on the first status with drafts, when the per-project draft counts change, or on a full refresh (timer, right click, `r`, panel open), not on every `status.json` write.

`loop/admission.py` owns the per-task admission rules (`decide`, `check`, `dispatch_task`, `Skip` kinds) and reads provider holds and usage at most once per pass; `work`, the worker, `status` and `next` read the queue through `admission.decide()`; status.json runs no `lb` itself: a running worker surveys every queued task in its scope for Leeboard holds once per pass and publishes them (`worker.active.json` `leeboard_holds`), which status.json shows as `held` rows of kind `leeboard` while that worker runs. The experiment quota brake (`fork_decision`) uses the same cached usage reading as admission's routing and caps, read only when the brake needs it.

`loop/intake.py` `prepare` and `queue` hold intake's logic (proposal, related-test augmentation, scope notes, acceptance check, save); the `intake` command parses options and prints. Check-only never opens the ledger.

`helmraiser stats --json` provides read-only window/project outcome, quality, failure, cost, latency, scout-funnel and weekly aggregates, with scout acceptance/scope fingerprints and cooldown scheduling errors isolated per project. Rejected arms of decided experiment pairs count as `pair_rejected`, not failures, and are left out of everything but cost. A `review` section gives rounds per run, first-review pass by project and review model, and review sessions and cost by trigger (first, feedback, rework, rebase, other); `cost.review_usd` names review spend and the weekly rows carry the review trend. Further sections count runs by coordinator reworks (with cost, and runs at or past the rethink tripwire), scope requests by stage and outcome, and remote-host batches, fallbacks, durations, peak busy slots and drop failures. The text output prints every section.

Two more scout lenses: `cleanup` drafts behaviour-preserving removals of unused code, each backed by repository-wide searches, and sends anything touching a public interface to an owner ruling; `housekeeping` drafts one fix for state files that disagree with the code. A task may edit plan and status files (`TASKS.md`, `CURRENT_STATE.md`, `STATUS.md`, `known-issues.md`) only when its `paths` names them literally; the implementer, planner and reviewer are told so.

**Idle scouts** (`routing.scout.idle`, off by default): the worker records each allowed focus project's HEAD and when it first saw it. Once a project has had no queued or non-terminal work and an unchanged HEAD for `idle_hours` (default 6), the worker starts one read-only scout for that HEAD, with the lens that has gone longest without a successful scout (`docs`, `tests`, `cleanup`, `housekeeping`), at most 3 drafts, at most `max_per_day` (6) across projects, and the per-lens cooldown still applying. A marker per idle scout, written before it starts, counts toward the caps and is cleared if the scout never recorded a row. Each project's first three idle scouts send a desktop notification. `status` prints an `Idle scout:` line per project and `status --json` carries `scouts.idle` and an `idle` flag on scout rows. While idle scouts are enabled the worker also counts, per project and UTC hour, the time a project was idle by that rule; `stats` has a `maintenance` section with idle hours available, idle scouts and their outcomes per project, and per lens the drafts' fate (queued, landed, dropped by class), first-review pass of the runs they became, and scout and run cost per landed draft. Enabled on 2026-12-18 as a trial on two projects.

After a run's second coordinator rework (a `rework` with feedback; a plain `--rebase` does not count), `wait`, `status`, `show`, the morning report, the run summary and the run's outcome line advise rethinking or rewriting the task instead of a third rework; `show`, `status`, `wait` and `work --json` carry `coordinator_reworks` and `rethink_task`. Nothing is blocked.

`helmraiser eval review|report` (`loop/eval_review.py`) replays past review stages from their stored prompts at the verified reviewed commit (withholding evidence files written after that review) under seven reviewer variants (baseline, no skills, curated skills, Spec plus Standards, both, and a review procedure on the single or Spec reviewer), optionally repeated (`--repeat`) or on another review model (`--review-model`), judges findings blind against labelled cases and reports recall (mean and spread across reps), severity, clean-case findings, reading effort and cost; nothing in the live loop changes. `helmraiser eval implement` (`loop/eval_implement.py`) queues a past experiment's tasks again in a separate eval data dir, each on a local `helmraiser-replay/<name>/<id>` branch at the base commit its pair started from, so a live experiment there compares implementation setups on known tasks.

Worker pi sessions (intake, scout, plan, implement including the fallback, and review) whose stage folder `~/.local/share/helmraiser/skills/<stage>/` exists run with `--no-skills`, the folder's skills and then the project's own (`pi/skills.py`); process isolation opens each passed skill directory and its symlink targets for reading. Without the folder pi's own skill discovery is unchanged. Helmraiser ships no worker skills.

Reports fetch run-authored Leeboard entries with one bulk CLI listing per nonempty report and parse task bases once per reported task.

Related-test detection requires the same language, restricts name matching to the nearest tracked package root, and matches full Python module paths or resolved JS/TS imports (including dotted stems, directory indexes, and ESM TypeScript extension substitution).

Sandbox placeholder cleanup removes untracked empty root mount points after sandboxed steps (including timeouts) and before automatic commits, preserving tracked and non-empty paths; shell and runner events retain successful removals even when later cleanup fails.

Intake's full-suite placement rule explicitly defers to project notes and otherwise requests one evidence run, not separate base and change runs.

Intake evidence criteria are limited to evidence artifacts, the diff and verify output, never the pull-request body or other inputs; scout candidates removing information from logs, errors or other output must say what remains.

Scout directives request exact `file:line` evidence entries with symbol names in `why`, self-consistent changes and checks, test-only mutation checks outside the worktree, and grouping findings that touch the same file. Intake prompts request variable-based base references, duration-appropriate timeouts, configured lint/type commands, and complete change coverage.

Scout verify hints accept strings or JSON-ready structured command objects, preserving multiline commands in draft hints; invalid candidates are isolated and listed under Rejected candidates.
Tasks carry an optional `risk` (`high` or `normal`) with a `risk_reason`; intake proposes it only when it also asks the model for an acceptance block. The opt-in implementer pool (`routing.implement.pool`, off by default) sends normal-risk tasks to a weighted choice of models on one subscription, paced over the month, with a control share on the configured implementer. High-risk and unassessed tasks never use it. With the pool enabled, a pool-selected task starts while only the reviewer's provider is held, and any run that reaches review under a hold on its reviewer's provider waits as `resuming` at stage `review` and continues on the same reviewer when the hold ends (`status` and `wait` show `parked`). `helmraiser report --models --by pool` groups runs by implement model, size, risk and control group, with active minutes and cost per landed run on each provider. The pool takes only tasks whose size is in `pool.sizes` (default `S`); an unsized task never uses it. `helmraiser caps hold <subscription>` holds a subscription by hand until a time (default: its next week reset), acting everywhere like a quota hold; it survives `queue resume` and ends at its time or on `caps release`. Scouts skip a held subscription or one without headroom and use `routing.scout.fallback` when set; a quota error during a scout holds its provider.
Scout drafts declare ordered, deduplicated paths and skip overlaps with accepted candidates or pending drafts; body-path advisories exclude Evidence lists and appended project notes.

Preflight hints respect each step’s actual sandbox mode: host permission failures remain ordinary failures, sandboxed permission failures retain their hints, and host loopback hints use non-sandbox wording.

Implement directives tell agents to commit and stop without `BLOCKED:` when verify commands fail only because of their own shell’s environment limits; Helmraiser runs verify afterward.

Scout draft preparation runs intake's acceptance check (`run_acceptance_check` in `loop/intake.py`, so the same expected-red rule: eligible files come from the draft's paths or its body), which preflights verify then evidence on the draft's base branch (`HEAD` without one), and re-proposes once on fail/sandbox checks using real diagnostics, retains the final proposal/preflight and a note naming first-attempt failures; standalone intake does not retry. Intake reads the scout's `## Verify hints`; the draft file it writes drops that section, so the body cannot contradict the verify and evidence intake wrote. Before each rewrite of a draft (and before the retry intake) preparation checks that the ledger task is still `draft` and the file is what it last wrote; if the owner dropped, queued or edited it meanwhile, preparation stops and adds a note to the scout draft and report. The retry feedback shows each failing step's output with project/task `env` values and service-provided variable values (six characters or more) replaced by `<redacted:NAME>` and URL passwords by `<redacted>` (`loop/redact.py`); implementer verify feedback is not redacted.

Intake prompts tell the model that project notes override general verify/evidence placement, budget and timeout guidance.

Intake shows a current budget only when the task explicitly sets a budget mapping; merged budgets remain explicit, while resolved defaults and budget serialization are unchanged.

Intake prompts request fast targeted verify checks, full-suite/coverage evidence without duplicate checks, optional task-size context, and proposed budgets of $3/60 minutes/3 iterations for S and $6/120 minutes/4 iterations for M; L or unknown sizes are sized to the work, and existing budgets are preserved.

Intake prompts list declared services and their sorted provided variable names without service configuration or values, and instruct steps to use those variables rather than start services.

Verify/evidence steps preserve `red_on_base` and optional nonempty `red_output`; intake/scout base acceptance requires literal captured-output matching for completed nonzero marked checks (legacy missing markers fail), preserving sandbox precedence and rejecting marked passes, timeouts and launch failures.
The tests scout lens looks for tests that prove nothing first, then duplicates, and proposes a missing test only for safety, privacy or loss of data. It lists fourteen kinds of weak test (cannot fail, tautological expected values, same- and cross-level duplicates, fan-out, false concurrency, change detectors, spy lists, implementation pinning, harness tests, incidental snapshots, false names, absence checks that cannot fail, coinciding fixture values), titles each candidate by kind (`False picture:`, `Duplicate:`, `Gap:`), strengthens existing tests in place, requires a named keeper for every deletion and a boundary mutation before folding a table, and requests per-test mutation checks marked `red_on_base`, without worktree edits, each in its own copy of the git-tracked files (symlinks kept, dependency directories linked in) after a passing unmutated baseline (load errors, empty runs and unrelated throws are errors, not kills), with, for gaps only, an evidence-only whole-suite run of the same mutation that reruns any other failing test once, alone, on the mutant and unmutated copies and counts it only when it fails on the mutant alone, plus changed-test verification and full-suite/coverage evidence.
The guardrails scout lens finds unenforced project-stated rules and ineffective guards, requesting outside-worktree violation probes marked `red_on_base`.
Since 2026-12-19 every scout is told to propose only defects normal use reaches, confirmed against the code and sized by the fix, and may return no candidates; intake asks for behaviour-level verify and criteria, evidence only where verify cannot show it, and `risk` by what the change edits (KI-23).
After a successful scout of any lens, every lens of that project waits `routing.scout.min_gap_hours` (default 1) before scouting again, even when HEAD moves; a lens whose HEAD is unchanged also waits its own `cooldown_hours`. Lenses due together run in order of their own latest success, oldest first, and a lens with `routing.scout.max_pending_per_lens` (default 2) pending drafts does not start. Requested scouts keep bypassing the timing gate; `--force` bypasses all of these.
`worker start` discards a stop request left by a worker that has already exited, so a repeated `worker stop` no longer stops the next worker; `stop` checks for a live worker and writes its request under the same start lock.
After a review fix fails verify and its round is rolled back, the PR body, `show` verify hints, the pair view and `pick-packet` report the restored commit's verify results; the failed attempt stays in the run history.
`helmraiser drafts report <task> --reason` moves a draft to the `reported` status, which leaves pending-draft lists, counts and the pending cap but still blocks duplicate scout candidates; `drafts promote` returns it to `draft`, `drafts list --reported` lists them, and intake refuses a reported task (step 1 of docs/design/improvement-cycle.md).
`drafts list`, `drafts promote` and `intake` show which files a scout draft cites or declares have changed since its scout's commit (`stale_files` in JSON; intake adds a note and still proceeds).
The ledger is at schema version 14 (`triage_sessions`, `triage_decisions`). With `routing.scout.triage` on, a read-only review-model session after each successful scout judges its drafts `queue`, `report` or `drop` with a reason. Only automatic queueing acts on the decisions, and they are not shown in draft listings or scout reports so owner decisions stay independent. It is skipped while the review provider is held or at its `stop_at`. `helmraiser drafts triage <scout>` re-runs it and prints only counts.
`helmraiser stats` reports, per project, how often triage agreed with the owner's later decision (rate, confusion table, `queue` on drafts dropped as `wrong`, and each disagreement with both reasons); this completes step 3 of docs/design/improvement-cycle.md.
Automatic queueing (`loop/scout_auto.py`, `routing.scout.auto_queue`) is off until a project is listed. After triage it queues a scout draft only when it is a size S, normal-risk repair of a test that proves nothing, changes test files only, and its own check fails on the current base as declared; documents have their own switch, also off. Per project, one automatic task may be unfinished at a time. Over a rolling seven days, 5 queued tasks, $15 of run cost for those tasks, or 2 bad runs stop new automatic queueing (defaults); the cost is checked before queueing and does not cap a run already queued, which is bounded by its time, its iterations and the cost safety limit. The runs wait for merge approval; one that asks for more paths fails instead of waiting, and counts as a bad run. Progress reports label automatic work `auto`, with its own counts and cost, name the tests a landed run proved, and list each draft that waits for its turn or is left for a person, with the reason (`auto-queue.json` beside the scout report).
`helmraiser drafts auto-queue <repo>` considers a project's waiting drafts again under the same rules and queues at most one. The watching worker runs it in a spare slot, one project at a time and at most every 10 minutes per project, when a project has a waiting draft of an enabled kind and no gate holds it; the project's own runs go on beside it. A test draft whose files changed since its scout is proved again on the current base; a document draft is refused. A draft whose proof showed that the test already catches the fault is not checked again until the draft or its files change, and one whose check failed in another way waits 24 hours. One pass per project runs at a time.
Triage judges drafts against the Direction section of the project's notes when there is one, may queue a fix to a test that proves nothing although the product works today, and reports a missing test unless it protects safety, privacy or loss of data; these rules override the pattern in recent owner decisions.
The triage rubric requires naming who hits a problem in ordinary use today before `queue`; a draft the owner queued that triage reported because it is larger than `S` or high-risk counts as `gate_held`, outside the agreement rate.

Reported drafts end: the watching worker's hourly sweep and `helmraiser drafts close-reported [--project] [--dry-run] [--json]` drop drafts still reported after `routing.scout.reported_close_days` (default 30) as `unwanted`, marked `closed_by: helmraiser`; triage agreement still counts them as the owner's `report`, and a later owner drop clears the mark.

Dead scouts end: each scout holds `runs/<scout-id>/scout.lock` until its result is recorded, and the watching worker's hourly sweep closes a scout still marked running as failed once that lock is free, keeping the drafts it wrote (`loop/scout_recovery.py`). Records without a lock file are closed after 24 hours.

Progress report: `helmraiser progress <repo> [--since 24h|7d|30d] [--json|--html]` (`loop/progress.py`, `loop/progress_html.py`) lists a project's landed runs (why, cost, review rounds, PR, diff size) and in-flight runs labelled auto, scout or manual, scout drafts proposed, reported (with a promote command) and dropped, commits on the checkout that came from no landed run, tasks added or removed in `TASKS.md`, known issues opened or changed status (headings of two to four hashes, as the state-files format allows), and run spend by source. Line counts come from each run's reviewed commit and branch commits are matched to runs by patch-id, so a run landed after its base moved counts only its own work; drafts closed automatically are counted apart from owner drops. It also shows all-time triage agreement as totals only. `--html` prints a self-contained page. Without `--write` it is read-only.

Progress pages: the watching worker writes each active project's page for the previous UTC day, and for the previous ISO week with a per-day trend table, under `<data dir>/reports/<repo>-<hash>/`, at most one pass per UTC day per worker process; `helmraiser progress --write [<repo>] [--json]` runs the same pass by hand (`loop/progress_write.py`). Existing pages are kept and there is no backfill: a daily page that fails is not retried by that worker the same day and is not written later. A window where nothing landed and no draft, issue, task or other commit moved gets no page and is listed as `quiet`. The pass refuses report directories that are not mode 0700. After the project pages, the pass (and `--write` without a repository) writes one overview of all active projects: `reports/overview-<date>.html`, copied to `reports/index.html` (`loop/progress_overview.py`, shared look in `loop/progress_style.py`). A project whose Git data cannot be read keeps its ledger alerts there and is named as not fully checked.

Architecture map: `helmraiser architecture <repo> [--json|--html|--check]` (`loop/architecture.py`, `loop/architecture_html.py`) draws the main parts of a Python, TypeScript or JavaScript project from the tracked `docs/architecture/map.toml` and counts files, imports between parts and the week's landed runs per part from one commit. The daily pass refreshes `architecture.html` beside the project's pages, which link to it; a project without the map file has none. TypeScript and JavaScript imports are found by a scanner of our own (`loop/script_imports.py`) and resolved to committed files, including `paths` aliases from `tsconfig*.json`; their test and declaration files are left out. New dependencies are read from the `pyproject.toml` (Poetry's tables included) and `package.json` files in the root and in subfolders that hold mapped code; `requirements.txt` is not read. This repository's suite fails when a source file is not placed on its map. Under each landed run, the progress pages and `helmraiser progress` name added and removed connections between parts, new dependencies, and added and removed source files (`loop/structure_change.py`), read from the run's own commits with its last map; runs from before the map, and projects without one, show nothing. Ledger schema versions are not covered. `helmraiser structure-note <run>` (`loop/structure_note.py`, `loop/structure_note_html.py`) explains one merged run that changed the structure (connections, dependencies or source files): one tool-free `pi` call on the review model returns a short text and before/after pictures as data, which Helmraiser checks, stores as a `structure_note` run event and draws on the project pages; the overview and the text report show the words only. `structure-note --pending` writes the missing notes for the last 8 days, one pass at a time, at most 10 calls, with one retry of a failed note; a rework makes older notes stale. Before the day's progress pages the watching worker runs that pass itself as a background child that takes no run slot; it publishes when the pass ends or after 20 minutes, for the date and projects the hourly sweep selected, and terminates the pass on stop, SIGTERM or restart.

Review evidence: a readable copy (wrapped long lines, or a JUnit summary too large to inline) is written to a new private directory beside the evidence directory for each review, so a later review round never lists an earlier round's copies as evidence.

Test guardrails: `scripts/assertion-counts.sh` compares a renamed test file with its old path at the base, and the suite's PATH guard makes any unscripted `pi` subprocess exit 97 unless the test uses `fake_pi`.
A scout candidate that fails task validation (for example a protected path) is listed under rejected candidates with its reason; the scout still saves its valid candidates.
A scout stopped by SIGTERM or Ctrl-C (`helmraiser scout`, also when the worker started it) ends `failed` with an `interrupted` diagnostic, keeps the drafts it recorded, removes its throwaway worktree and restores the caller's signal handler. A pi session unwound by cancellation or an interrupt stops its child process group (`runner/engine.py`).

- Scout drafts omit delivery and inherit the project default (fallback: merge); intake prompts show effective setup, environment variable names only, explicit-tool-path guidance, and a documentation-only stale-text check exception.

- Scout stats count draft rows even before scout completion and report running scouts alongside succeeded and failed counts.
- Draft drops accept an optional class (wrong, unwanted, duplicate, unusable), stored with the reason, shown in CLI/JSON output, passed to later scouts, and counted by class (including unclassified) in stats.
- Scout lenses have CLI/JSON settings with ledger overrides, per-project/lens automatic cadence, and scout-only draft listings by default (`--all` includes manual drafts).

## What Helmraiser is

Helmraiser is a governed, pi-only loop for unattended, eval-backed tasks:
`add → intake → queue → work → approve | reject | rework`. Deterministic `verify`
commands decide done; failures return to the same implementer session, with bounded
iterations and escalation to a fallback model. Evidence and an independent,
read-only advisory review precede policy-controlled delivery. The central ledger
(`~/.helmraiser/helmraiser.db`) records the run state, usage and outcomes.
Independent review receives all approved/declined scope decisions, their paths and owner notes, oldest first.
`approve` (including `--decline`), `reject`, `rework` and `record-landed` accept `--note -` to read a non-empty note from stdin, removing one trailing newline.
`approve --decline` refuses (exit 2) when the re-read task file already lists a requested path, and names the `approve --paths` command that takes it instead.
A `delivery: pr` run is Landed once its PR is opened, so `land` records each attempt on such a run as a `land` event (merged, or failed or blocked with the step and error), and `show` reports the last one since the latest rework as `last_land`; an attempt refused before approval records nothing. `show` reads only the ledger: a PR merged on GitHub outside `land` still shows the last attempt.
When the fetched `origin/<base>` is not an ancestor of the PR head (also for a reworked run whose PR is still open, which plain `approve` refuses), `land` integrates it (`loop/landing.py` `integrate`): with no file changed on both sides since their merge base (submodule pointers included) and a clean `git merge-tree --write-tree`, it builds a merge commit with Git plumbing (first parent the PR head), non-force pushes it to the PR branch, updates the local branch, records an `integrate` step, sets the run's `head_commit` and `base_commit` and appends a `rebased` event (`by: land`); CI then runs on the merge and it lands with no new review. It integrates before the first CI wait and again if the base moves during CI, at most 3 times per `land`; overlap, a conflict or a checked-out PR branch fails at `integrate` with the `rework --rebase` hint. Reopening the PR for rework keeps a recorded base newer than the local base (`restore_pr` `recorded_base`).
`land A B C` (`cli/land_commands.py` `_land_series`) checks every run is eligible, distinct and shares a project and base, then lands them in order and stops at the first that does not merge. In a series, approval also refuses a run that changed a file the base changed (`GuardedApprovalWorktree`), where a single `land` of a run without a PR rebases it. It never reworks; rerunning the command skips merged PRs. A hand-edited invalid `worktree_root` in the global config can still end a series with a traceback instead of its summary.
The review directive ends by asking what the base did wherever the diff moves, replaces or removes
code, and each finding carries the reviewer's unchecked `origin` mark, `regression` or `pre-existing`
([replay](docs/design/review-replay.md)).
Both review prompts carry one severity rule (`REVIEW_SEVERITY_RULE`): severe means a stated requirement is missed or normal use reaches the defect; a case needing a hand-edited or corrupted local file, or deliberate misuse, is minor, and minor findings alone give `pass`. A parsed review gets a bounded in-run fix round (sending all its findings) only when a finding is severe, the verdict is `uncertain` or forced, or an evidence check is unmet; otherwise its minor findings are left for the approver, except that a pool-selected run sends minor-only findings to a distinct fallback in its first fix round (`routing.implement.pool.fix_minor`, on by default). With declared paths, the reviewer is told plan/status files are the queueing session's. Review-driven fallback escalation remains severe-only.
A fix round that is discarded keeps its work under a local ref (`loop/discarded_fixes.py`), shown by
`show`, `wait --json` and the run summary; `clean` and the worker's sweep delete the refs of ended runs
after `cleanup.failed_after_days`. The refs leave out submodule contents, ignored files and edits
outside a sparse checkout.
For tests a diff adds or changes, that rule makes a finding severe in two cases only: the test would still pass with the whole behaviour it names removed, or the diff drops or loosens a check and nothing left catches what it caught. The reviewer must name the test and the break; a test that misses a case is minor. In a replay on 2026-12-28 it raised no test finding on 15 changes that were fine to merge and caught a removed protection in three tries of three; no replayed case covers a new test that proves nothing. The implement directive asks that new tests fail when their named behaviour breaks and that existing tests are extended first.
`parse_verdict` takes the last `json` block as the verdict, with or without its closing fence; a cut-off block does not parse, so the review is `uncertain` even when an earlier block was whole.
Live implement effort stays `:high` (owner, 2026-12-29; [experiments](docs/design/experiments.md)).

Rework resumes the same worktree with feedback and additional bounded allowances,
then verifies and reviews again. `rework --rebase` with a note lets the implementer resolve a
moved base before those gates. `rework --rebase` alone is mechanical: the worker rebases
(merges the base for a published PR), verifies and reviews with no implement session, and on
a conflict, uncommitted files or a failed verify records `rebase_mechanical_fallback` and
hands the run to the implementer. See [the execution model](docs/architecture/execution-model.md).
Open PR-delivered runs can be reworked and approved back onto the same PR, with serialized per-run reopening, history-preserving base merges and dependent holds.

A fresh install has no models and refuses model work until the required roles are configured.
`intake --check` preflights verify/evidence on the task's local `base:` branch (committed HEAD without one) without ledger writes; `--check --yes` queues only after green/expected-red results. A passing check is kept for 24 h under `<data dir>/intake-checks/` (results only, no step output), keyed by the base commit, steps, project defaults with their env expanded, and the running Helmraiser code tree; a later `--check` with the same inputs reuses it and says so, and `--recheck` runs it again.
`status` and `drafts list` load no runner, supervisor or scout execution code, and of the eval code only the small replay-queueing module (under 1 ms): `helmraiser.loop` exports its runner names lazily, the scout state they read lives in `loop/scout_state.py`, and `tests/test_cli_imports.py` guards both commands (CLI import about 135 ms, from about 530 ms).
`status.json` is rewritten only when its content changes (ignoring `updated_at` and the routing headroom's time-paced `elapsed` and `headroom`), so the widget's file watch and FunkyOctopus's mtime cache wake only on real changes; `add`, `intake`, `queue remove|pause|resume`, scope and plan approvals, `rework`, `retry` and `caps on|off|reset` publish it, as run settlement already did. Tests run with their own `XDG_RUNTIME_DIR`.
Intake adds an advisory note (`notes` in `--json`) when `budget.max_cost_usd` is at least $20, suggesting smaller tasks linked with `depends_on`.
New `intake --yes` queueing adds detected related tests to `paths:`: all up to 20; above that, the 20 most relevant (direct importers first) with a note naming how many were left out. Check-only previews the same selection, and recorded additions are marked as permitted test scope.
A project can declare `[[co_change]]` rules in `.helmraiser/project.toml` (files that change
together, such as a workflow and the test that pins its hash): intake adds each triggered
rule's companions to `paths:` the same way, or only notes them for a `warn` rule. Rules
trigger on the owner's declared paths only, never on paths intake added. Since 2026-12-19 three
projects declare rules (seven in all, six of them `warn`), chosen from the scope-request
history; replayed against it, they cover about a quarter of past scope requests.

`intake` refuses to queue (or save a draft) when the task file changed or disappeared since
it read it, for example while waiting for a preflight check, and leaves the file and task row
untouched; a refused queue's rollback no longer overwrites a file changed meanwhile.

A project can also declare `[[verify]]` steps in `.helmraiser/project.toml` (`name`, `run`,
`timeout`; always sandboxed). Every task's run, `intake --check` and implement prompt use them after
the task's own steps; a task step with the same name replaces the project step. They count in
the acceptance cache key, never reach a saved task file, and `show` lists each run's
`verify_steps` with their source. Tests that keep CLI start-up light carry the
`import_weight` pytest marker. The rules that reviews enforce on this codebase are in
[docs/invariants.md](docs/invariants.md).

`approve`, `land` and `pick` refuse to deliver a run whose last review names a severe finding
unless `--note` gives the reason (`pick --no-deliver` is unaffected); the note is stored with the
approval, `show` reports `approved_over_severe`, and `stats` counts approvals over severe
findings with and without a note, including those made before this rule (24 in the 30 days to
2026-12-18, 18 without a note).

`helmraiser probe <run>` (`cli/probe_commands.py`, `loop/probe.py`) runs the same commands on a run's
recorded base and head through two preflight checks and labels each `passes`, `regression`,
`fixed`, `fails_on_both` or `unknown`; `--file` puts a test file on both sides.

Preflight checks (`preflight`, `intake --check`, scout preparation, `probe`) take a per-project lock and
then a machine-wide cap, `max_preflight_checks` (default 2); the worker counts each running
check as one slot. A waiting check prints who it waits for (project, task, start time), also in
`--json`, and `--no-wait` exits 4 with that notice instead of waiting.

The remote host keeps 4 slots (decided 2026-12-19). In the 7 days before, it ran 414 batches
and was busy 17 of 168 hours: one batch at a time for 15.3 h, two for 1.6 h, three for 0.2 h,
never four, with no fallback for want of a slot. The slot count does not limit its use; the
amount of work sent to it does. Revisit if timing-sensitive tests start failing only on the
host (KI-11).

Scouts start when their subscription has pacing headroom or, with `routing.scout.max_used`
set, while every reported window is used below that share. Before this, steady use at pace
held every scout back from 2026-11-30 to 2026-12-19; the owner's config sets 0.85.

A `findings` scout lens follows up review findings on landed work: it is given up to 40
findings from runs landed in the last 14 days (newest run first, severe first within each
run, with any approval note; a PR run counts only once its last land merged) and
drafts only those still open in the code and not recorded elsewhere. It is off by default;
the owner's config runs it as an idle-maintenance lens. Running it on OpenCode Go with a
Codex fallback is configuration (`routing.scout.model` and `fallback`), not code.

**Remote hosts** (landed 2026-12-13; see `docs/reference.md` "Remote hosts"): a project opted in
with `helmraiser host enable` sends each verify batch and the evidence batch of a
governed run to the first registered host with a free slot, over SSH (`helmraiser host-exec` on
the host, same Helmraiser commit). Results, evidence and logs come back; any host problem runs the
batch locally with a `host_fallback` event; `show` lists where each batch ran. A project can opt in per stage: `remote_projects` takes a list of hosts (both stages) or `{"verify": [...], "evidence": [...]}`, set with `host enable|disable --stage verify|evidence|both`; `host list` shows a project that uses one stage with that stage in brackets. A host drop that
git refuses is unlocked and force-removed, its git error is kept in `host_drop_failed`, and after
five refused prunes the run is recorded once as `host_drop_abandoned` and skipped.
`intake --check`, `preflight` and scout preparation run their steps on the project's verify host
too, with the same local fallback; `--json` reports where they ran (`host`), and a passing
`--check` is reused only for the same hosts, endpoints and synced extra refs. A check that fell
back to local for a host problem is not cached. Mechanical-rebase verify (`rework --rebase`) uses the host too.

Without `lb` on PATH, Leeboard is treated as not in use: runs and landing proceed silently, directives and reports omit its context, and doctor labels it optional.

## Public-release documentation

The README is the introduction and disposable-repository first-run guide; detailed
CLI/configuration behavior lives in `docs/reference.md`. The slug CLI example uses
process isolation, owner approval and prewritten behavioral tests. Its acceptance
was exercised under real srt: missing target → expected red, temporary reference
implementation → green, incorrect output → rejected, without model calls or queue writes.
Model-selection guidance distinguishes configuration from historical personal trials.
The README opens with the ZB Code Shipyard brand-kit lockup and lines; marks, lockups and
the social preview image are in `docs/brand/`.
The repository is public since 2026-11-24, with GitHub private vulnerability reporting
enabled for the route in `SECURITY.md`. The remaining release item is in `TASKS.md`.
`log --follow` help and reference document stopping at terminal runs or approval waits (plan, scope or merge), and restarting following after resumption.

## Known gaps

- **Manual provider hold.** An unknown subscription name containing Rich markup (such as `[/]`) can raise a markup error instead of exiting 2 with the configured names.
- **Test output reaches the models as written.** The output of verify and evidence steps goes to the
  coding and review models without redaction. Decided on 2026-12-29 to leave it so: a search of about
  8,500 recorded results and prompts and 6,000 evidence files, by common credential formats, found
  only test values, placeholders and local addresses, and redaction could hide what a fix needs. Look
  at it again if a project gives its tests a real credential or a remote database.
- **Remote hosts.**
  - Per-run lock files under `<data dir>/hosts/<name>/` are never removed.
  - Two data dirs can share a host root, but each keeps its own slot locks, so together they can exceed the host's slots.
  - A connection dropped mid-batch is reported as `unreachable: SSH exit 255`, the same as a host that cannot be reached.
  - A host's tools can differ from the local machine's: another Git version, or uutils coreutils, whose `mkdir` can report success to both of two racing calls (so `mkdir` is no lock there). Steps whose results depend on tool versions can pass locally and fail on the host.
- **Pool report.** A hand-written task `size` is printed as is in the `--by pool` markdown table, so a `|` or newline in it breaks the table (JSON is unaffected).
- **Review wait for quota (pool enabled).** A resumed run re-resolves the review profile, and only pool selection checks that the reviewer differs from the implementer: if the review profile is changed to a pool model between a plan approval and the review, a pool run can be reviewed by its own implementer. A run that waits at review and later succeeds records two review `stage_start` events for one review prompt, which the review replay tooling (`eval_review`) counts as two launches. If the hand-back to `resuming` is refused (the run's status changed meanwhile), `work` still reports a `resuming` outcome although nothing was recorded. A missing evidence result sends the resumed run to verify without saving that stage, unlike a changed worktree. A waiting run holds its project slot (default `max_runs_per_project: 1`).
- **Implementer pool.** If `retry --implement` uses a pool run's last iteration, the fallback's old session is archived although its review fix never starts, so a later rework starts that session fresh.
- **Experiment pairs.**
  - Blinding covers what the commands print. Not hidden: the subscription `usage` fractions of `status` and `caps` (sums over all runs, which gate caps and routing), and a run's own files (`events.jsonl`, the pi sessions, its worktree and branch).
  - `report` lists an arm of an unpicked pair as any awaiting run, with `approve` and `rework` hints that are refused for it.
  - `pick-packet` leaves the brief and the content of the diffs as written: a model name or an absolute path in the task's own text or code stays.
  - A pair that stays undecided (both arms failed and its experiment ended) keeps its runs blinded; `--reveal` shows them.
  - An arm rejected by hand at its merge approval leaves the pair unpicked: pick the other arm, or reject both and `retry <task>`.
  - A failed pair that is retried after its experiment ended (or above the quota brake) runs once, unpaired, and the pair stays undecided.
  - A tie's delivered arm is not stored on the pair: it is the arm that `pick` did not reject.
  - The spend projection counts one budget for a pair, although each arm has the task's full budget.
  - The second run of a pair starts through the resumable-run path, which does not run the skip checks (`_task_skip`: models, provider quota holds, caps, Leeboard holds) again. Before the first run's claim, the models and provider holds were checked for both arms, caps and Leeboard holds once for the task.
  - `work --max N` counts each arm as a run.
  - `work --dry-run` shows a queued task without an arm.
  - A claim refused with `experiment_changed` (the experiment ended between the fork decision and the claim) skips the task for that `work` invocation; under the supervisor its project then waits out the no-run backoff.
  - A dependent task (`depends_on`) of an unpicked pair's task looks at the latest of its two runs.
- **The 11→12 ledger upgrade counts runs, not processes.** A running scout, a `work --once` child that has not yet recorded its run, or a worker that has not yet restarted onto the new code can still be on version 11 code when the upgrade happens; such a process fails the next time it opens the ledger.
- **A run's own ledger writes have no retry.** The worker survives a ledger locked past
  the 30-second busy timeout, but a run child does not: an event or status write that
  times out fails the run, or ends its process before it records the failure. The
  worker's next reconcile then marks the run failed (`orphaned`), and `retry` refuses it.
- **A leftover task lock can outlive its worker.** A worker that dies while closing a run
  (a disk error, a power loss) can leave the topic's lock in the project's `state.db`. The
  next run or resume of the topic frees it when its holder is dead and its run is terminal
  or idle in the ledger. The holder is identified by PID and process start time
  (`locks.process_start_token`), as it is for reconcile and abort; a lock recorded without
  a start time (by older code) is judged by PID alone.
- **Failed reopened PR runs.** A reopened run that fails (including setup failure) cannot be retried, reworked or landed while its PR stays open; recovery is a hand commit on the PR branch or closing the PR.
- **Git maintenance needs idle time.** A project that always has a live run never
  receives sweep maintenance. External Git commands in a repository without
  `maintenance.auto=false` can still pack refs under a live session.
- **A recorded landing's dirty worktree stays.** `helmraiser record-landed` removes the
  run's worktree only when it is clean. The cleanup sweep looks only at failed and
  aborted runs, so a dirty one is kept until the owner removes it by hand.
- **Downstream draft display.** Consumers other than the Omarchy widget do not yet
  show or manage scout drafts.
- **No live steering.** Implement sessions can run over `pi --mode rpc` when
  `pi_rpc_implement` is on (default off; one real run, 2026-10-26). Helmraiser sends no
  steer or follow-up commands, and there is no in-run approval dialog.

## Watch out for

- **Run references.** `helmraiser show` accepts a run ID, unique run prefix, or short/full
  task ID; task references select the latest run, including queued tasks' historical runs.
  Human `show` leads with the PR URL when available; PR approval ends with the bare
  URL, so `helmraiser approve … | tail -1` returns it. The status payload's count keys are
  `queued_count`, `awaiting_count` and `failed_24h_count`.

- **Live subscription usage.** No subscriptions are enabled by default. Known
  templates fill explicitly named blocks only; existing named subscriptions retain
  their settings. OpenCode Go and Codex share Omarchy record reading, refreshing
  through their collectors after 15 minutes or when `limitsStale` is true.
  Stale records remain usable if collection fails; OpenCode Go falls back to its usage
  API without usable record windows.

- **Implement-session Git writes are limited.** In the primary `.git`, sessions can
  write only their own branch's ref directory (plus objects and their worktree's
  admin directory); `git stash` fails there. So do Git steps that must delete a ref and
  take `packed-refs.lock`, such as dropping a commit during `rework --rebase`
  (`rebase --skip`). The implementer reports `BLOCKED:`. Drop the commit on the host in
  the run worktree. Helmraiser still records the old base, and verify's path-scope check
  then counts the base's own commits as the run's changes. Use
  `helmraiser retry <run> --adopt-base` to record the new base and retry.

- **A sandboxed run cannot write some names, and `add` and `intake` refuse a `paths:` entry that names one.** srt write-protects `.gitconfig`, `.gitmodules`, the shell rc files, `.ripgreprc`, `.mcp.json`, `.vscode`, `.idea`, `.claude/commands`, `.claude/agents` and `.git` in the worktree (`SRT_PROTECTED` in `task/paths.py`); make those edits outside Helmraiser. An `EROFS` on `packed-refs.lock` during a commit is harmless.

- **Failed/aborted worktrees have limited retention.** Clean trees are removed after
  seven days or once superseded by a later landed run, by `helmraiser clean` or the
  hourly watch-worker sweep. Retry requires the worktree to remain; branches stay.

- **Pause the global queue while a production tunnel is open.** Use `helmraiser queue
  pause` to stop new runs and scouts, then `helmraiser queue resume` when safe. Do not
  bypass that pause with manual `scout --force`.

- **Handbacks need a worker serving the project.** Plan approval, scope approval,
  rework and retry hand work back rather than running it inline. Check worker scope
  and exclusions; without a suitable worker, use `helmraiser work --project <repo>`.

- **Parallel limits.** The global default is `max_parallel_runs = 2`; the project
  default is `max_runs_per_project = 1`. Higher project limits require disjoint
  declared `paths:` and dependency independence. Approval waits and resumptions
  consume capacity. Keep independently launched work loops' project scopes disjoint.
  Running-worker status takes its parallel limit from the matching active payload,
  including after self-restart, and otherwise retains the recorded value.

- **Workers use committed snapshots.** Uncommitted edits never reach run children.
  On code changes the worker restarts immediately and adopts existing children;
  those children retain their original snapshots across the restart.

- **Widget reloads.** Use `omarchy restart shell` when QML edits are not picked up.
  Disabling and re-enabling can reset `helmraiserBin`; restore it with
  `omarchy bar set zsolt.helmraiser helmraiserBin <repo>/.venv/bin/helmraiser` if needed.

- **External worktrees.** Defaults live outside the repository under
  `$HELMRAISER_DATA_DIR/worktrees/<repo-name>-<path-hash>`. Nested overrides can upset
  scanners or a project whose tests reject a nested `.git`.

- **pnpm's store must share the worktree's filesystem.** Configure `worktree_root`
  or project `worktree_dir` accordingly, and put a store such as `/data/.pnpm-store`
  in `[defaults.env]` and `[setup].write`. `helmraiser doctor` warns when the store is on
  another filesystem than the worktrees, is missing from `[setup].write` for sandboxed
  setup, or is not named while setup runs pnpm.

- **`BLOCKED:` normally fails the run, keeping its branch and worktree until cleanup.** Fix a
  bad verify/evidence block and use `helmraiser retry <run>` to re-verify and review
  without implementation. If code needs more work, fix the environment and use
  `helmraiser retry <run> --implement`: iteration and active-time allowances refresh,
  and the cost safety limit starts again. With no commits and a clean
  worktree, either retry form restarts the run's work, keeping its history: setup only
  when needed, plan only when needed, then implementation and the normal gates.
  Commitless `setup:` and `services:` failures can also be retried, even with setup
  debris; a `services:` failure with commits resumes at verify. Re-intake starts from
  scratch.
  Exception: a clean new commit in a run with declared services can proceed to
  verify despite `BLOCKED:`, since only verify/evidence can access those services.

- **`budget.max_cost_usd` is an estimate; only a high safety limit stops a run for cost.** The
  global `run_cost_ceiling_usd` (default $50) counts from the run's start or its latest retry or
  rework, not from a plan or scope approval. Going over it fails the run with `budget:cost`, keeps
  the work, and `retry` continues it with the task file unchanged. A running session keeps the
  limit it started with if the setting is edited. Each run records its first estimate, task size
  and who wrote the task; `stats` compares estimates with the cost of landed runs, and progress
  reports show both. Runs started before 2026-12-29 have no recorded estimate.

- **After a `budget:*` failure, time and iterations stay cumulative.**
  Raise them in the task file first: `max_iterations: 12` means 12 in all. Later retries and
  approvals of that run keep counting from its start. `budget:iterations` often fires
  below `max_iterations`, because a rework has its own two-iteration allowance:
  `helmraiser log` shows `limit_source`.

- **Node projects.** A project with git hooks may need `HUSKY=0 npm ci` in setup and
  `HUSKY=0` in env. Put the required Node and package-manager binaries on `PATH` via
  `[defaults.env]`. Tests resolving built package output need a setup build.

- **Worktree-local tools.** Fresh worktrees have no `.venv`; the primary editable
  install points at the primary `src`. Build a venv in setup and use explicit
  `.venv/bin/...` commands so verify tests the worktree, not the primary checkout.

- **Pytest subsets need `--no-cov`.** Otherwise the full-suite coverage floor can
  fail a valid subset.

- **A host account needs the folders that tools expect in the home directory.** A sandboxed check
  cannot create them there. On one host, Wrangler's tests failed until
  `~/.config/.wrangler/registry` existed; `helmraiser host check` does not look for this. Run a
  project's full checks on a host, and compare the test counts, before `host enable`.
- **A remote host has only the refs it is given.** Batches push the run's head and base, plus the
  local refs matching `[remote] refs` in `project.toml` (under `refs/remotes/` or `refs/tags/`),
  pruned when they go. A check that needs any other ref fails there and passes locally.
- **Local landing needs a suitable primary checkout.** Dirty, detached or
  wrong-branch checkouts block finalize. A moved base may require approval's
  automatic rebase, or `rework --rebase` when `land` cannot integrate it (overlapping
  files or a conflict).
  Shared PR approval first synchronizes the captured local base with its configured
  upstream, fast-forwarding safely or refusing before delivery if it cannot prove
  the base contains that upstream.

- **A broken progress stream during `land` integration can leave the ledger behind.**
  `land` prints the `integrate` step before it records the new head and base. If
  stdout fails at that moment, the PR branch has the merge but the ledger keeps the
  old head, and a rerun refuses because the local branch differs from it.

- **pi usage is a hard contract.** Helmraiser records the installed pi version but
  has no supported version range. Unreadable assistant usage fails the run with
  `pi_contract: …` and pauses the queue. Inspect `pi/adapter.py` and `pi/events.py`
  compatibility before `helmraiser queue resume`; other JSON breaks are protocol errors.

- **Install srt dependencies.** `npm install -g @anthropic-ai/sandbox-runtime`
  also needs `bwrap`, `socat` and `rg` on `PATH`. With version-managed Node, ensure
  its bin directory is on the worker's `PATH`.

- **srt settings and pi locks.** The supported settings shape includes
  `network.deniedDomains` and `filesystem.denyWrite`. pi needs `~/.pi/agent` writable
  for lock directories even when reading authentication. A `.git` write root needs
  explicit hook/config protection; srt's built-in nested-path denials do not cover it.

- **srt write/read gotchas.** Existing entries in `~/.pi/agent` are write-denied,
  but pi can still create new entries. srt runs one `bash -c` argument, capped at
  128 KiB on Linux. A read carve-out inside a denied directory can override writable
  paths beneath it with a read-only bind, so the policy denies around the run dir.
  Pi sessions and setup, verify and evidence launches rebuild settings and retry once
  when a denied path vanishes before bubblewrap starts the payload, recording
  `sandbox_retry` in the ledger and local events. An in-sandbox start marker prevents
  replaying started commands; an exhausted pi startup retry is terminal, not a
  provider/protocol retry or model fallback.

- **Sandbox temporary files.** Every sandboxed session and step gets
  `isolation.tmpdir` (default `/tmp/claude`) as `TMPDIR`. On a small `/tmp` tmpfs it
  can fill and fail a whole verify run; point it at a directory on disk. Helmraiser
  never cleans that shared storage. Preflight uses a removable
  `helmraiser-preflight-<id>` child under explicitly configured `isolation.tmpdir`, or
  the system temporary directory when unset, rather than the persistent runs directory.

- **Abort under srt.** srt can exit 0 after abort's SIGTERM. The loop checks project
  `state.db` and closes the session as `aborted` without retrying.

- **Manual JSON-mode smoke runs.** An open stdin pipe can make `pi --mode json`
  hang silently; close stdin with `</dev/null`, as the loop does.

`config.json` is saved atomically (temp file, then rename; an existing file keeps its mode), and a missing file is created with the defaults. A file that cannot be parsed as a JSON object raises `ConfigError` naming it and is never overwritten. Creating the default file uses a hard link, so the config directory must be on a filesystem that supports them.

New pi tool results are stored in the ledger (`run_events`) and `runs/<run>/events.jsonl` as their size (text characters and image count), not their content; pi's session file under `runs/<run>/sessions/` keeps the content. `helmraiser log` shows the sizes. `log --type <t>` (repeatable) keeps only those event types and `log --no-session` drops the pi session's events, for the timeline, `--json` and `--follow`; a blinded run stays as blinded. Rows recorded earlier keep their content until `helmraiser ledger compact` is run by hand (worker stopped).
