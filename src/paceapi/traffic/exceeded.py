"""The errors a web integration answers with when a request is turned away or stopped."""

import math
from collections.abc import Mapping

from starlette.exceptions import HTTPException

from paceapi.errors import PaceError
from paceapi.traffic.concurrency import ConcurrencyLimit
from paceapi.traffic.deadline import Deadline
from paceapi.traffic.shed import LoadShedder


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


class DeadlineExceeded(HTTPException, PaceError):  # noqa: N818 - as RateLimitExceeded is
    """An endpoint was stopped because it took longer than its deadline.

    It is an HTTP 504 that Starlette and FastAPI already know how to send.
    To change the response, register your own exception handler for this
    class.

    Args:
        deadline: The deadline that passed.
        headers: Extra headers for the response.

    Attributes:
        deadline: The deadline that passed.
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
    """A request was turned away because the process has more to do than it can.

    It is an HTTP 503 that Starlette and FastAPI already know how to send,
    with a `Retry-After` header saying how many seconds to wait.

    [`LoadSheddingMiddleware`][paceapi.integrations.starlette.LoadSheddingMiddleware]
    answers with what this says, and does not raise it: a request is
    turned away outside the app, where the app's exception handlers do not
    reach. It is here to be raised by code of your own that asks
    [`LoadShedder.admit`][paceapi.traffic.shed.LoadShedder.admit] itself.

    Args:
        shedder: What turned the request away.
        headers: Extra headers for the response. A `Retry-After` among
            them gives way to the shedder's.

    Attributes:
        shedder: What turned the request away.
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
