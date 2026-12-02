"""The error a web integration raises when there is no place for a request."""

import math
from collections.abc import Mapping

from starlette.exceptions import HTTPException

from paceapi.errors import PaceError
from paceapi.traffic.concurrency import ConcurrencyLimit


class ConcurrencyLimitExceeded(HTTPException, PaceError):  # noqa: N818 - as RateLimitExceeded is
    """A request was turned away because too many are in flight already.

    It is an HTTP 503 that Starlette and FastAPI already know how to send,
    with a `Retry-After` header saying how many seconds to wait. To change
    the response, register your own exception handler for this class.

    Args:
        limit: The limit that had no place for the request.
        headers: Extra headers for the response.

    Attributes:
        limit: The limit that had no place for the request.
    """

    def __init__(
        self, limit: ConcurrencyLimit, *, headers: Mapping[str, str] | None = None
    ) -> None:
        wait = math.ceil(limit.retry_after)
        unit = "second" if wait == 1 else "seconds"
        # A header's name is the same whatever its case: one of the caller's own would
        # be sent beside this one, and the two would disagree.
        own = {
            name: value for name, value in (headers or {}).items() if name.lower() != "retry-after"
        }
        super().__init__(
            status_code=503,
            detail=f"Too many requests in flight. Try again in {wait} {unit}.",
            headers={**own, "Retry-After": str(wait)},
        )
        self.limit = limit
