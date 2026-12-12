#!/usr/bin/env bash
# Per test file changed between BASE and HEAD (or the working tree when HEAD is
# omitted), print the number of lines matching \bassert\b before and after.
# Exits 1 when any file has fewer, so a review or verify step catches a dropped
# assertion. Counts lines, so a multi-line assert counts once on each side.
#
# Usage: scripts/assertion-counts.sh BASE [HEAD]
#   In a Helmraiser verify step: scripts/assertion-counts.sh "$HELMRAISER_BASE_SHA"
set -uo pipefail

if [ $# -lt 1 ] || [ $# -gt 2 ]; then
  echo "usage: $0 BASE [HEAD]" >&2
  exit 2
fi
base=$1
head=${2:-}

# Test files: under a tests/ or test/ directory, test_*.py, *_test.py, *.test.js/ts.
pattern='(^|/)tests?/|(^|/)test_[^/]*\.py$|_test\.py$|\.test\.[jt]sx?$'

files=$(git diff --name-only "$base" ${head:+"$head"} | grep -E "$pattern" || true)
if [ -z "$files" ]; then
  echo "no test files changed"
  exit 0
fi

count_at() {  # count_at REV FILE; REV empty means the working tree
  if [ -z "$1" ]; then
    if [ -f "$2" ]; then grep -cE '\bassert\b' "$2" || true; else echo 0; fi
  else
    git show "$1:$2" 2>/dev/null | grep -cE '\bassert\b' || true
  fi
}

status=0
while IFS= read -r f; do
  before=$(count_at "$base" "$f"); before=${before:-0}
  after=$(count_at "$head" "$f"); after=${after:-0}
  mark=""
  if [ "$after" -lt "$before" ]; then
    mark="  DROPPED"
    status=1
  fi
  echo "$f $before -> $after$mark"
done <<<"$files"
exit $status
