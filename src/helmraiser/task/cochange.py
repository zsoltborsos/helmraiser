"""Project rules for files that change together."""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class CoChangeRule:
    when: str
    add: tuple[str, ...]
    mode: Literal["add", "warn"] = "add"
