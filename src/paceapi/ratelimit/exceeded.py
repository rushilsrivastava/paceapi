"""The error a web integration raises when a request is over its limit."""

import math
from collections.abc import Mapping

from starlette.exceptions import HTTPException

from paceapi.errors import PaceError
from paceapi.stores.limiting import Decision


class RateLimitExceeded(HTTPException, PaceError):  # noqa: N818 - the name people already know
    """A request was turned away because it is over a rate limit.

    It is an HTTP 429 that Starlette and FastAPI already know how to send,
    with a `Retry-After` header saying how many seconds to wait. To change
    the response, register your own exception handler for this class.

    A request that costs more than a rate allows in all, where the cost
    or the rate is worked out from the request, is told in its `detail`
    that waiting will not help. It carries `Retry-After` like any other.

    Args:
        decision: The decision that denied the request.
        headers: Extra headers for the response, such as the rate limit headers.

    Attributes:
        decision: The decision that denied the request.
    """

    def __init__(self, decision: Decision, *, headers: Mapping[str, str] | None = None) -> None:
        wait = max(1, math.ceil(decision.retry_after))
        unit = "second" if wait == 1 else "seconds"
        super().__init__(
            status_code=429,
            detail=f"Rate limit exceeded. Try again in {wait} {unit}.",
            headers={**(headers or {}), "Retry-After": str(wait)},
        )
        self.decision = decision
