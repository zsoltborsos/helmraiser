import pytest

from helmraiser.loop.batch_run import classify_error, retry_hint_seconds
from helmraiser.pi.protocol import PiSessionResult, Usage


@pytest.mark.parametrize(
    ("ok", "kind", "message", "expected"),
    [
        (False, "quota", "429 Too Many Requests", "transient"),
        (False, "quota", "rate limit exceeded; retry after 20 seconds", "transient"),
        (False, "quota", "529 overloaded", "transient"),
        (False, "quota", "You have hit your usage limit", "usage_limit"),
        (False, "quota", "quota exceeded", "usage_limit"),
        (False, "quota", "insufficient quota", "usage_limit"),
        (False, "quota", "429 usage limit reached", "usage_limit"),
        (False, "quota", None, "usage_limit"),
        (False, "provider", "invalid API key", "error"),
        (False, "timeout", "response timed out", "error"),
        (True, "quota", "quota exceeded", "ok"),
    ],
)
def test_classify_error(ok, kind, message, expected):
    result = PiSessionResult(
        ok=ok,
        session_id="test",
        final_text="",
        stop_reason=None,
        error_kind=kind,
        error_message=message,
        usage=Usage(),
        tool_calls=0,
        returncode=0,
        timed_out=kind == "timeout",
        killed=False,
    )
    assert classify_error(result) == expected


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("rate limit exceeded; retry after 20 seconds", 20.0),
        ("Try again in 2 minutes", 120.0),
        ("Retry-After: 30", 30.0),
        ("Retry after 0.5 minute", 30.0),
        ("429 Too Many Requests", None),
        ("retry after 12 hours", None),
        ("Retry-After: NaN", None),
        ("Retry-After: " + "9" * 400, None),
    ],
)
def test_retry_hint_seconds(message, expected):
    assert retry_hint_seconds(message) == expected
