"""Process liveness by PID and start time."""

import os

import pytest

from helmraiser.utils.process import is_process_alive, process_start_token


def test_alive_needs_the_recorded_start_token():
    pid = os.getpid()
    assert is_process_alive(pid)
    assert is_process_alive(pid, process_start_token(pid))
    assert not is_process_alive(pid, "earlier")


@pytest.mark.parametrize(
    ("error", "alive"),
    [(FileNotFoundError, False), (ProcessLookupError, False), (PermissionError, True)],
)
def test_unreadable_start_time_counts_as_alive_unless_the_process_is_gone(
    monkeypatch, error, alive
):
    def fail(pid):
        raise error

    monkeypatch.setattr("helmraiser.utils.process.process_start_token", fail)
    assert is_process_alive(os.getpid(), "token") is alive
