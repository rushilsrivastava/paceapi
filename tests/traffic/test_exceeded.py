"""The error a web integration raises when there is no place for a request."""

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.testclient import TestClient

from paceapi.errors import PaceError
from paceapi.traffic.concurrency import ConcurrencyLimit
from paceapi.traffic.exceeded import ConcurrencyLimitExceeded


def test_it_is_a_503_that_says_when_to_try_again() -> None:
    limit = ConcurrencyLimit(2, retry_after=1.5)
    error = ConcurrencyLimitExceeded(limit)
    assert isinstance(error, HTTPException)
    assert isinstance(error, PaceError)
    assert error.status_code == 503
    assert error.headers == {"Retry-After": "2"}  # whole seconds, and never too few
    assert error.detail == "Too many requests in flight. Try again in 2 seconds."
    assert error.limit is limit


def test_one_second_is_one_second() -> None:
    error = ConcurrencyLimitExceeded(ConcurrencyLimit(1))
    assert error.detail == "Too many requests in flight. Try again in 1 second."
    assert error.headers == {"Retry-After": "1"}
    brief = ConcurrencyLimitExceeded(ConcurrencyLimit(1, retry_after=0.2))
    assert brief.headers == {"Retry-After": "1"}


def test_other_headers_go_with_it() -> None:
    error = ConcurrencyLimitExceeded(ConcurrencyLimit(1), headers={"X-Why": "busy"})
    assert error.headers == {"X-Why": "busy", "Retry-After": "1"}


def test_starlette_sends_it_as_it_sends_any_http_error() -> None:
    limit = ConcurrencyLimit(1, retry_after=3)

    async def busy(request: Request) -> Response:
        raise ConcurrencyLimitExceeded(limit)

    with TestClient(Starlette(routes=[Route("/", busy)])) as client:
        answer = client.get("/")
    assert answer.status_code == 503
    assert answer.headers["retry-after"] == "3"
    assert answer.text == "Too many requests in flight. Try again in 3 seconds."


def test_a_retry_after_of_the_callers_own_is_not_sent_beside_the_limits() -> None:
    # Header names are the same whatever their case: two of them would be sent as two
    # lines that disagree.
    error = ConcurrencyLimitExceeded(
        ConcurrencyLimit(1, retry_after=3), headers={"retry-after": "0", "X-Why": "busy"}
    )
    assert error.headers == {"X-Why": "busy", "Retry-After": "3"}
