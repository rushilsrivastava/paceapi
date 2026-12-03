"""The errors a web integration responds with when a request is rejected or cancelled."""

import math
from collections.abc import Mapping

from starlette.exceptions import HTTPException

from paceapi.errors import PaceError
from paceapi.traffic.concurrency import ConcurrencyLimit
from paceapi.traffic.deadline import Deadline
from paceapi.traffic.shed import LoadShedder


class ConcurrencyLimitExceeded(HTTPException, PaceError):  # noqa: N818 - as RateLimitExceeded is
    """A request was rejected because too many are already in flight.

    It is an HTTP 503 that Starlette and FastAPI handle by default, with a
    `Retry-After` header giving the number of seconds to wait. To change
    the response, register your own exception handler for this class.

    Args:
        limit: The limit that had no slot for the request.
        headers: Extra headers for the response.

    Attributes:
        limit: The limit that had no slot for the request.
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


class DeadlineExceeded(HTTPException, PaceError):  # noqa: N818 - as RateLimitExceeded is
    """An endpoint was cancelled because it ran longer than its deadline.

    It is an HTTP 504 that Starlette and FastAPI handle by default. To
    change the response, register your own exception handler for this
    class.

    Args:
        deadline: The deadline that expired.
        headers: Extra headers for the response.

    Attributes:
        deadline: The deadline that expired.
    """

    def __init__(self, deadline: Deadline, *, headers: Mapping[str, str] | None = None) -> None:
        unit = "second" if deadline.seconds == 1 else "seconds"
        super().__init__(
            status_code=504,
            detail=f"The request took longer than its deadline of {deadline.seconds:g} {unit}.",
            headers=dict(headers) if headers else None,
        )
        self.deadline = deadline


class Overloaded(HTTPException, PaceError):  # noqa: N818 - as RateLimitExceeded is
    """A request was shed because the process is overloaded.

    It is an HTTP 503 that Starlette and FastAPI handle by default, with a
    `Retry-After` header giving the number of seconds to wait.

    [`LoadSheddingMiddleware`][paceapi.integrations.starlette.LoadSheddingMiddleware]
    sends the response this error describes, and does not raise it: a
    request is shed outside the app, where the app's exception handlers
    are not invoked. It exists to be raised by code of your own that calls
    [`LoadShedder.admit`][paceapi.traffic.shed.LoadShedder.admit] itself.

    Args:
        shedder: The shedder that rejected the request.
        headers: Extra headers for the response. A `Retry-After` among
            them is overridden by the shedder's.

    Attributes:
        shedder: The shedder that rejected the request.
    """

    def __init__(self, shedder: LoadShedder, *, headers: Mapping[str, str] | None = None) -> None:
        wait = math.ceil(shedder.retry_after)
        unit = "second" if wait == 1 else "seconds"
        own = {
            name: value for name, value in (headers or {}).items() if name.lower() != "retry-after"
        }
        super().__init__(
            status_code=503,
            detail=f"The server is busy. Try again in {wait} {unit}.",
            headers={**own, "Retry-After": str(wait)},
        )
        self.shedder = shedder
