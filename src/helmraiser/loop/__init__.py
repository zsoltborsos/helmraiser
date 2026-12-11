"""The governed outer loop (spec §4): worktree → implement → verify → retry → escalate."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from helmraiser.loop.runner import GovernedRun, RunOutcome, TaskLocked

__all__ = ["GovernedRun", "RunOutcome", "TaskLocked"]


def __getattr__(name: str) -> object:
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from helmraiser.loop.runner import GovernedRun, RunOutcome, TaskLocked

    exports = {"GovernedRun": GovernedRun, "RunOutcome": RunOutcome, "TaskLocked": TaskLocked}
    globals().update(exports)
    return exports[name]
