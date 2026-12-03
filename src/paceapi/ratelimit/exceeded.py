"""The exception a web integration raises when a request exceeds its rate limit."""

import math
from collections.abc import Mapping

from starlette.exceptions import HTTPException

from paceapi.errors import PaceError
from paceapi.stores.limiting import Decision


class RateLimitExceeded(HTTPException, PaceError):  # noqa: N818 - the name people already know
    """A request was rejected because it exceeded a rate limit.

    It is an HTTP 429 that Starlette and FastAPI handle natively, with a
    `Retry-After` header giving the number of seconds to wait. To customize
    the response, register your own exception handler for this class.

    A request whose cost exceeds a rate's entire limit, where the cost or
    the rate is computed from the request, has a `detail` stating that
    waiting will not help. It still carries `Retry-After`, as every 429
    does.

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
