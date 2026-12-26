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
- A window in which nothing moved gets no project page. The overview names the quiet projects.
- Every page is one self-contained file: no scripts, no fonts or images from elsewhere. Charts are
  inline SVG drawn by Helmraiser. Pages work in light and dark, on a phone, and in print.

During its hourly sweep, the watching worker checks whether the day's publication is due. It
starts a background pass for missing structure notes in its project scope, then writes the
project pages and the overview when the pass exits or after 20 minutes, using the sweep's UTC
date. If the pass cannot start, the worker publishes immediately. A pass that runs past the
deadline can still add notes for a later weekly publication; existing dated pages are never rebuilt.

## Overview, top to bottom

1. **Headline:** the date, how many changes landed in how many projects, how many things need the
   owner; runs landed from scouts, runs that needed no review fix, total spend; a chart of runs
   landed per day for the seven days ending that day, split into scout and manual.
2. **Needs you:** see the rules below. With nothing to show, one line says so.
3. **By project:** one row each with a small seven-day chart, what landed, drafts reported and
   dropped, run spend, and a link to that day's project page when it exists.
4. **Where the money went:** runs, scouts and draft triage. **What happened to the drafts:**
   queued, reported, dropped.
5. **What landed:** one line per run, grouped by project. The reason, size, review rounds, run ID
   and pull request are folded under it (`<details>`).
6. **What went wrong:** scouts that failed in the window. Left out when there are none.

## Needs you

Fixed rules, no model. The state is read when the page is built. For worker publications,
the displayed snapshot time is when the sweep found the pages due, before waiting for notes.

| Item | Rule |
|---|---|
| A run waits for approval | any run with a pending approval, with its kind and age |
| A run failed | it failed in the window, and its task has no later run and is not queued again |
| Drafts nobody has reviewed | scout drafts still `draft` more than 48 hours after they were written; one item per project, with the count and the oldest age |
| A task now waits | a `TASKS.md` task whose status is `waiting` at the window end and was not at its start; shows the task's `Summary` when it has one |

## Project pages

The same header, chart, landed lines and colours as the overview. Then issues and tasks that
changed, drafts kept for later and dropped with their reasons, and other commits (folded). The
weekly page groups landed runs by day, folded, with the daily figures table folded at the end.

A draft that was reported or dropped and whose task then landed in the same window appears only
under what landed.

Projects with a committed architecture map can show structure facts for qualifying landings.
When a checked structure note is available, project pages show its explanation and before-and-after
pictures; the overview shows the explanation without pictures. See [Architecture map and change
notes](architecture-map.md).
