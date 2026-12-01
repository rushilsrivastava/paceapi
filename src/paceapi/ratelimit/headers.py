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
