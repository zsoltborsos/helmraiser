"""Process controller for tests: signals the test's own child, never a process group."""

from __future__ import annotations

import os
import signal

from helmraiser.runner.process_control import PosixProcessController, ProcessIdentity


class LeaderOnlyController(PosixProcessController):
    def _signal(self, identity: ProcessIdentity, sig: signal.Signals) -> bool:
        if not self._still_matches(identity):
            return False
        os.kill(identity.leader_pid, sig)
        return True
