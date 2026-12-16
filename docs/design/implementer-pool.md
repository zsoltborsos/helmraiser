# Implementer pool on OpenCode Go: design

Agreed 2026-12-14. What the code does now is in [CURRENT_STATE.md](../../CURRENT_STATE.md);
what remains is in [TASKS.md](../../TASKS.md).

## Goal

Use the monthly OpenCode Go allowance instead of letting it expire, and keep working when one
subscription runs out. Codex Astra always reviews. High-risk and unassessed tasks stay on
Codex; other tasks go to a weighted pool of Go models, with one in four on Sol as a control
group. Sol makes the review fixes.

## Landed

- 2026-12-14: `risk` and `risk_reason` on tasks, proposed by intake (`task-risk-flag`); the
  pool itself, off by default (`implement-model-pool`); review findings and rework notes on
  pool runs go to Sol (`pool-review-fixes-by-fallback`).
- 2026-12-15: pool runs wait at review for the reviewer's quota instead of failing, and pool
  tasks start while only the reviewer is held (`hold-finished-runs-for-reviewer`);
  `report --models --by pool` shows results per implement model, size, risk and control group
  (`report-implementers-by-size-and-risk`).
- 2026-12-15, decided from a blind replay: pool models matched the implement profile on
  small tasks but not on medium or large ones, so the pool takes small tasks only
  (`pool-sizes`: pool `sizes`, default small only); and an owner command holds a
  subscription by hand (`manual-provider-hold`: `caps hold` / `caps release`).
- No second review by a Go model: see [the review replay](review-replay.md).

## Routine checks on OpenCode Go

Trial started 2026-12-14. A script finds the items, a Go model checks each against the code,
and only confirmed ones become drafts. First candidate: findings still listed in the last
review of landed runs (115 from 71 of 154 runs in 14 days), which nothing tracks. Next:
package security alerts. Failed CI is too rare to be worth a check.

Decided 2026-12-15: scouts move to a Go model, with a fallback model while Go is held or out
of headroom (landed 2026-12-15: `scout-fallback-model`, `routing.scout.fallback`).
