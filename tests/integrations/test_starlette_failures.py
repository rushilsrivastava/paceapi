"""Counting only failures in a Starlette app, where every response's status can be seen."""

import asyncio
from collections.abc import AsyncIterator, Callable

import pytest
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from paceapi import FixedWindow, Limiter
from paceapi.integrations.starlette import PaceMiddleware, limited
from paceapi.testing import FrozenClock


def new_limiter() -> Limiter:
    return Limiter(clock=FrozenClock(), algorithm=FixedWindow())


async def answer(request: Request) -> PlainTextResponse | JSONResponse | StreamingResponse:
    """Answer as the `outcome` parameter says."""
    outcome = request.query_params.get("outcome", "ok")
    if outcome == "returned 401":
        return JSONResponse({"detail": "Wrong password."}, status_code=401)
    if outcome == "raised 401":
        raise HTTPException(status_code=401, detail="Wrong password.")
    if outcome == "not found":
        raise HTTPException(status_code=404)
    if outcome == "told to slow down":
        raise HTTPException(status_code=429)
    if outcome == "broken":
        msg = "the user table is on fire"
        raise RuntimeError(msg)
    if outcome == "streamed 403":

        async def body() -> AsyncIterator[bytes]:
            yield b"no"

        return StreamingResponse(body(), status_code=403)
    return PlainTextResponse("signed in")


def attempt(client: TestClient, outcome: str = "ok") -> int:
    return client.post("/login", params={"outcome": outcome}).status_code


def decorated(
    limiter: Limiter, rate: str = "2/minute", failures: set[int] | None = None
) -> Starlette:
    login = limited(limiter, rate, count="failures", failures=failures)(answer)
    return Starlette(routes=[Route("/login", login, methods=["POST"])])


def behind_middleware(
    limiter: Limiter, rate: str = "2/minute", failures: set[int] | None = None
) -> Starlette:
    counting = Middleware(
        PaceMiddleware, limiter=limiter, limit=rate, count="failures", failures=failures
    )
    return Starlette(routes=[Route("/login", answer, methods=["POST"])], middleware=[counting])


type Make = Callable[..., Starlette]
"""Either of the two ways to put the limit on the app, called with the same arguments."""

APPS: list[Make] = [decorated, behind_middleware]
IDS = ["decorator", "middleware"]


@pytest.mark.parametrize("make", APPS, ids=IDS)
def test_successes_count_nothing(make: Make) -> None:
    with TestClient(make(new_limiter())) as client:
        assert [attempt(client) for _ in range(10)] == [200] * 10
        assert [attempt(client, "raised 401") for _ in range(2)] == [401, 401]


@pytest.mark.parametrize("make", APPS, ids=IDS)
def test_a_failure_counts_whether_it_is_returned_or_raised(make: Make) -> None:
    with TestClient(make(new_limiter())) as client:
        codes = [attempt(client, "returned 401"), attempt(client, "raised 401"), attempt(client)]
        again = client.post("/login")
    assert codes == [401, 401, 429]  # two failures, and the caller is out
    assert again.headers["retry-after"] == "60"  # being turned away added nothing


@pytest.mark.parametrize("make", APPS, ids=IDS)
def test_a_streamed_response_is_judged_by_its_status(make: Make) -> None:
    with TestClient(make(new_limiter())) as client:
        assert [attempt(client, "streamed 403") for _ in range(3)] == [403, 403, 429]


@pytest.mark.parametrize("make", APPS, ids=IDS)
def test_which_statuses_are_failures_can_be_said(make: Make) -> None:
    app = make(new_limiter(), "2/minute", {401})
    with TestClient(app) as client:
        assert [attempt(client, "not found") for _ in range(4)] == [404] * 4
        assert [attempt(client, "raised 401") for _ in range(3)] == [401, 401, 429]


@pytest.mark.parametrize("make", APPS, ids=IDS)
def test_an_error_nobody_handled_is_a_failure_of_status_500(make: Make) -> None:
    with TestClient(make(new_limiter()), raise_server_exceptions=False) as client:
        assert [attempt(client, "broken") for _ in range(3)] == [500, 500, 429]


@pytest.mark.parametrize("make", APPS, ids=IDS)
def test_being_told_to_slow_down_is_not_a_failure_unless_it_is_listed(
    make: Make,
) -> None:
    with TestClient(make(new_limiter())) as client:
        assert [attempt(client, "told to slow down") for _ in range(4)] == [429] * 4
        assert attempt(client) == 200  # none of those was held against the caller
    listed = make(new_limiter(), "2/minute", {429})
    with TestClient(listed) as client:
        codes = [attempt(client, "told to slow down") for _ in range(2)]
        assert (codes, attempt(client)) == ([429, 429], 429)  # the third is our own 429


def test_an_error_passes_through_a_middleware_that_counts_nothing() -> None:
    app = Starlette(
        routes=[Route("/login", answer, methods=["POST"])],
        middleware=[Middleware(PaceMiddleware, limiter=new_limiter())],
    )
    with TestClient(app) as client, pytest.raises(RuntimeError, match="on fire"):
        attempt(client, "broken")


def test_the_headers_say_how_many_failures_are_left() -> None:
    with TestClient(behind_middleware(new_limiter(), "3/minute")) as client:
        first = client.post("/login")
        attempt(client, "returned 401")
        later = client.post("/login")
    assert (first.headers["x-ratelimit-limit"], first.headers["x-ratelimit-remaining"]) == (
        "3",
        "3",
    )
    assert later.headers["x-ratelimit-remaining"] == "2"


def test_a_limit_on_everything_and_one_on_failures_can_sit_on_one_endpoint() -> None:
    limiter = new_limiter()
    everything = limited(limiter, "3/minute", scope="everything")
    failed = limited(limiter, "2/minute", count="failures", scope="failures")
    login = failed(everything(answer))
    with TestClient(Starlette(routes=[Route("/login", login, methods=["POST"])])) as client:
        codes = [attempt(client) for _ in range(6)]
        # Being turned away by the other limit is not a failure: after a minute's worth of
        # refusals the caller has both failures left.
        assert codes == [200, 200, 200, 429, 429, 429]
    left = asyncio.run(limiter.hit("ip:testclient", "2/minute", cost=0, scope="failures"))
    assert left.remaining == 2


def test_mistakes_in_the_option_are_refused_when_the_limit_is_made() -> None:
    limiter = new_limiter()
    with pytest.raises(ValueError, match="count must be 'all' or 'failures'"):
        limited(limiter, "3/minute", count="errors")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
    with pytest.raises(ValueError, match="failures only means something"):
        limited(limiter, "3/minute", failures={401})
    with pytest.raises(ValueError, match="400 to 599"):
        PaceMiddleware(answer, limiter=limiter, limit="3/minute", count="failures", failures={302})  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
