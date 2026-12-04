"""Counting only failures in a Starlette app, where every response's status can be seen."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send

from paceapi import FixedWindow, Limiter, TokenBucket
from paceapi.integrations.starlette import RateLimitMiddleware
from paceapi.testing import FrozenClock
from tests.integrations.moments import ADDRESS, CrossesTheMinute, give_up, served

SCOPE = "logins"


def new_limiter() -> Limiter:
    return Limiter(clock=FrozenClock(), algorithm=FixedWindow())


RAISED: dict[str, Exception] = {
    "raised 401": HTTPException(status_code=401, detail="Wrong password."),
    "bad request": HTTPException(status_code=400),
    "not found": HTTPException(status_code=404),
    "told to slow down": HTTPException(status_code=429),
    "broken": RuntimeError("the user table is on fire"),
    "gone away": ClientDisconnect(),
}


async def answer(request: Request) -> Response:
    """Answer as the `outcome` parameter says."""
    outcome = request.query_params.get("outcome", "ok")
    if outcome in RAISED:
        raise RAISED[outcome]
    if outcome == "returned 401":
        return JSONResponse({"detail": "Wrong password."}, status_code=401)
    if outcome.startswith("streamed 403"):

        async def body() -> AsyncIterator[bytes]:
            yield b"no"
            if outcome.endswith("that breaks"):
                msg = "the stream broke"
                raise RuntimeError(msg)

        return StreamingResponse(body(), status_code=403)
    return PlainTextResponse("signed in")


def attempt(client: TestClient, outcome: str = "ok") -> int:
    return client.post("/login", params={"outcome": outcome}).status_code


def left(limiter: Limiter, rate: str = "2/minute", caller: str = "ip:testclient") -> int:
    """How many failures the caller has left, asked without counting anything."""
    return asyncio.run(limiter.hit(caller, rate, cost=0, scope=SCOPE)).remaining


type Endpoint = Callable[[Request], Awaitable[Response]]


def decorated(
    limiter: Limiter,
    rate: str = "2/minute",
    failures: set[int] | None = None,
    *,
    endpoint: Endpoint = answer,
    cost: int = 1,
) -> Starlette:
    counting = limiter.limited(rate, count="failures", failures=failures, cost=cost, scope=SCOPE)
    return Starlette(routes=[Route("/login", counting(endpoint), methods=["POST"])])


def behind_middleware(
    limiter: Limiter,
    rate: str = "2/minute",
    failures: set[int] | None = None,
    *,
    endpoint: Endpoint = answer,
    cost: int = 1,
) -> Starlette:
    counting = Middleware(
        RateLimitMiddleware,
        limiter=limiter,
        rates=rate,
        count="failures",
        failures=failures,
        cost=cost,
        scope=SCOPE,
    )
    return Starlette(routes=[Route("/login", endpoint, methods=["POST"])], middleware=[counting])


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


@pytest.mark.parametrize("make", APPS, ids=IDS)
def test_a_status_of_400_is_the_first_that_is_a_failure(make: Make) -> None:
    with TestClient(make(new_limiter())) as client:
        assert [attempt(client, "bad request") for _ in range(3)] == [400, 400, 429]


@pytest.mark.parametrize("make", APPS, ids=IDS)
def test_a_failure_is_counted_before_the_response_leaves(make: Make) -> None:
    # A caller who sends the next guess the moment an answer arrives must find the last one
    # counted, even while the app is still busy with that answer's background work.
    limiter = new_limiter()
    found: list[int] = []

    async def note_what_is_left() -> None:
        counted = await limiter.hit("ip:testclient", "2/minute", cost=0, scope=SCOPE)
        found.append(counted.remaining)

    async def refuse(request: Request) -> Response:
        return JSONResponse({}, status_code=401, background=BackgroundTask(note_what_is_left))

    with TestClient(make(limiter, endpoint=refuse)) as client:
        assert client.post("/login").status_code == 401
    assert found == [1]


@pytest.mark.anyio
async def test_the_middleware_counts_a_failure_before_any_of_the_response_is_sent() -> None:
    limiter = new_limiter()
    app = behind_middleware(limiter)
    found: list[int] = []

    async def outside(scope: Scope, receive: Receive, send: Send) -> None:
        """Stand where the server does, and look at the count as the response starts."""

        async def noting(message: Message) -> None:
            if message["type"] == "http.response.start":
                counted = await limiter.hit(ADDRESS, "2/minute", cost=0, scope=SCOPE)
                found.append(counted.remaining)
            await send(message)

        await app(scope, receive, noting)

    async with served(outside) as client:
        response = await client.post("/login", params={"outcome": "returned 401"})
    assert (response.status_code, found) == (401, [1])


@pytest.mark.parametrize("make", APPS, ids=IDS)
def test_a_failure_whose_body_then_breaks_is_counted_once(make: Make) -> None:
    with TestClient(make(new_limiter()), raise_server_exceptions=False) as client:
        assert attempt(client, "streamed 403 that breaks") == 403
        assert attempt(client, "raised 401") == 401  # one failure was counted, not two
        assert attempt(client) == 429


@pytest.mark.parametrize("make", APPS, ids=IDS)
def test_a_failure_that_costs_more_than_is_left_is_counted_all_the_same(make: Make) -> None:
    limiter = new_limiter()
    with TestClient(make(limiter, "3/minute", cost=2)) as client:
        # The second failure costs two with one left. It is counted in full, so the caller
        # is out, where a cost that had to fit would have left one and let the third in.
        assert [attempt(client, "raised 401") for _ in range(3)] == [401, 401, 429]


@pytest.mark.parametrize("make", APPS, ids=IDS)
def test_the_limits_own_429_is_never_a_failure_even_where_429_is_listed(make: Make) -> None:
    # A token bucket makes a caller wait longer for everything counted against them, so a
    # refusal that counted would show in the next one's Retry-After.
    limiter = Limiter(clock=FrozenClock(), algorithm=TokenBucket())
    with TestClient(make(limiter, "2/minute", {401, 429})) as client:
        assert [attempt(client, "raised 401") for _ in range(2)] == [401, 401]
        refused = [client.post("/login") for _ in range(4)]
    assert [response.status_code for response in refused] == [429] * 4
    assert [response.headers["retry-after"] for response in refused] == ["30"] * 4


@pytest.mark.parametrize("make", APPS, ids=IDS)
def test_a_caller_who_goes_away_has_not_failed(make: Make) -> None:
    limiter = new_limiter()
    with TestClient(make(limiter), raise_server_exceptions=False) as client:
        for _ in range(3):
            attempt(client, "gone away")
    assert left(limiter) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("make", APPS, ids=IDS)
async def test_a_request_that_is_cancelled_is_not_a_failure(make: Make) -> None:
    limiter = new_limiter()
    running = asyncio.Event()

    async def hang(request: Request) -> Response:
        running.set()
        await asyncio.Event().wait()
        raise AssertionError

    await give_up(make(limiter, endpoint=hang), "/login", running)
    counted = await limiter.hit(ADDRESS, "2/minute", cost=0, scope=SCOPE)
    assert counted.remaining == 2


@pytest.mark.parametrize("make", APPS, ids=IDS)
@pytest.mark.parametrize(("cost", "then_left"), [(0, 3), (1, 3), (2, 2)])
def test_a_unit_counted_while_looking_is_not_counted_again(
    make: Make, cost: int, then_left: int
) -> None:
    # For a caller at the limit the look asks twice. If the minute ends in between, the
    # second question has counted one unit and let the caller in. A failure then counts
    # for the rest of its cost, if there is any, and no more.
    clock = CrossesTheMinute()
    limiter = Limiter(clock=clock, algorithm=FixedWindow())
    asyncio.run(limiter.hit("ip:testclient", "4/minute", cost=4, scope=SCOPE))
    with TestClient(make(limiter, "4/minute", cost=cost)) as client:
        assert attempt(client) == 429
        clock.cross_after(1)
        assert attempt(client, "raised 401") == 401
    assert left(limiter, "4/minute") == then_left


def test_an_error_passes_through_a_middleware_that_counts_nothing() -> None:
    app = Starlette(
        routes=[Route("/login", answer, methods=["POST"])],
        middleware=[Middleware(RateLimitMiddleware, limiter=new_limiter())],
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


@pytest.mark.parametrize("failures", [None, {429}], ids=["any error", "429 listed"])
def test_a_limit_on_everything_and_one_on_failures_can_sit_on_one_endpoint(
    failures: set[int] | None,
) -> None:
    limiter = new_limiter()
    everything = limiter.limited("3/minute", scope="everything")
    failed = limiter.limited("2/minute", count="failures", failures=failures, scope=SCOPE)
    login = failed(everything(answer))
    with TestClient(Starlette(routes=[Route("/login", login, methods=["POST"])])) as client:
        codes = [attempt(client) for _ in range(6)]
        # Being turned away by the other limit is not a failure, even where a 429 is: after
        # a minute's worth of refusals the caller has both failures left.
        assert codes == [200, 200, 200, 429, 429, 429]
    assert left(limiter) == 2


def test_mistakes_in_the_option_are_refused_when_the_limit_is_made() -> None:
    limiter = new_limiter()
    with pytest.raises(ValueError, match="count must be 'all' or 'failures'"):
        limiter.limited("3/minute", count="errors")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="failures only means something"):
        limiter.limited("3/minute", failures={401})
    with pytest.raises(ValueError, match="400 to 599"):
        RateLimitMiddleware(
            answer,  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
            limiter=limiter,
            rates="3/minute",
            count="failures",
            failures={302},
        )
    with pytest.raises(TypeError, match="count='failures' needs rates"):
        RateLimitMiddleware(answer, limiter=limiter, count="failures")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
