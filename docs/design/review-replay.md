# Review replay: results

`helmraiser eval review|report` reruns past review stages under reviewer variants and judges
their findings blind against labelled cases (see [CURRENT_STATE.md](../../CURRENT_STATE.md)).
These are its results so far. They feed the evaluation-pack task in
[TASKS.md](../../TASKS.md).

## Setup

- Labelled cases are past runs: **misses** (a defect the live review did not report) and
  **clean** cases (no known defect). A **derivation** set is used to write prompt variants;
  the **held-out** set measures them.
- The first replay moved the review profile to `openai-codex/gpt-6.2-astra:high`: it found
  13 of 33 held-out misses, where every variant on the previous model found none. The
  measurements below were taken 2026-11-28 on that model.
- A blind audit judged 18 of 21 severe findings on "clean" cases real, so six clean cases
  were relabelled as eight misses; clean-case counts below are after that.
- Held-out: 18 misses (4 of them from one retro on another project) and 4 clean, 3 reps.
  Derivation: 17 misses, 6 clean, 1 rep.

## Prompt variants (reviewer `astra:high`)

- **Held-out misses**, on the 11 cases neither written from nor relabelled by a variant's
  own findings (3 reps): `v1-noskills` 11/33, `v5-procedure` 13/33, `v7-conventions` (v1
  plus a project-conventions block) 15/33, `v8-reading` (v1 plus "read changed files,
  callers and tests in full") 10/33. Counting all non-retro misses: 12, 19, 18 and 16 of 42,
  but v5 leads there because two relabelled cases came from v5's own findings. Derivation
  misses: 9, 10, 11, 10 of 17. Held-out cost: $25, $36, $42, $60.
- **Standards cases stay the weak spot.** Held-out non-retro (one written rule, one
  unwritten): 0 hits for every variant. The four retro cases, which `v7` was written from:
  `v7` 6/12 (two cases 3/3 each, called minor), others 0. Derivation written-rule 6/7 for
  `v7`, 5/7 for the others.
- **Clean cases**, held-out findings/severe: v1 22/0, v5 30/0, v7 48/2 (one case whose tests
  derive the expected value from the production constant; not audited), v8 24/0.
- **Reading alone is not the lever:** `v8` reads as much as v5 and v7 (median 16 files
  against 7) at the highest cost and catches the fewest.
- **Checks on the measurement.** Re-grading 290 rows with `gpt-6.2-sol:xhigh` agrees with the
  profile judge on 286, so the judge is not the noise. A read-only audit of the five misses
  no variant caught found two bad labels (one rests on brief text added after the review,
  one on padding the brief did not name), now excluded; the other three are findable from
  the repo. That leaves 9 fair held-out misses; re-graded, the four prompt variants score
  11, 13, 14 and 13 of 27: a tie.
- **Severity needs no calibration:** every finding, minor too, goes back to the implementer
  in the feedback round (`runner.py`, `review_feedback_rounds`).

## Reviewer models

- **The reviewer model moves recall more than any prompt.** `v1` on the 9 fair held-out
  misses: `astra:high` 11/27, `astra:xhigh` 12/27, `sol:xhigh` 16/27, with no more
  clean-case noise (20 findings, 0 severe). Derivation, 1 rep: 9, 10 and 9 of 17.
  `sol:xhigh` reads about twice the input tokens of `astra:high` (median 311k against 134k
  held-out).
- **Decided 2026-11-30 from a replay of the second experiment's 32 runs:** `astra:xhigh`
  found 71% of 26 confirmed defects, `sol:xhigh` 54%, at 3.6× the cost. Live review is
  `gpt-6.2-astra:xhigh`. 23 of the 26 defects were in the live review's findings and still
  landed or reached the pick. Over the 14 days before, 19 of 24 `uncertain` verdicts were
  forced (evidence failed or not assessed) and 11 carried findings that no round ever saw,
  one of them a severe double-charge defect. Since 2026-11-30 the findings of an
  `uncertain` review go back to the implementer, and `pick` holds a winner whose last review
  still names severe findings.
- **The conventions prompt does not help the new reviewer** (2026-11-30). `v7-conventions`
  on `sol:xhigh` ties `v1` on the cases it was not written from (20/36 each), with 3.5× the
  clean-case findings and 1.7× the cost; its gain is only on the four retro cases it was
  written from. Grow the held-out Standards cases before testing another Standards prompt.
- **A second review by an OpenCode Go model adds little** (2026-12-15): five Go setups added
  one real, minor finding to what the Codex reviewer reported on 22 changes.

## Severity calibration (2026-12-17)

Question from the [runtime review](runtime-review.md): does the reviewer over-call severe
findings? Cases: runs approved while their last review still listed a severe finding, plus
the held-out misses above. Reviewer `openai-codex/gpt-6.3-astra`, variant `v1-noskills`.

- **The findings were real.** A blind audit called 44 of 45 such severe findings real. About
  two-thirds of those approvals were reasonable merges anyway (the defect needed a race, a
  failure inside error handling, odd input, or the letter of the brief); five were real
  defects approved without a note.
- **Effort:** `:high` found 0 of 14 held-out misses against 10 of 24 for `:xhigh`, at about
  60% of the cost; it makes fewer severe calls by doing less. The profile stays at `:xhigh`.
- **A tighter severe definition** (acceptance, data, security, ordinary use) changed nothing:
  over-calls cite the brief, which that wording keeps severe.
- **A rare-case rule** (a race, a second failure during error handling, malformed input or
  one more matcher wording is minor, even when the brief asks for it) cut wrongly-severe
  calls on clean cases from 0.93 to 0.27 per case but halved held-out recall (10/24 to 5/24)
  and passed two of the five approved real defects. Not adopted.
- The review prompt does not carry the task's `risk`, so a risk-dependent severity rule
  cannot work until it does.

## Lost behaviour (2026-12-29)

Question: does asking the reviewer what the base did help it notice behaviour that moved or
rewritten code has lost? Reviewer `openai-codex/gpt-6.3-astra:xhigh`, `v1-noskills` against the same
directive plus a short "Behaviour the base had" section, which also asks for each finding to be
marked `regression` or `pre-existing`. The section was written after reading the run behind four of
the cases; the other four came from older sets.

- **Misses**, 8 labels and 2 of them repeated: 6 of 10 with the section, 3 of 10 without.
- **The run's last review**, which had passed with two losses left: replayed three times each way, it
  passed every time without the section, and with it reported a real loss every time.
- **Clean cases**, 4: no severe finding with the section, one without, and no extra minor ones.
- **Cost** per review: about a quarter more.
- The sample is small, and 4 of the 10 were still missed. Adopted because the gain is where the live
  review failed and the clean cases got no noisier.
