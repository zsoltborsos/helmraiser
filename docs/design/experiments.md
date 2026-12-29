# Live experiments: design and results

Agreed 2026-11-25 in a grilling session with the owner; built in six slices, all landed by
2026-11-29. What the code does now is in [CURRENT_STATE.md](../../CURRENT_STATE.md); the
words are in [GLOSSARY.md](../../GLOSSARY.md).

While an experiment is active, every queued task runs as a **pair**: two runs of the same
task, one per **arm**, each with the whole pipeline. A coordinator's blind judge picks the
better one, which lands; the other is rejected. Every task gets a best-of-two, and the
picks measure the setups. Arm A is the **control** (today's setup).

## Decisions

- **Definition.** One active experiment, written in the global `config.json`: name, two
  arms, end condition (N decided pairs, default 30, and/or an end date), quota brake
  (default 85% codex weekly usage), optional `exclude_projects`. `experiment start` copies
  it into the ledger (arms frozen); `experiment stop` ends it. Ending reverts to arm A and
  never adopts a winner by itself.
- **Arms** override a closed list only: `models` (per stage, with thinking), `skills`
  (`default` = the shared worker skills folder, a named skill set, `none` = project skills
  only, `discover` = pi discovery) and `pi_rpc_implement`. The arm wins over the task file
  for the factor under test; the task's override is recorded. `experiment start` refuses
  arms that break the closed list or the reviewer-must-differ rule. Review, verify and
  evidence stay identical unless the review profile is the factor.
- **Forking.** At claim time, unless the task sets `experiment: false`, is plan-approval
  first, or its project is excluded. Above the quota brake, tasks run single-arm on arm A
  (**unpaired**, outside the comparison). Both arms count as one `max_runs_per_project`
  slot (each counts against `max_parallel_runs`), get separate worktrees, and ignore each
  other in path-overlap checks. Each arm has the task's full budget.
- **Blind.** X/Y assigned at random per task; models, skills and arm names hidden in
  `show`, `status`, `log` and the widget until the pick; branch, worktree and session names
  carry no arm. Diffs, verify/evidence, Helmraiser's review, cost, time and iterations are
  shown. `--reveal` exists for debugging and marks the pair unblinded.
- **The task is the unit.** `wait <task>` returns when the pair is ready; `show <task>`
  shows X and Y side by side; `diff <task> X|Y`; abort, drop and retry act on both arms.
  `approve` is refused for pairs.
- **Picking.** `helmraiser pick-packet <task>` writes one file: the brief, both diffs,
  verify/evidence results, review verdicts and findings, cost, time, iterations, and no
  models, skills, arms, run IDs or paths. The coordinator gives only that file to a fresh
  judge sub-agent, then runs
  `pick <task> X|Y|tie --reason "…" --judge "<harness/agent (model, effort)>"`. Pick approves
  the winner (normal merge or PR delivery), rejects the loser keeping its branch, and
  reveals the setups. Ties land the cheaper arm, then fewer iterations. Picks stay a
  coordinator action: Helmraiser never asks Claude to judge, and any pi judge is advisory,
  logged only for agreement. Judge on the delivered result; rework only the winner
  afterwards (counted against it).
- **Failure.** Only one arm reaches approval: it is picked automatically, a decided win
  **by failure**. Both fail: `retry` retries both.
- **Ledger.** Schema 12 added `experiments` (name, frozen arms, end condition, brake,
  status, times) and `pairs` (task, X and Y runs and arms, pick, reason, judge, picked at,
  how decided: judged, by failure or tie), with one automatic 11→12 upgrade after a backup.
- **Report.** `experiment report [<name>] [--json]`: judged win/tie/loss, wins by failure,
  median cost/time/iterations, review verdicts and post-pick rework per arm, a sign-test
  p-value on judged pairs, the reasons.

## Results

- **First experiment: `hub-skills-vs-none`** (2026-11-25 to 2026-11-29, 30 pairs). A
  (shared skills) 16 judged wins, B (no shared skills) 11, 2 ties, sign test p = 0.44. The
  owner kept skills on (the config default).
- **Second experiment: `impl-sol-vs-astra-medium`** (2026-11-29 to 2026-11-30, 32 pairs).
  A (`gpt-6.2-sol:medium` implements, `gpt-6.2-astra:xhigh` reviews) 19 judged wins plus 1
  by failure, B (the reverse) 12; sign test p = 0.28 on 31 judged pairs. Median cost per run
  A $2.22 against B $3.37; median time A 57 min against B 40 min; post-pick reworks 5 each.
  With the reviewer replay (astra:xhigh found 71% of known defects, sol:xhigh 54%), the
  owner set Sol as the workhorse (implement, plan, intake, scout at `:high`) and Astra for
  judgment (review `:xhigh`, fallback, judge).
- **Third experiment: `impl-sol-effort-replay`** (2026-12-01 to 2026-12-02, 32 pairs). The
  second experiment's tasks queued again with `eval implement`, each at its recorded base
  commit, picked blind with `pick --no-deliver`. A (`gpt-6.2-sol:medium` implements) 12
  judged wins, B (`gpt-6.2-sol:high`) 18 plus 1 by failure (a quota artifact), 1 tie; sign
  test p = 0.36 on 30. Median cost per run A $2.46 against B $2.58; median time A 36 min
  against B 57 min; review verdicts alike (pass 23 each). The owner kept live implement at
  `:high` (2026-12-29): the wins lean its way, though chance could explain them, and it costs
  about 5% more.
