# AGENTS.md: working on the Helmraiser repository

This guide is for AI coding agents that change **this** repository. How to *use*
Helmraiser is in [README.md](README.md). The design is in
[docs/architecture/execution-model.md](docs/architecture/execution-model.md).
Name Helmraiser concepts in code, docs, directives and output with the words in
[GLOSSARY.md](GLOSSARY.md).

Current state and next moves: [CURRENT_STATE.md](CURRENT_STATE.md) and [TASKS.md](TASKS.md).
Update them in the commit that lands a slice.

Changing code that handles command output, caches results, writes temporary files, handles
signals or saves intake state: read [docs/invariants.md](docs/invariants.md) first, and name
the rules it touches in a task brief.

`TASKS.md`, `CURRENT_STATE.md` and `docs/known-issues.md` carry a `<!-- state-files: 1 -->`
line and fixed fields, so tools can read them. A task is a heading that starts with its ID,
with `Status` (`next`, `doing`, `blocked` or `waiting`), `Updated` (`YYYY-MM-DD`), an
optional one-sentence `Summary`, then `**Evidence:**` and `**Acceptance:**`; give a new task
the `Next free ID` and raise that line. An issue has `Status`, `Severity`, `Discovered` and
`Updated`, and stays after it is fixed. `CURRENT_STATE.md` keeps its `As of:` line and a
`## Summary` of at most 15 lines current. Long designs and measurements go in
`docs/design/`, linked from the task.

## Layout (`src/helmraiser/`)

| Path | Role |
|------|------|
| `cli/app.py` | Root Typer app, plus `abort` and `version` |
| `cli/commands.py` | `add`, `intake`, `queue`, `work`, `approve`, `reject`, `retry`, `record-landed`, `rework`; shared merge approval |
| `cli/monitor.py` | `doctor`, `status`, `wait`, `report`, `log`, `show`, `attach` |
| `cli/architecture_commands.py` | `architecture` and manual `structure-note` commands |
| `loop/architecture.py`, `loop/architecture_html.py` | Committed part placement, Python imports, landed-run activity and the SVG map |
| `loop/structure_change.py` | Landed-run structure facts from committed Python, architecture maps and dependency manifests |
| `loop/structure_note.py`, `loop/structure_note_html.py` | Generate and check structure notes, and draw their before-and-after pictures |
| `cli/clean_commands.py` | Manual `clean` command: dry-run, project filtering and JSON results |
| `cli/land_commands.py`, `loop/landing.py` | `land`: Leeboard holds, shared PR approval, integration of a moved base (`integrate`: disjoint-path, clean merge commit pushed to the PR branch), CI, non-force base push, best-effort local fast-forward and merge confirmation |
| `cli/compare_commands.py` | Blind comparison CLI and one-shot judge session |
| `cli/batch_commands.py` | Batch jobs: `batch submit\|run\|status\|pause\|resume\|cancel\|results` |
| `cli/eval_commands.py`, `loop/eval_review.py` | `eval review\|report`: review replay of past runs under reviewer variants, blind judging and the report |
| `cli/scout_commands.py`, `loop/scout.py`, `loop/scout_auto.py` | `scout` drafts tasks, then optionally queues proved drafts after triage; `drafts list\|request\|auto-queue` |
| `cli/caps_commands.py`, `loop/spend.py`, `loop/live_usage.py`, `loop/routing.py` | `caps on\|off\|reset`; ledger-derived subscription usage, live Omarchy / OpenCode Go readings, headroom and model routing |
| `cli/experiment_commands.py`, `cli/pick_commands.py`, `loop/{experiments,pairs,blinding,packet,experiment_report}.py` | Live experiments: `experiment start\|stop\|status\|report`, arms on runs, forking at claim, `pick` and `pick-packet`, blinding of unpicked pairs |
| `cli/base_sync.py` | Host-side base refresh for PR tasks held by delivered-head ancestry |
| `cli/host_commands.py` | `host add\|remove\|list\|enable\|disable\|check`: remote host management and readiness checks |
| `cli/host_exec_commands.py` | `host-exec`: host-side CLI for batches, fetch and drop |
| `cli/worker_commands.py`, `cli/supervisor.py` | `worker start\|stop\|status`; the long-running `work` loop (`--watch`, `--max-parallel`): one `work --once` child process per run, up to `max_parallel_runs` globally and `max_runs_per_project` per project (default 1; siblings require disjoint declared paths); watch dispatch also reconsiders waiting scout drafts (see [Running the queue](docs/reference.md#running-the-queue)) |
| `config.py` | `~/.helmraiser/config.json`: defaults, subscription templates, load and save |
| `hosts.py` | Remote host registry, project opt-in, SSH and code sync |
| `project_notes.py` | Owner-maintained project notes: loading and rendering |
| `leeboard.py` | Read-only Leeboard CLI hold checks and per-scheduling-pass caching |
| `code_snapshot.py` | The background worker's snapshots of committed code (`<data_dir>/code/<commit>`): export, `PYTHONPATH` and markers, the import check, re-exec, pruning |
| `cli/preflight_commands.py`, `loop/preflight.py` | `preflight`: commands in a throwaway worktree of the primary checkout's HEAD (a linked worktree is refused) under the verify sandbox settings, with sandbox hints |
| `cli/probe_commands.py`, `loop/probe.py` | `probe`: compare commands on a run's recorded base and head using preflight checks |
| `task/` | Task file model, loader/writer, validity rules, `project.toml` defaults, the intake structure-check heuristic (`structural.py`) |
| `ledger/` | Central SQLite ledger (`~/.helmraiser/helmraiser.db`), run directories, `EventLogger` |
| `loop/runner.py` | `GovernedRun`, the outer loop |
| `loop/admission.py` | Queued-task selection, dispatch routing, and skip reasons |
| `loop/transitions.py` | `settle_run`, the shared path for ending or parking a run |
| `loop/intake.py` | Intake preparation, acceptance checking, scope notes, related-test augmentation, and file and ledger queueing |
| `loop/compare.py` | Run selection, blind prompt, verdict parsing and comparison rendering |
| `loop/batch.py` | Batch job input snapshots, estimates and ledger-backed job payloads |
| `loop/batch_run.py` | Batch job execution, resumable result rows and per-call spend |
| `loop/{verify,evidence,review,merge,delivery,budget,prompts,status,report,shell,excerpt,redact}.py` | Loop pieces |
| `loop/reconcile.py`, `loop/model_report.py` | Closing ledger runs whose worker died; `report --models` efficiency view |
| `loop/cleanup.py` | Failed/aborted worktree eligibility, safe removal and cleanup events; shared by `clean` and the worker sweep. Also removes a clean worktree when `record-landed` lands a run, and expired discarded-fix refs |
| `loop/discarded_fixes.py` | Keeping the work of a discarded review fix round under a local ref, and listing it |
| `loop/abort.py` | `AbortCoordinator`, `AbortResult`, and `abort_run`: exact-run abort through the project's lease |
| `loop/hints.py` | Hints for known sandbox and environment failure signatures, for preflight and for failed verify / evidence steps |
| `loop/services.py` | Project services (`[[services]]`): `docker run` on the host, readiness, cleanup by the `helmraiser.run` label |
| `loop/host_exec.py` | Host-side step batches, output collection and cleanup |
| `loop/remote_steps.py` | Remote batch dispatch, local fallback and host pruning |
| `pi/` | `pi --mode json` adapter, event parsing, stage directives, stage skill flags |
| `pipeline/worktree.py` | Run worktrees, `orphaned_metadata`, `finalize_local` (ff-only merge), `fast_forward_base` (safe primary base checkout update), and `restore_pr` (reopen a published run, keeping a newer recorded base) |
| `pipeline/run_identity.py` | Canonical UUID4 run IDs |
| `runner/` | `ExecutionEngine` (subprocess plus leases), process control |
| `storage/state.py` | Per-project `.helmraiser/state.db`: run rows, task locks, process leases, abort requests |
| `isolation/` | `none` / `process` (`srt` over bubblewrap) / `vm` (reserved); `environment.py`: what runs inherit from the worker; `relay.py`: the in-sandbox socat relays to project services |

The implementer, plan and review directives are the system-prompt text that pi receives.
They live in `pi/directives.py`. Loop prompts live in `loop/prompts.py`.

When adding a Python source file under `src/helmraiser/`, place it in `docs/architecture/map.toml`
and run `helmraiser architecture . --check` after committing.

## Gates

```bash
export PATH="$PWD/.venv/bin:$PATH"
ruff check src tests && black --check src tests && mypy src/helmraiser
python -m pytest -q -p no:cacheprovider        # full suite, coverage floor 70 %
python -m pytest -q --no-cov tests/loop        # subsets need --no-cov
git diff --check
```

The pre-commit hooks run black, `ruff --fix` and mypy on commit. Stage explicit paths.

## Test discipline

- **Never call a real model from the suite.** Use `tests/mocks/fake_pi.py`, a scripted
  `pi` executable put on `PATH` by the `fake_pi` fixture, for subprocess-level tests.
  Use `tests/mocks/scripted_pi_adapter.py` (`ScriptedPiAdapter`) for loop-level tests.
- Real-model runs are opt-in manual dogfood: use the README's disposable repository
  and `examples/tasks/slug-cli.md`, with explicit consent to spend. The spec reserves
  `HELMRAISER_DOGFOOD=1` to gate such a test, but no test uses it yet. Keep it out of
  the default suite if you add one.
- Tests must not signal host processes. `tests/conftest.py` makes `os.killpg` raise, and
  abort tests use a fake `ProcessController`.
- `tests/conftest.py` points `HELMRAISER_CONFIG_DIR` at `~/.helmraiser-test` unless it is
  already set. It never uses the real `~/.helmraiser`. Give ledger tests a `tmp_path` data
  dir (`--data-dir` or the `data_dir` fixture in `tests/loop/conftest.py`).
- Tests that start the real `srt` (`needs_real_srt` in
  `tests/isolation/test_process_settings.py`) resolve it at import, before the guard stub
  in `tests/conftest.py` shadows it, and skip inside a sandbox (`SANDBOX_RUNTIME` set),
  where Helmraiser runs its own suite as a verify step.
- The suite never needs Docker. `tests/conftest.py` puts a guard `docker` on `PATH` that
  fails every call; tests of services use the `fake_docker` fixture
  (`tests/mocks/fake_docker.py`). `tests/isolation/test_services_real.py` starts real
  containers only with `HELMRAISER_DOCKER_TESTS=1`, when `docker info` works, `postgres:16`, `redis:7` and
  `qdrant/qdrant:latest` are already pulled and the real srt is usable; it removes
  them afterwards.
- For a bug fix, add a regression test that fails without the fix.
- Tests marked `import_weight` check that CLI start-up stays light. A module-level import
  anywhere can break them, so every task's verify includes
  `.venv/bin/python -m pytest -q --no-cov -m import_weight` (about a second).

## Rules

- Helmraiser is pi-only. Never run paid agents (Claude) in automated pipelines.
- The ledger is the source of truth. Never drive abort from anything but the run's
  own validated lease.
- Helmraiser runs whatever pi is installed. It has no supported range and records the pi
  version per run (the ledger does this already). An assistant message without readable
  usage (cost accounting and the safety limit rely on it) is a `contract` error: the run fails at once with
  `pi_contract: …` in any stage and the whole queue pauses until `helmraiser queue resume`.
  Other breaks in pi's JSON output are `protocol` errors. When pi updates, check its
  changelog against `pi/adapter.py` and `pi/events.py`.
