# Architecture map and change notes

Agreed with the owner on 2026-12-25 from a [mock-up](progress-pages/architecture.html) built from
this repository. Follows [Progress pages](progress-pages.md) and uses the same look.

## What the owner gets

- **A map per project:** the main parts, one line on what each does, how work flows between them,
  and which parts the week's landed changes touched.
- **A structure note**, for a qualifying landed run: what changed, in two to four sentences, with
  small before-and-after pictures on project progress pages. The overview keeps the explanation
  without the pictures.

## Parts are named, not guessed

A map drawn from folders is unreadable: here one folder holds almost half the files and connects to
nearly everything. So a project describes its parts once, in a tracked file,
`docs/architecture/map.toml`: name, one line, file patterns, position, and the few labelled arrows
that show how work flows. A project without that file has no map. It is tracked so that a change can
update it in the same commit, and so that an old commit can be read.

Everything else is read from the code: files per part, imports between parts, and how busy each
part was. The page says which of the two a reader is looking at. A file that matches no part is
listed as unplaced, never dropped.

Trial on this repository: of the last 80 landed runs, 8 changed which parts import each other and 9
only added or removed a file.

## What counts as a structure change

Compared between a landed run's merge base and its own last commit, both read with the newer map
file:

1. an import between two parts that had none, or the last one removed;
2. a source file added or removed;
3. a new direct dependency in the project's manifest;
4. a new ledger schema version, or the project's equivalent when its map file names one.

Progress reports show facts for kinds 1–3. Ledger schema versions (kind 4) are not covered yet.
An import that makes two parts depend on each other for the first time is marked, because that
is easy to miss in review.

## Who writes the words

The facts and the map need no model. The sentences and the before-and-after picture do: the
picture shows ideas, such as a lock or an hourly check, that imports do not. After landing, run
[`helmraiser structure-note <run>`](../reference.md#structure-notes) by hand for a fresh note, or
`helmraiser structure-note --pending` to fill in missing notes for recent landings. The watching
worker also runs `--pending` before daily progress publication. Rules 1–3 qualify, including
file-only changes and unplaced source files. A PR has to be merged first.
Each attempt starts a short, separate Pi session that cannot affect the reviewer's verdict.
It returns boxes and arrows as data; Helmraiser checks them and draws them. An invalid answer
leaves the latest successful note from the current landing visible, or only the facts if there
is none. Notes from before the latest rework request are not current.

## Order

1. The map, for this repository (T-64).
2. Structure facts on the progress pages, without a model (T-65).
3. The written note and picture (T-66).
4. The reader now supports TypeScript and JavaScript, including committed path aliases. For other
   projects, a model still drafts each map file and the owner approves it.
