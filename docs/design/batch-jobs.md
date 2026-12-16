# Batch jobs: design

Agreed 2026-12-10 in a grilling session with the owner; all seven tasks landed by
2026-12-12. Requested by another project's eval session for LLM-judge and labelling passes
on the subscriptions: a few hundred calls at first, about 1,300 per full eval pass. What the
code does now is in [CURRENT_STATE.md](../../CURRENT_STATE.md) and
[the reference](../reference.md).

## Decisions

- A **batch job** ([GLOSSARY.md](../../GLOSSARY.md)) sits in the same queue as tasks; the
  worker picks it up and admission (`decide`) admits it; it takes one worker slot.
  Lifecycle: queued, running, paused, done, failed, cancelled.
- One exact `provider/id:thinking`, no profiles, no temperature. Each result records the
  requested model, the provider's resolved model (`responseModel`) and the thinking level.
- One `pi --mode json --no-session --no-tools` call per item, never a shared session. The
  item's `system` replaces pi's system prompt (`--system-prompt`), else `--system-file`.
  No srt: no tools, no context files, an empty temp cwd, as judge calls run.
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
  estimate (items × input chars/4 + expected output); OpenCode Go refuses a job that would
  cross `stop_at` unless `--force`; Codex only informs. Status shows estimate against actual.
- Per-item tokens and estimated cost in the ledger, counted in the caps spend totals.
- CLI: `batch submit|status|pause|resume|cancel|results`, all `--json`; `wait`, `status` and
  the widget cover batch jobs.
- Tasks, in order: `batch-job-ledger`, `batch-job-pi-options`, `batch-job-submit`,
  `batch-job-executor` (`batch run <job>`, runnable by hand), `batch-job-pacing`,
  `batch-job-scheduling` (worker, admission, auto-resume) and `batch-job-status`
  (`status.json` `batches`, status lines, `wait <job>`).
