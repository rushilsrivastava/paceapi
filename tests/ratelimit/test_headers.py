"""Rate limit headers, and the error raised when a limit is exceeded."""

from starlette.exceptions import HTTPException

from paceapi.errors import PaceError
from paceapi.ratelimit.exceeded import RateLimitExceeded
from paceapi.ratelimit.headers import X_RATE_LIMIT, XRateLimitHeaders
from paceapi.rates import MINUTE, SECOND, Rate
from paceapi.stores.limiting import Decision

ALLOWED = Decision(
    allowed=True, rate=Rate(100, MINUTE), remaining=42, reset_after=17.2, retry_after=0.0
)
DENIED = Decision(
    allowed=False, rate=Rate(100, MINUTE), remaining=0, reset_after=30.0, retry_after=11.01
)


def test_the_default_style_reports_limit_remaining_and_reset() -> None:
    assert X_RATE_LIMIT.headers(ALLOWED) == {
        "X-RateLimit-Limit": "100",
        "X-RateLimit-Remaining": "42",
        "X-RateLimit-Reset": "18",
    }
    assert XRateLimitHeaders() == X_RATE_LIMIT


def test_exceeding_a_limit_is_a_429_that_says_when_to_retry() -> None:
    error = RateLimitExceeded(DENIED, headers=X_RATE_LIMIT.headers(DENIED))
    assert error.status_code == 429
    assert error.detail == "Rate limit exceeded. Try again in 12 seconds."
    assert error.headers == {
        "X-RateLimit-Limit": "100",
        "X-RateLimit-Remaining": "0",
        "X-RateLimit-Reset": "30",
        "Retry-After": "12",
    }
    assert error.decision is DENIED
    assert isinstance(error, PaceError)
    assert isinstance(error, HTTPException)


def test_the_wait_is_never_reported_as_zero() -> None:
    soon = Decision(
        allowed=False, rate=Rate(1, SECOND), remaining=0, reset_after=0.2, retry_after=0.2
    )
    error = RateLimitExceeded(soon)
    assert error.detail == "Rate limit exceeded. Try again in 1 second."
    assert error.headers == {"Retry-After": "1"}
