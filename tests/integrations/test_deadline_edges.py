"""Deadlines at their edges: found by the review of the deadline slice.

This module's annotations are postponed, as most apps' are, which one of its tests needs.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING, Annotated

import pytest
from fastapi import Depends, FastAPI, Header
from fastapi.testclient import TestClient
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.websockets import WebSocket

from paceapi import Limiter
from paceapi._deadlines import under
from paceapi.integrations.starlette import DeadlineMiddleware
from paceapi.traffic.deadline import Deadline
from tests.integrations.test_held_places import asking
from tests.ratelimit.failing import HungStore, Seen
from tests.ratelimit.test_deadlines import stopped_at_the_store
from tests.ratelimit.test_timeouts import Prompt

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable

    from starlette.requests import Request

pytestmark = pytest.mark.anyio


def under_the_middleware(endpoint: object, seconds: float) -> Starlette:
    return Starlette(
        routes=[Route("/", endpoint)],  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
        middleware=[Middleware(DeadlineMiddleware, deadline=Deadline(seconds))],
    )


async def test_an_app_that_answers_after_its_time_is_up_is_not_heard() -> None:
    # It caught the cancellation and carried on. Its caller is told 504 all the same,
    # once the app has let go: what it then sends is dropped, and is no error.
    async def stubborn(request: Request) -> Response:
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(0.05)
        return PlainTextResponse("carried on")

    (answer,) = await asking(under_the_middleware(stubborn, 0.02), "/")
    assert answer.status_code == 504
    assert answer.json() == {"detail": "The request took longer than its deadline of 0.02 seconds."}


async def streamed() -> Response:
    async def body() -> AsyncIterator[bytes]:
        yield b"x"

    return StreamingResponse(body())


async def whole() -> Response:
    return PlainTextResponse("x")


@pytest.mark.parametrize("made_as", [streamed, whole])
async def test_a_response_that_starts_in_the_turn_its_time_is_up_is_too_late(
    made_as: Callable[[], Awaitable[Response]],
) -> None:
    # Late by the clock is late, whichever comes first when the loop lets go: the timer
    # that says so, or the endpoint with its answer.
    async def endpoint(request: Request) -> Response:
        loop = asyncio.get_running_loop()
        made: asyncio.Future[None] = loop.create_future()

        def a_slow_turn_of_the_loop() -> None:
            time.sleep(0.03)  # the deadline passes while the answer is already there
            made.set_result(None)

        loop.call_soon(a_slow_turn_of_the_loop)
        await made
        return await made_as()

    (answer,) = await asking(under_the_middleware(endpoint, 0.02), "/")
    assert answer.status_code == 504


async def test_an_endpoint_that_held_the_loop_past_its_time_answers_late_as_itself() -> None:
    # A 504 stands in for an endpoint that was stopped. This one never let the loop go,
    # so it could not be: its work is done and its answer is its own, as is that of an
    # endpoint that catches the cancellation. Told 504, its caller would ask again for
    # what has been done.
    app, quick = FastAPI(), Deadline(0.02)

    @app.get("/")
    @quick.enforced()
    async def endpoint() -> str:
        time.sleep(0.03)  # noqa: ASYNC251 - a held loop is what this is about
        return "done"

    (answer,) = await asking(app, "/")
    assert (answer.status_code, answer.json()) == (200, "done")


async def test_a_deadline_that_is_over_says_nothing_of_a_store_asked_later() -> None:
    store, seen = HungStore(), Seen()
    limiter = Limiter(store, store_timeout=30, observers=[seen])
    begun: list[asyncio.Task[object]] = []

    async def request() -> None:
        async with asyncio.timeout(0.01) as running:
            with under(running):
                begun.append(asyncio.ensure_future(limiter.hit("poll", "5/minute")))
                await asyncio.Event().wait()

    with pytest.raises(TimeoutError):
        await request()
    await asyncio.sleep(0.2)  # the request is long over, and its 504 sent
    begun[0].cancel()  # for a reason of its own: the app is shutting down, say
    await asyncio.gather(*begun, return_exceptions=True)
    assert seen.errors == []


def test_the_lifespan_has_no_deadline() -> None:
    log: list[str] = []

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncGenerator[None]:
        log.append("up")
        try:
            yield
        except BaseException as error:
            log.append(type(error).__name__)
            raise
        log.append("down")

    async def quick(request: Request) -> Response:
        await asyncio.sleep(0.03)  # the app has been up for longer than a request has
        return PlainTextResponse("made")

    app = Starlette(
        routes=[Route("/", quick)],
        lifespan=lifespan,
        middleware=[Middleware(DeadlineMiddleware, deadline=Deadline(0.02))],
    )
    with TestClient(app) as client:
        assert client.get("/").status_code == 504
        time.sleep(0.03)
        assert log == ["up"]
    assert log == ["up", "down"]


async def test_the_request_finding_out_that_its_deadline_stops_starts_a_rest() -> None:
    store = HungStore()
    limiter = Limiter(store, store_timeout=30, store_cooldown=30)
    for _ in range(3):
        await stopped_at_the_store(limiter)
    await stopped_at_the_store(limiter)  # in doubt: this one found out, and was stopped too
    assert store.calls == 4
    async with asyncio.timeout(1):
        decision = await limiter.hit("user:1", "5/minute")  # so the store is being left alone
    assert decision.allowed
    assert store.calls == 4


class Report(BaseModel):
    month: str
    pages: int


async def reader(x_reader: Annotated[str, Header()] = "nobody") -> str:
    return x_reader


postponed = FastAPI()


@postponed.get("/reports/{month}")
@Deadline(5).enforced()
async def report(month: str, who: Annotated[str, Depends(reader)], pages: int = 3) -> Report:
    return Report(month=f"{month} for {who}", pages=pages)


# The newest FastAPI reads through a wrapper by itself. The oldest this supports does not,
# and there this fails without the signature the decorator gives its wrapper.
def test_fastapi_reads_an_endpoint_whose_annotations_are_text() -> None:
    with TestClient(postponed) as client:
        answer = client.get("/reports/2026-11?pages=7", headers={"X-Reader": "grace"})
        assert answer.json() == {"month": "2026-11 for grace", "pages": 7}
        described = client.get("/openapi.json").json()["paths"]["/reports/{month}"]["get"]
    assert [each["name"] for each in described["parameters"]] == ["month", "pages", "x-reader"]
    schema = described["responses"]["200"]["content"]["application/json"]["schema"]
    assert schema == {"$ref": "#/components/schemas/Report"}


class Yields:
    async def __call__(self) -> AsyncIterator[bytes]:
        yield b""


class Mine(WebSocket):
    pass


async def a_websocket_of_my_own(websocket: Mine) -> None: ...


@pytest.mark.parametrize(
    ("endpoint", "message"),
    [
        (Yields(), "Yields\\(\\) yields its response"),
        (a_websocket_of_my_own, "a_websocket_of_my_own\\(\\) is a WebSocket endpoint"),
    ],
)
def test_what_else_cannot_be_given_a_deadline_is_refused(endpoint: object, message: str) -> None:
    with pytest.raises(TypeError, match=message):
        Deadline(1).enforced()(endpoint)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def fail() -> None:
    msg = "a test that failed"
    raise RuntimeError(msg)


def test_a_block_that_fails_switches_the_deadline_back_on() -> None:
    deadline = Deadline(1)
    with pytest.raises(RuntimeError, match="a test that failed"), deadline.disabled():
        fail()
    assert deadline.enabled


async def test_a_loop_that_was_held_up_past_a_deadline_is_not_held_against_the_store() -> None:
    # The store answered in five milliseconds. Something else held the loop for longer
    # than the request had, and when it let go the deadline's timer was first: the call
    # is cancelled, but not because the store was slow.
    store, seen = Prompt(0.005), Seen()
    limiter = Limiter(store, store_timeout=30, observers=[seen])
    loop = asyncio.get_running_loop()

    async def request() -> None:
        async with asyncio.timeout(0.02) as running:
            with under(running):
                loop.call_soon(time.sleep, 0.25)
                await limiter.hit("user:1", "5/minute")

    for _ in range(3):
        with pytest.raises(TimeoutError):
            await request()
    assert seen.errors == []
