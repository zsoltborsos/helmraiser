"""Project rules for files that change together."""

from collections.abc import Set
from dataclasses import dataclass
from typing import Literal

from helmraiser.task.paths import matches_paths


@dataclass(frozen=True)
class CoChangeRule:
    when: str
    add: tuple[str, ...]
    mode: Literal["add", "warn"] = "add"


@dataclass(frozen=True)
class CoChangeMatch:
    rule: CoChangeRule
    triggering_paths: tuple[str, ...]
    uncovered: tuple[str, ...]


def _literal(entry: str) -> bool:
    return "*" not in entry and "?" not in entry


def match_co_change(
    paths: tuple[str, ...] | None,
    rules: tuple[CoChangeRule, ...],
    tracked: set[str],
    *,
    intake_added: Set[str] = frozenset(),
) -> tuple[CoChangeMatch, ...]:
    """Trigger on owner declarations only; use all paths to check coverage."""
    if not paths or not rules:
        return ()
    owner_paths = tuple(entry for entry in paths if entry not in intake_added)
    if not owner_paths:
        return ()
    candidates = {path for path in tracked if matches_paths(path, owner_paths)}
    candidates.update(entry for entry in owner_paths if _literal(entry))
    ordered = sorted(candidates)
    matches: list[CoChangeMatch] = []
    for rule in rules:
        triggering = tuple(path for path in ordered if matches_paths(path, (rule.when,)))
        if triggering:
            uncovered = tuple(
                entry
                for entry in rule.add
                if entry not in paths and not (_literal(entry) and matches_paths(entry, paths))
            )
            matches.append(CoChangeMatch(rule, triggering, uncovered))
    return tuple(matches)
