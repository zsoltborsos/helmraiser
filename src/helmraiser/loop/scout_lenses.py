"""Named methods for a scout session."""

import math
from typing import Any

from helmraiser.config import DEFAULT_ROUTING
from helmraiser.ledger.db import Ledger

LENSES = {
    "state": "",
    "docs": """Find documentation that disagrees with the code. Read the project's user-facing and
agent-facing documents (README, docs/, AGENTS.md, CLAUDE.md, CURRENT_STATE.md, TASKS.md,
skill files) and the help strings of its commands. Check each concrete claim, such as a
command, flag, option, default, file path, config key, limit, behaviour or status, against
the code. Report a claim only when the code contradicts it, or when a document describes a
behaviour but omits a part of it that would make a reader act wrongly.

Evidence must always pair the document line with the code line that contradicts it, for
example "README.md:40" and "src/cli.py:112". Do not report style, tone, wording
preferences, or missing documentation for internal code.

In "change", give the corrected text, describing only what the code does. If the code
looks wrong rather than the document, set needs_owner_ruling and ask which one is
intended. Group the findings for one document area into one candidate, size S or M.
Verify hints: the project's existing documentation checks (link checker, doc tests,
markdown lint) if it has them, and a check that the stale text is gone, such as
"! grep -n 'old-flag' README.md".
""",
    "tests": """Find tests that give no real assurance, and behaviour that no test protects. Look for:
1. Tests that cannot fail: they would still pass if the behaviour they name were removed
   or reverted. For example, they assert what a mock was told to return, assert on their
   own input, assert only a type or "not None", or catch and discard the failure.
2. Tautological expected values: the expected value is computed with the code under test,
   its helpers or its data (a loop over the production table expecting whatever it says),
   or restates the same rule. Such a test copies a mistaken rule; expect literal values.
3. Duplicates: two tests that prove the same behaviour through the same interface, with no
   different input or branch.
4. Cross-level duplicates: a higher-level test re-proving what a lower-level test pins (for
   example per-feature 401/403 HTTP tests next to a full access-decision grid). Keep the
   lowest level that proves it, plus one case that proves the wiring.
5. Fan-out: a table or loop whose rows outnumber the distinct branches of the code it
   tests. Report rows against branches.
6. False concurrency: a test named as a race whose calls cannot interleave (no barrier,
   pause or controlled scheduling). It is a sequential duplicate.
7. Change detectors: the same migration filename, config value, constant or copy pinned in
   several tests; tests that grep source, config or CSS text; tests that pin HTML
   attribute order. Keep one pin each.
8. Hand-listed "nothing was called" spy lists, which a new method escapes. Prefer one
   guard that fails on any call.
9. Implementation pinning: tests that assert private helpers, call order or internal
   structure, where a test of the behaviour exists or should exist instead.
10. Tests of the harness or of the test's own helper, presented as product tests.
11. Snapshots that capture incidental output rather than the behaviour.
12. Tests whose name promises a behaviour their body never exercises, including a name
   that says X is "protected elsewhere" or "the same as Y" when the body only compares
   constants.
13. Absence checks that cannot fail: an exact-text "not shown" check where the text, if
   shown, would sit in an element with other text; or an absence asserted in a state where
   the element cannot exist anyway (a Remove button with nothing listed).
14. Coinciding fixture values: sample data whose fields hold the same value, so reading the
   wrong field still passes.
Look first at tests near recently changed code (recent_commits). Do not flag a test for
style alone.

Separate the findings into four kinds and start each candidate's title with its kind:
"Gap:" (a behaviour no test in the suite catches), "False picture:" (a test that claims
protection it does not give), "Duplicate:" (a true duplicate, removed against a named
keeper), "Cosmetic:" (a collapse that changes no assurance). Do not mix kinds in one
candidate. Propose gaps and false pictures before duplicates and cosmetic collapses.
A gap needs a stated intent for the behaviour (a comment, doc, contract or user-facing
copy); without one, set needs_owner_ruling rather than add a test that freezes what the
code does today. Many mutants are equivalent or unreachable (an owner-only route, a gate
already enforced upstream): say why yours is neither. A duplicate needs mutation
evidence, not a reading: the removed test catches no mutation its keeper misses, and,
where the suite measures coverage, removing it drops no per-file coverage (a keeper that
runs only in a browser can match the mutations yet lose server-side coverage). Counts by
reading run far above what mutation checks allow.

Evidence: the test's file:line and the file:line of the production behaviour it should
prove; for a duplicate, both tests. Give any count of removable tests as "an upper bound,
by reading" unless mutation checks back it. If you quote the size of the suite, take it
from the runner's own report, and check that the runner does not also collect stale
copies (other worktrees, .claude/worktrees).

In "change", prefer strengthening the test so it fails when the behaviour is reverted.
Merge duplicates. Delete a test only when another named test already proves the same
behaviour, and name that keeper in "change". Never delete or shrink a test that another
candidate names as its keeper; a removal that leans on a table or grid is safe only while
every row it relies on stays. Before folding a table to one row per class, name each
class boundary and add a mutation check that breaks it, so a folded row that alone caught
a case is kept. Never weaken an assertion. Require each strengthened or remaining test to
be proved able to fail, by a check rather than a report. In "verify_hints", propose one
mutation check per test: a command that breaks the named behaviour without changing any
file in the worktree (for example a short script that patches it with a mock, or that
runs the test against a modified copy of the source outside the worktree), runs only that
test, and exits 0 only when the test fails. Say that the check is red_on_base: on the
unchanged code the weak test survives the mutation, so the check fails until the test is
strengthened. When the named test survives its mutation, print the fixed marker
`MUTANT SURVIVED: <test name>` before exiting nonzero. Name that exact marker as the
step's red_output in the hint. Never print the survival marker for runner-loading errors
or other infrastructure failures.

Each mutation check makes its own fresh copy outside the worktree from the git-tracked
files only, symlinks kept (for example `git ls-files -z | tar --null -T - -cf - | tar -xf -
-C <copy>`; the sandbox masks some untracked files, which cannot be copied), links in
untracked dependency directories such as node_modules or .venv from the worktree, and
never shares the copy with another check. It first runs the
test on the unmutated copy, with exactly the command the mutant run uses (the same file,
name filter and options), and exits nonzero without the marker unless that baseline
passes and its report shows the named test ran. A run that fails to load or build, that
runs no test, or where the mutant throws for a reason unrelated to the behaviour (for
example a name out of scope) is an error, not a kill: exit nonzero without the marker.

For a "Gap:" or "False picture:" candidate, also say whether any other test catches the
break; a mutant that survives the tests of one file or group is not a gap until the
whole suite misses it. Give a second check, as evidence only, that runs the same mutation against the
whole suite, because a break that nothing in the suite catches is the severe finding. It
needs no unmutated whole-suite baseline. Suites have tests that fail under load, so a
failure of any other test is not an error by itself: rerun each such test once, alone, on
the mutant copy and on a fresh unmutated copy. It catches the mutation only when it fails
on the mutant and passes unmutated; otherwise report it as flaky or failing on the base
and leave it out. Print the tests that catch the mutation, and the marker when none does.

Verify hints: the mutation checks; the changed test files; the project's full test suite
and its coverage gate, if it has one, as evidence. Coverage must not drop.
""",
    "guardrails": """Find project rules that nothing enforces, and checks that cannot catch what they guard.
Read the rules the project states for itself: AGENTS.md, CLAUDE.md, CONTRIBUTING, docs on
development or testing, .helmraiser/notes.md, and the header comments of guard scripts and
guard tests. Then read the checks: test files that guard a rule, lint and type-check
configuration, CI workflow files, pre-commit or git hooks, and scripts the CI runs.
Look for:
1. A guard that cannot fail on the violation it names. For example, it scans the wrong
   paths or file types, it is left out of CI or the default test run, it ignores its own
   errors ("|| true", continue-on-error, a broad except, exit 0 when its input is missing),
   it passes when it finds nothing to check, or it compares against a moving branch.
2. A rule that a machine could check (a forbidden import, call, dependency, pattern or file
   location, or a required header, marker or test), stated in the project's own documents,
   that no existing check enforces.
3. A guard whose condition differs from the rule it cites.
Report only rules the project states itself; never invent policy. Do not report style
preferences, broad wishes such as "more tests", or rules no command could check.

Evidence: the rule's file:line and the guard's file:line. For an unenforced rule, give the
rule's file:line and the file:line of the check that should enforce it, or of the closest
existing guard.

In "change", fix the guard, or add the smallest check in the style the project already
uses (an existing guard test file, the lint configuration or a CI step). Say what the
check must still allow. If the code already breaks the rule, list each place, and set
needs_owner_ruling unless the rule plainly decides the fix. Describe each gap as a missing
check, in neutral terms; never describe how to get around a guard.

Verify hints: the guard itself, green after the change; one probe per guard that proves it
now catches a violation: a command that writes a violating copy or fixture outside the
worktree, runs only that guard against it, prints "GUARD MISSED: <guard name>" and exits
non-zero when the guard accepts it, and exits 0 when the guard rejects it. The probe is
red_on_base, with red_output "GUARD MISSED: <guard name>". The project's full test suite
as evidence.
""",
}


def scout_lens_settings(
    config: dict[str, Any],
    ledger: Ledger,
    *,
    overrides: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve settings, optionally previewing replacement overrides without writing."""
    scout = config.get("routing", {}).get("scout", {})
    configured = scout.get("lenses", {})
    if not isinstance(configured, dict):
        raise ValueError("routing.scout.lenses must be an object")
    result = {}
    for lens in LENSES:
        values = configured.get(lens, {})
        if not isinstance(values, dict):
            raise ValueError(f"routing.scout.lenses.{lens} must be an object")
        override = (
            overrides[lens]
            if overrides is not None and lens in overrides
            else ledger.scout_lens_override(lens)
        )
        row = {}
        sources = {}
        for field in ("auto", "cooldown_hours"):
            default = (
                (
                    scout.get("enabled", DEFAULT_ROUTING["scout"]["enabled"])
                    if lens == "state"
                    else False
                )
                if field == "auto"
                else scout.get("cooldown_hours", DEFAULT_ROUTING["scout"]["cooldown_hours"])
            )
            source = "ledger" if field in override else "config" if field in values else "default"
            value = override.get(field, values.get(field, default))
            if field == "auto":
                if not isinstance(value, bool):
                    raise ValueError(f"{lens}.auto must be boolean")
            elif (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
                or (source != "default" and value == 0)
            ):
                raise ValueError(f"{lens}.cooldown_hours must be finite and positive")
            row[field] = value
            sources[field] = source
        row["source"] = sources
        result[lens] = row
    return result


def lens_text(name: str) -> str:
    try:
        return LENSES[name]
    except KeyError:
        raise ValueError(f"Unknown lens {name!r}; known lenses: {', '.join(LENSES)}") from None
