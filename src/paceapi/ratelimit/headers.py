"""Response headers that report a caller's rate limit status."""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Protocol, final

from paceapi.stores.limiting import Decision


class HeaderStyle(Protocol):
    """A format for reporting a decision in response headers.

    Implement this to send different header names or formats, and pass it to
    the limiter as `header_style`. It should handle any decision, including one
    for a rate your app never uses:
    [`too_many_requests`][paceapi.integrations.fastapi.too_many_requests]
    calls it with a synthetic decision to learn which headers it sends.
    """

    def headers(self, decision: Decision) -> Mapping[str, str]:
        """Return the headers that describe `decision`."""
        ...


@final
@dataclass(frozen=True, slots=True)
class XRateLimitHeaders:
    """The widely used `X-RateLimit-*` headers.

    - `X-RateLimit-Limit`: the amount the rate allows per period.
    - `X-RateLimit-Remaining`: the amount remaining right now.
    - `X-RateLimit-Reset`: whole seconds from now until the full allowance
      is restored. It is a duration, not a timestamp, so it does not depend
      on the caller's clock matching the server's.
    """

    def headers(self, decision: Decision) -> Mapping[str, str]:
        """Return the three `X-RateLimit-*` headers for `decision`."""
        return {
            "X-RateLimit-Limit": str(decision.limit),
            "X-RateLimit-Remaining": str(decision.remaining),
            "X-RateLimit-Reset": str(math.ceil(decision.reset_after)),
        }


_LONGEST: Final = 999_999_999_999_999
"""The largest Integer a structured field can carry, which is fifteen digits."""


@final
@dataclass(frozen=True, slots=True)
class IETFRateLimitHeaders:
    """The `RateLimit` and `RateLimit-Policy` headers of the IETF draft. Experimental.

    The format follows `draft-ietf-httpapi-ratelimit-headers-12` (November
    2026). The draft has changed its syntax between versions and is not yet
    a standard, so this style may change with it in any release.

    - `RateLimit-Policy: "100/60s";q=100;w=60` describes the rate, using the
      rate itself as the policy name: a quota of 100 in a window of 60
      seconds.
    - `RateLimit: "100/60s";a=42;w=18` reports 42 available and the full
      allowance restored in 18 seconds, the same value `X-RateLimit-Reset`
      carries. `w` is omitted while nothing is counted.

    On a rejected request, the seconds in `RateLimit` are the wait, the same
    value `Retry-After` carries. On an allowed request, they are a
    conservative value under a sliding window or a token bucket, where part
    of the allowance is restored sooner: a client that waits that long sends
    less than the limit allows.

    The draft measures a policy's window in whole seconds, so a rate whose
    period is not a whole number of seconds is described without its window.
    """

    def headers(self, decision: Decision) -> Mapping[str, str]:
        """Return the draft's two headers for `decision`."""
        rate = decision.rate
        # A period worked out from hours or days can miss a whole number by
        # a rounding error, and is still that many seconds.
        period = round(rate.period)
        whole = period >= 1 and math.isclose(rate.period, period, abs_tol=1e-6)
        window = f";w={min(period, _LONGEST)}" if whole else ""
        if decision.allowed:
            seconds = math.ceil(decision.reset_after)
        else:
            # As `Retry-After` is rounded, so that it never ends before this does.
            seconds = max(1, math.ceil(decision.retry_after))
        left = f";w={min(seconds, _LONGEST)}" if seconds else ""
        return {
            "RateLimit-Policy": f'"{rate}";q={min(rate.limit, _LONGEST)}{window}',
            "RateLimit": f'"{rate}";a={min(decision.remaining, _LONGEST)}{left}',
        }
