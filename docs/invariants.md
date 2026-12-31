# Invariants

Rules that every change to Helmraiser keeps, with their reasons. Reviews of past runs flagged
each one as severe, so a brief that touches the area should name the rule and a change should
test it.

## Redact secrets in one pass

Where Helmraiser redacts command output before a model reads it, it uses `loop/redact.py`.
Today that covers scout retry feedback, including output fetched from a remote host. Verify
and evidence tails are not redacted yet; `CURRENT_STATE.md` records this gap. Gather every
secret value into one map, then redact it in a single `redact_output` pass. That function
replaces longer values first, so a secret that contains another is hidden whole. Two passes
in sequence can break a longer secret apart before the second pass sees it. Keep any
diagnostics that Helmraiser adds to a tail, such as `red_on_base` notes, when you redact.
New code that sends command output to a model redacts it the same way.

Why: briefs, prompts and PR bodies go to hosted models, and step output can print service
credentials or project secrets.

## A cache key covers every input that can change the result

A reused result, such as the `intake --check` acceptance cache, is keyed by everything that
could make a fresh check come out differently. That means the base commit, the steps, the
project defaults, and where the check ran: the host's registered endpoint, not just its name,
plus the tips of any extra refs synced to it. If an input can't be identified cheaply, don't
reuse the result.

Why: `host add --replace` can point the same name at another machine, and a fetch can move a
synced ref without changing the base. A stale pass then queues work that fails.

One exception: automatic queueing remembers a *refused* scout draft by its text and its cited and
declared files, or for 24 hours, not by every input (`loop/scout_auto.py`). A stale refusal only
leaves a draft for a person; nothing is queued from it.

## Temporary folders are private before anything is written

Create each run or check folder with `os.mkdir(path, 0o700)` before writing logs, fetched
output or service state into it. Delete only a folder this process created.

Why: the default temporary root is world-readable, and failure logs can hold credentials.

## Cleanup runs however the process ends

Code that starts remote work, takes a lock or creates temporary state releases it in a
`finally` block. Every entry point that can reach that code must turn SIGTERM into a normal
exception (see `cli/preflight_commands.py` and the worker in `cli/commands.py`). This applies
whenever the process can be stopped by a signal, not only when the code runs as a standalone
command.

Why: by default SIGTERM ends Python without running `finally` blocks. Remote state, locks
and folders left behind block later runs (see KI-20 in `docs/known-issues.md`).

## Repeating a command never widens what the owner declared

Running `intake`, `--propose` or `--check` twice, in any order, leaves a task's scope as one
run would. Paths that intake adds keep their provenance in the saved file, and they never
trigger more rules. Notes that a refused command could not show are still reported.

Why: rules chain (A adds B, B adds C). Without provenance, each repeat widens the scope that
the owner approved.
