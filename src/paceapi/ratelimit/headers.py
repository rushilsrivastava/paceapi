"""The response headers that tell a caller where they stand against a limit."""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Protocol, final

from paceapi.stores.limiting import Decision


class HeaderStyle(Protocol):
    """A way of describing a decision in response headers.

    Implement this to send different header names or formats, and pass it to
    the limiter as `headers`.
    """

    def headers(self, decision: Decision) -> Mapping[str, str]:
        """Return the headers that describe `decision`."""
        ...


@final
@dataclass(frozen=True, slots=True)
class XRateLimitHeaders:
    """The widely used `X-RateLimit-*` headers.

    - `X-RateLimit-Limit`: how much the rate allows per period.
    - `X-RateLimit-Remaining`: how much is left right now.
    - `X-RateLimit-Reset`: whole seconds from now until the full allowance is
      back. It is a duration, not a clock time, so it does not depend on the
      caller's clock agreeing with the server's.
    """

    def headers(self, decision: Decision) -> Mapping[str, str]:
        """Return the three `X-RateLimit-*` headers for `decision`."""
        return {
            "X-RateLimit-Limit": str(decision.limit),
            "X-RateLimit-Remaining": str(decision.remaining),
            "X-RateLimit-Reset": str(math.ceil(decision.reset_after)),
        }


X_RATE_LIMIT: Final = XRateLimitHeaders()
"""The default header style."""


@final
@dataclass(frozen=True, slots=True)
class IETFRateLimitHeaders:
    """The `RateLimit` and `RateLimit-Policy` headers of the IETF draft. Experimental.

    They are written as `draft-ietf-httpapi-ratelimit-headers-12` of November
    2026 has them. The draft has changed its syntax from one version to the
    next and is not yet a standard, so this style may change with it in any
    release.

    - `RateLimit-Policy: "100/60s";q=100;w=60` describes the rate, which is
      named after itself: a quota of 100 in a window of 60 seconds.
    - `RateLimit: "100/60s";a=42;w=18` says 42 are available, and that no more
      than those can be used in the next 18 seconds.

    For a request that was turned away, the seconds in `RateLimit` are the
    wait, the same number `Retry-After` carries. The draft counts a policy's
    window in whole seconds, so a rate whose period is not a whole number of
    them is described without its window.
    """

    def headers(self, decision: Decision) -> Mapping[str, str]:
        """Return the two headers of the draft for `decision`."""
        rate = decision.rate
        whole = rate.period >= 1 and float(rate.period).is_integer()
        window = f";w={int(rate.period)}" if whole else ""
        if decision.allowed:
            seconds = math.ceil(decision.reset_after)
        else:
            # As `Retry-After` is rounded, so that it never ends before this does.
            seconds = max(1, math.ceil(decision.retry_after))
        return {
            "RateLimit-Policy": f'"{rate}";q={rate.limit}{window}',
            "RateLimit": f'"{rate}";a={decision.remaining};w={seconds}',
        }


IETF_RATE_LIMIT: Final = IETFRateLimitHeaders()
"""The header style of the IETF draft. Experimental."""
