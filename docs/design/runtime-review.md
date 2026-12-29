# Runtime review, December 2026: findings and decisions

Agreed 2026-12-17 in a grilling session with the owner, from 30 days of ledger data (about
470 runs across several projects). This is the master document for the work it started; the
tasks are in [TASKS.md](../../TASKS.md) and bugs in [known-issues.md](../known-issues.md).

## Findings

- **Throughput is healthy.** About 390 runs landed in 30 days. Only about 14 runs failed for
  a real reason; `stats` reported 76 because it counts the rejected arms of experiment pairs
  (62) as failures.
- **Review is the cost and latency centre.** Review took about half of model spend. Review
  rounds per run rose from about 1.3 to 2.3 and first-review pass fell from about 80% to
  57% between mid-November and mid-December. Within one project, first-review pass moved
  from 86% to 35% as the reviewer moved from `astra:high` to a newer model at `xhigh`; task
  mix changed too, so this is a lead, not proof.
- **Severe findings look over-called.** Of non-paired runs whose last review still listed a
  severe finding, about a third were approved without change. Severe findings outnumbered
  minor ones overall.
- **The $5 cost budget cut review loops short.** About 25 runs that later landed had a review
  round abandoned on `budget:cost`; their open findings were relayed by hand in reworks.
  The cost that did climb came mostly from tasks reworked three or more times, often because
  the task itself was wrong.
- **Rebase churn was fixed by `land`.** Rebase-only reworks fell from 25 in one week to 3 the
  next once `land` integrated a moved base.
- **Scope requests are justified but avoidable.** 89 in 30 days; 146 of 148 approved paths
  ended up in the diff. Most are existing tests the change breaks; related-test detection
  adds nothing when it finds more than 20 candidates, which happened in 23 of 24 affected
  runs. Others are files that always change together (hash pins, citation pins).
- **Scout-drafted tasks pass first review far more often** (89% against 66% for hand-written
  tasks), but automatic scouting has been off since late November.
- **The remote host mostly offloads, rarely adds capacity.** Verify and evidence for seven
  projects run there; at most three of its four slots were ever busy at once, and it was
  idle most of the time. Short evidence steps are slower there than locally because of
  service start-up and SSH. One stuck worktree drop is retried at the end of every later run
  ([KI-20](../known-issues.md)).

## Decisions

### Budget and reworks

- **2026-12-17:** `budget.max_cost_usd` was raised from 5 to 15 in config. At the time,
  the cap still stopped a run; it was a backstop, and spend was measured in `stats`.
- **2026-12-29 (supersedes the cost cap):** `budget.max_cost_usd` estimates the whole run,
  including reviews and fixes. It still feeds admission, but exceeding it stops nothing.
  A global `run_cost_ceiling_usd` (default $50) stops runaway work, counting from the start
  or latest retry or rework. Review remains exempt, and its cost still counts. Plan and
  scope decisions and quota parks do not reset the allowance.
  The first `run_start` records the estimate, task size and source so that retry or rework
  can reread an edited task file without changing the original prediction. `stats` compares
  it with lifetime cost only for landed runs: partial spend on failed or unfinished work
  does not measure what it took to finish the task.
- **Rework tripwire:** after a run's second coordinator rework (a rework with a note, not a
  rebase), the next step printed for it says to rethink or rewrite the task rather than rework
  again, and `stats` counts such runs.
- **Discarded review fixes:** a saved fix is inspectable separately from the reviewed
  result, even after its worktree is gone, until age cleanup removes the local ref.
  The reviewing session decides whether the attempted fix is worth using.

### Review calibration

- Replay the review of runs approved despite severe findings, plus the held-out misses of
  [the review replay](review-replay.md), on the current reviewer at `xhigh` and `high` and
  with a tighter severity definition. The review directive or effort changes only from that
  measurement. Sol implements and Astra reviews either way.

### Stats

- `stats` stops counting rejected pair arms as failures (reports them on their own line) and
  gains: review rounds by trigger (first review, automatic feedback, coordinator rework,
  rebase), first-review pass by project and by review model, cost by stage, rework counts,
  scope requests by stage, remote-host use (batches, busy slots, fallbacks), and a weekly
  trend. Its text output shows these breakdowns, not only totals.

### Idle-time maintenance

Maintenance runs while a project is idle, built on scouts, so it reuses their lenses, drafts,
gating and funnel stats.

- **Idle:** the project has no queued, running or awaiting-approval run; its base branch has
  not moved for `idle_hours` (default 6, per project); its pending drafts are below
  `max_pending_drafts`; the scout model's subscription has headroom. Each lens keeps its
  cooldown and unchanged-head rule.
- **Lenses:** `docs` and `tests` (existing), and two new ones, rotated one per idle window:
  - `cleanup`: behaviour-preserving only, with evidence that removed code has no callers
    (grep or import graph), no change to public interfaces (CLI flags, config keys, exported
    names), size S or M; anything larger asks for an owner ruling.
  - `housekeeping`: `TASKS.md`, `CURRENT_STATE.md` and the known-issues file against the code
    and git history (finished tasks still listed, fixed issues still open, a stale "As of").
    Its drafts carry an explicit scope over the state files, the one exception to the rule
    that runs leave them to the queueing session, and a state-files format check as a verify
    step.
  - Leftover review findings stay with T-4.
- **Output:** drafts only. A coordinator session runs intake and queues the good ones.
- **Caps:** one maintenance scout per project per idle window, at most 6 a day in total, at
  most 3 drafts each; switched by `routing.scout.idle.enabled`, separate from
  `routing.scout.enabled`.
- **Trial:** two of the owner's own tooling projects first. The first three idle scouts per
  project notify, and their drafts are reviewed the same day; after three days the per-lens
  stats decide whether to widen to the other focus projects.
- **Stats:** per lens and project: idle hours available and idle scouts run; drafts written,
  queued, landed and dropped, with a drop reason (`wrong`, `not worth it`, `duplicate`);
  first-review pass of runs from those drafts; cost per landed draft.
- Scouts run on Codex until the cheaper subscription returns; automatic scouting was switched
  back on 2026-12-17.

### Remote host use

- `max_parallel_runs` raised from 4 to 6 (config, 2026-12-17): verify is offloaded, so local
  runs are mostly model sessions. `max_runs_per_project` stays 1 to avoid rebase churn.
- `intake --check`, `preflight` and mechanical-rebase verify may run on a host, with the same
  local fallback as a run's batches.
- `remote_projects` opts a project in for verify and evidence separately, so short evidence
  steps can stay local.
- Agent sessions stay local (no credentials on hosts); revisit only if the host is still
  mostly idle after the above.
- The host keeps four slots until the T-5 load review.

### Intake scope

- When related-test detection finds more than 20 candidates, intake adds the 20 most relevant
  (direct importers first) and warns that it cut the list, instead of adding none.
- A project can declare files that change together (for example "a workflow `.yaml` brings
  its hash-pin test"); intake adds them. Citation pins only warn: matching them adds far
  more false paths than true ones.
