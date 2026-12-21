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

count_at() {  # count_at REV FILE; REV empty means the working tree
  if [ -z "$1" ]; then
    if [ -f "$2" ]; then grep -cE '\bassert\b' "$2" || true; else echo 0; fi
  else
    git show "$1:$2" 2>/dev/null | grep -cE '\bassert\b' || true
  fi
}

status=0
matched=0
while IFS= read -r -d '' change && IFS= read -r -d '' path; do
  base_path=$path
  case $change in
    R*|C*) IFS= read -r -d '' path || break ;;
  esac
  # Copies, unlike renames, compare only the destination path.
  [[ $change == R* ]] || base_path=$path
  [[ $path =~ $pattern ]] || continue
  matched=1
  before=$(count_at "$base" "$base_path"); before=${before:-0}
  after=$(count_at "$head" "$path"); after=${after:-0}
  mark=""
  if [ "$after" -lt "$before" ]; then
    mark="  DROPPED"
    status=1
  fi
  echo "$path $before -> $after$mark"
done < <(git diff --name-status -z "$base" ${head:+"$head"} --)
if [ "$matched" -eq 0 ]; then
  echo "no test files changed"
fi
exit $status
