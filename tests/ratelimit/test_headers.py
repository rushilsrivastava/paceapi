"""Rate limit headers, and the error raised when a limit is exceeded."""

from starlette.exceptions import HTTPException

from paceapi.errors import PaceError
from paceapi.ratelimit.exceeded import RateLimitExceeded
from paceapi.ratelimit.headers import (
    IETF_RATE_LIMIT,
    X_RATE_LIMIT,
    IETFRateLimitHeaders,
    XRateLimitHeaders,
)
from paceapi.rates import HOUR, MINUTE, SECOND, Rate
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


# The IETF draft's fields, as of draft-ietf-httpapi-ratelimit-headers-12


def test_the_ietf_style_names_the_policy_after_its_rate() -> None:
    assert IETF_RATE_LIMIT.headers(ALLOWED) == {
        "RateLimit-Policy": '"100/60s";q=100;w=60',
        "RateLimit": '"100/60s";a=42;w=18',
    }
    assert IETFRateLimitHeaders() == IETF_RATE_LIMIT


def test_for_a_request_turned_away_the_ietf_window_is_the_wait() -> None:
    # The draft asks that Retry-After not point to before the window's end. The time
    # until the whole allowance is back, 30 seconds here, would be later than the wait.
    headers = IETF_RATE_LIMIT.headers(DENIED)
    assert headers == {
        "RateLimit-Policy": '"100/60s";q=100;w=60',
        "RateLimit": '"100/60s";a=0;w=12',
    }
    error = RateLimitExceeded(DENIED, headers=headers)
    assert error.headers is not None
    assert error.headers["Retry-After"] == "12"


def test_the_ietf_wait_is_never_reported_as_zero_either() -> None:
    for wait in (0.2, 0.0):
        soon = Decision(
            allowed=False, rate=Rate(1, SECOND), remaining=0, reset_after=0.2, retry_after=wait
        )
        assert IETF_RATE_LIMIT.headers(soon) == {
            "RateLimit-Policy": '"1/1s";q=1;w=1',
            "RateLimit": '"1/1s";a=0;w=1',
        }


def test_a_full_allowance_is_described_without_a_window() -> None:
    # Nothing has been counted, so there is nothing to wait for. A window of zero seconds
    # would say that nothing can be used in no time at all.
    fresh = Decision(
        allowed=True, rate=Rate(5, SECOND), remaining=5, reset_after=0.0, retry_after=0.0
    )
    assert IETF_RATE_LIMIT.headers(fresh)["RateLimit"] == '"5/1s";a=5'


def test_numbers_too_long_for_a_structured_field_are_brought_down_to_the_longest() -> None:
    # A structured field's Integer has fifteen digits at most, and a strict parser refuses more.
    # A limit is no longer than that to begin with: what is counted and timed can be.
    vast = Decision(
        allowed=True,
        rate=Rate(10**15 - 1, 1e18),
        remaining=10**18 - 1,
        reset_after=1e17,
        retry_after=0.0,
    )
    longest = "9" * 15
    assert IETF_RATE_LIMIT.headers(vast) == {
        "RateLimit-Policy": f'"{vast.rate}";q={longest};w={longest}',
        "RateLimit": f'"{vast.rate}";a={longest};w={longest}',
    }


def test_a_period_that_is_whole_but_for_rounding_keeps_its_window() -> None:
    # 1.1 hours is 3960.0000000000005 seconds once it has been multiplied out.
    rate = Rate(100, 1.1 * HOUR)
    odd = Decision(allowed=True, rate=rate, remaining=99, reset_after=10.0, retry_after=0.0)
    assert rate.period != 3960
    assert IETF_RATE_LIMIT.headers(odd)["RateLimit-Policy"] == f'"{rate}";q=100;w=3960'


def test_a_period_that_is_not_whole_seconds_is_left_out_of_the_policy() -> None:
    # The draft counts a policy's window in whole seconds, of at least one. The last of
    # these is as good as no time at all, which is not a window of zero seconds either.
    for period, name in ((0.5, "10/0.5s"), (1.5, "10/1.5s"), (1e-7, "10/1e-07s")):
        quick = Decision(
            allowed=True, rate=Rate(10, period), remaining=9, reset_after=0.05, retry_after=0.0
        )
        assert IETF_RATE_LIMIT.headers(quick) == {
            "RateLimit-Policy": f'"{name}";q=10',
            "RateLimit": f'"{name}";a=9;w=1',
        }
