# Progress pages

Agreed with the owner on 2026-12-25 from a mock-up. The two files beside this note show the
look, with invented projects: [overview](progress-pages/overview.html) and
[project page](progress-pages/project.html). They are examples, not templates to load at run
time. Where a mock-up and this note differ, this note wins.

## Why

The first progress pages were accurate but plain text: one file per project, nothing that says
what needs the owner, and a weekly page that lists every run in full. The owner reads these
pages to answer three questions: does anything need me, what changed, and what did it cost.

## Files

- `reports/overview-<YYYY-MM-DD>.html`: one page for all projects in scope, for the previous UTC
  day. `reports/index.html` is a copy of the newest one, so there is one address to open.
- `reports/<repo>-<hash>/daily-…` and `weekly-…`: the project pages, at their existing paths.
- A window in which nothing moved gets no project page. A draft listed under “Waiting for its
  turn” or “Left for a person” is enough to publish a dated page; a successful automatic queue
  result alone is not. The overview names the quiet projects.
- Every page is one self-contained file: no scripts, no fonts or images from elsewhere. Charts are
  inline SVG drawn by Helmraiser. Pages work in light and dark, on a phone, and in print.

During its hourly sweep, the watching worker checks whether the day's publication is due. It
starts a background pass for missing structure notes in its project scope, then writes the
project pages and the overview when the pass exits or after 20 minutes, using the sweep's UTC
date. If the pass cannot start, the worker publishes immediately. A pass that runs past the
deadline can still add notes for a later weekly publication; existing dated pages are never rebuilt.

## Overview, top to bottom

1. **Headline:** the date, how many changes landed in how many projects, how many things need the
   owner; runs landed from scouts (with how many started automatically, if any), runs that needed
   no review fix, total spend; a chart of runs landed per day for the seven days ending that day,
   split into scout (including automatic) and manual.
2. **Needs you:** see the rules below. With nothing to show, one line says so.
3. **By project:** one row each with a small seven-day chart, what landed, drafts reported and
   dropped, run spend, and a link to that day's project page when it exists.
4. **Where the money went:** runs, scouts and draft triage. **What happened to the drafts:**
   “Hand-queued”, “Auto-queued”, “Reported”, “Dropped”, and “Waiting”. “Waiting” counts all scout
   drafts still in `draft` when read, not only those from that day. It comes from the ledger even
   when Git is unavailable. It is not a count of the “Waiting for its turn” list. The overview
   does not list automatic queueing refusals or their reasons.
5. **What landed:** one line per run, grouped by project and labelled `auto`, `scout` or `manual`.
   The reason, size, review rounds, run ID and pull request are folded under it (`<details>`).
   When the task's own verify steps name tests that now fail against broken behaviour, the line
   `Test that now fails when its behaviour breaks: "<name>"`, or for several names,
   `Tests that now fail when their behaviour breaks: "<name>"; "<name>"`, is visible outside
   the run fold.
6. **What went wrong:** scouts that failed in the window. Left out when there are none.

## Needs you

Fixed rules, no model. The state is read when the page is built. For worker publications,
the displayed snapshot time is when the sweep found the pages due, before waiting for notes.

| Item | Rule |
|---|---|
| A run waits for approval | any run with a pending approval, with its kind and age |
| A run failed | it failed in the window, and its task has no later run and is not queued again |
| A task now waits | a `TASKS.md` task whose status is `waiting` at the window end and was not at its start; shows the task's `Summary` when it has one |

## Project pages

The same chart, landed lines and colours as the overview, including the proof line outside the
run fold. The header shows both draft queue counts and run spend by source. Then come issues and
tasks that changed, drafts kept for later and dropped with their reasons, drafts waiting for
their turn or left for a person, and other commits (folded). The weekly page groups landed runs by day, folded, with the
daily figures table folded at the end. “Started automatically” counts the automatic runs that
landed on each date, already included in “Scout runs landed”. The share worth queueing uses human
decisions only.

A draft that was reported or dropped and whose task then landed in the same window appears only
under what landed.

“Waiting for its turn” shows drafts with a current `queue` verdict held by a pause, an experiment,
an unfinished automatic task, a weekly limit, or a busy pass. “Left for a person” shows other
refusals, including ones whose draft does not have a current `queue` verdict. Both sections show
the current title and saved reason of each task still in `draft`. Text progress shows the same
sections, and JSON uses `waiting_for_a_turn` and `left_for_a_person` with `{task_id, title, reason}`
rows.
Results come from `auto-queue.json` beside `scout.md` in the ledger's data directory, for scouts
of that project that ended in the window. The newest scout comes first, with results in file
order within a scout; the first valid refusal per draft wins across both sections. Bad or missing
files and malformed items are ignored. Empty sections are omitted from text and HTML; trend rows
don't read these files.

Projects with a committed architecture map can show structure facts for qualifying landings.
When a checked structure note is available, project pages show its explanation and before-and-after
pictures; the overview shows the explanation without pictures. See [Architecture map and change
notes](architecture-map.md).
