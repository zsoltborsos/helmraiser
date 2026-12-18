# Remote hosts: design and acceptance

Agreed 2026-12-13 in a grilling session with the owner; all four tasks landed the same day
(`hosts-registry-and-check`, `host-exec-runs-step-batches`, `remote-step-batches-client`,
`remote-steps-in-runner`). How to use hosts is in [the reference](../reference.md),
"Remote hosts"; current gaps are in [CURRENT_STATE.md](../../CURRENT_STATE.md).

A **host** ([GLOSSARY.md](../../GLOSSARY.md)) is a machine that runs steps for Helmraiser;
"worker" stays the queue process.

## Decisions

- v1 moves a governed run's **setup, services, verify and evidence** to a remote host. The
  ledger, primary checkout, git operations, pi sessions, review, delivery and every approval
  stay on the local machine. Agent sessions stay local; so do `intake --check`, `preflight`,
  scouts, batch jobs and mechanical-rebase verify. [Remote host use](runtime-review.md#remote-host-use)
  superseded the local-only decision for preflight, intake acceptance checks and scout preparation checks.
- The local machine drives the host over SSH only; the host runs the **same Helmraiser
  commit** (pushed, venv built once per commit) as `helmraiser host-exec`, JSON on stdin,
  JSON lines out, `"protocol": 1`. One SSH call per batch; evidence and logs come back as a
  tar; the host kills the batch and its services when the connection closes.
- Hosts and per-project opt-in live in the local `config.json` only (`hosts`,
  `remote_projects`); projects are off by default. No credentials on hosts: a run whose env
  references anything but literals and `HELMRAISER_*` stays local, as do runs not under
  process isolation or with `sandbox: host` steps.
- Per batch the head and base are pushed to the host's bare mirror and its worktree checks
  out the commit. Setup runs locally as today and once per run on the host; services start
  and stop per batch on the host. Files steps write into the host worktree are not brought
  back.
- A missing or dropped host never fails a run: the batch reruns locally and a
  `host_fallback` event says why. A real step failure on the host is a normal failure.
- The host account has no sudo. Rollout: Helmraiser first, then a large monorepo; done when
  a real task's batches ran remotely and a mid-run fallback was shown.

**Deviation**, proposed and confirmed by the owner on 2026-12-13: a run does not bind to one
host and the ledger gains no `runs.host`. Each batch takes the first opted-in host with a
free slot (lock files under `<data dir>/hosts/<name>/`), and its `host_batch` event names
the host.

## Acceptance (2026-12-13)

- On Helmraiser: one task ran verify and evidence on another machine (full suite 6.5 min
  there, 9.7 min locally); another ran verify there, and its evidence fell back to local
  when the batch's SSH connection was dropped on purpose. A host-only stall of
  `test_concurrent_code_syncs` was the test hook's `mkdir` claim, which uutils coreutils does
  not make atomic; the hook now claims with `set -C`.
- On a large monorepo: two of its tasks ran verify and evidence on the host.
