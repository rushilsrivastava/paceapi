"""How long a place is held, and what lets it go: found by the review of the concurrency limit.

Every request here is made as a server makes it, in a task of its own, so that a place
let go when the request's task ends is seen by these tests as well.
"""

import asyncio
import copy
import inspect
import time
from collections.abc import AsyncIterator, Callable
from typing import cast

import pytest
from fastapi import Depends, FastAPI, params
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Scope

from paceapi import Cache, ConcurrencyLimit
from paceapi.integrations._places import Sent, at_the_latest
from paceapi.integrations.starlette import ConcurrencyLimitMiddleware
from paceapi.testing import FrozenClock

pytestmark = pytest.mark.anyio


class Served:
    """One request, made as a server makes it: in a task of its own."""

    def __init__(self, app: ASGIApp, path: str, **headers: str) -> None:
        self.status: int | None = None
        self.sent: dict[str, str] = {}
        self.pieces = 0
        scope: Scope = {
            "type": "http",
            "method": "GET",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(name.lower().encode(), value.encode()) for name, value in headers.items()],
            "client": ("203.0.113.7", 1),
            "server": ("test", 80),
            "scheme": "http",
            "http_version": "1.1",
            "root_path": "",
        }
        self.task: asyncio.Future[None] = asyncio.ensure_future(
            app(scope, self._receive, self._send)
        )

    async def _receive(self) -> Message:
        await asyncio.Event().wait()  # the client says nothing more, and stays
        raise AssertionError

    async def _send(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.sent = {name.decode(): value.decode() for name, value in message["headers"]}
        else:
            self.pieces += 1

    async def over(self) -> BaseException | None:
        (ended,) = await asyncio.gather(self.task, return_exceptions=True)
        await asyncio.sleep(0)  # whatever is done when a request's task has ended
        return ended


async def until(what: Callable[[], bool]) -> None:
    for _ in range(500):
        if what():
            return
        await asyncio.sleep(0.001)
    pytest.fail("it never came about")


async def test_a_revalidation_answered_304_lets_its_place_go() -> None:
    # @ns.response above @limit.held(), the order held()'s own docstring speaks of. A
    # browser asks again with the ETag it has, after what was kept has run out: the
    # endpoint is called, its response is found unchanged, and a 304 built afresh is
    # sent in its place. The response the place rode on is never sent.
    clock = FrozenClock()
    pages = Cache(clock=clock).namespace("pages", ttl=60)
    limit, app = ConcurrencyLimit(2), FastAPI()

    @app.get("/report")
    @pages.response("report", shared=True)
    @limit.held()
    async def report() -> Response:
        return JSONResponse({"ok": 1})

    first = Served(app, "/report")
    assert await first.over() is None
    for _ in range(3):
        clock.advance(61)
        again = Served(app, "/report", **{"If-None-Match": first.sent["etag"]})
        assert await again.over() is None
        assert again.status == 304  # and not, the third time, 503 for ever after
        assert limit.in_flight == 0


def closing_early(dependency: Callable[..., object]) -> params.Depends:
    """A dependency that closes before the response is sent, on every FastAPI supported."""
    if "scope" in inspect.signature(Depends).parameters:
        return cast("params.Depends", Depends(dependency, scope="function"))
    # Before 0.118 every dependency that yields closes then.
    return cast("params.Depends", Depends(dependency))


async def test_a_dependency_that_fails_as_it_closes_does_not_keep_the_place() -> None:
    limit, app = ConcurrencyLimit(2), FastAPI()

    async def session() -> AsyncIterator[str]:
        yield "db"
        msg = "the commit failed"
        raise RuntimeError(msg)

    @app.get("/export", dependencies=[closing_early(session)])
    @limit.held()
    async def export() -> Response:
        return PlainTextResponse("ok")

    for _ in range(3):
        ended = await Served(app, "/export").over()
        assert isinstance(ended, RuntimeError)
        assert limit.in_flight == 0


async def test_a_request_cancelled_as_a_dependency_closes_does_not_keep_the_place() -> None:
    limit, app = ConcurrencyLimit(2), FastAPI()
    closing = asyncio.Event()

    async def session() -> AsyncIterator[str]:
        yield "db"
        closing.set()
        await asyncio.Event().wait()  # a commit that is slow, as the server shuts down

    @app.get("/export", dependencies=[closing_early(session)])
    @limit.held()
    async def export() -> Response:
        return PlainTextResponse("ok")

    request = Served(app, "/export")
    await closing.wait()
    request.task.cancel()
    assert isinstance(await request.over(), asyncio.CancelledError)
    assert limit.in_flight == 0


async def test_blocks_that_switch_the_limit_off_may_overlap() -> None:
    # As Cache.disabled() allows, and says so. Here the limit comes back on inside the
    # second block, and is left off for good when both are over.
    limit = ConcurrencyLimit(1)
    first_in, second_in, first_out = asyncio.Event(), asyncio.Event(), asyncio.Event()
    seen: list[bool] = []

    async def first() -> None:
        with limit.disabled():
            first_in.set()
            await second_in.wait()
        first_out.set()

    async def second() -> None:
        await first_in.wait()
        with limit.disabled():
            second_in.set()
            await first_out.wait()
            seen.append(limit.enabled)

    await asyncio.gather(first(), second())
    assert seen == [False]
    assert limit.enabled


def test_what_stands_in_for_a_response_says_what_kind_it_is() -> None:
    # `media_type` is found on Response itself, so the read never reaches the response
    # inside unless it is put there.
    assert Sent(JSONResponse({}), lambda: None).media_type == "application/json"
    assert Sent(HTMLResponse(""), lambda: None).media_type == "text/html"
    assert Sent(HTMLResponse("", status_code=201), lambda: None).status_code == 201


def test_what_stands_in_for_a_response_can_be_asked_about_before_it_has_one() -> None:
    # As when it is copied: made without its response, and asked what it has.
    blank = Sent.__new__(Sent)
    assert not hasattr(blank, "body")
    again = copy.copy(Sent(PlainTextResponse("x"), lambda: None))
    assert again.body == b"x"


def test_a_response_that_is_dropped_unsent_lets_its_place_go() -> None:
    # Nothing sent it and no task is running: it is let go when nobody has it any more.
    done: list[int] = []
    standing_in = Sent(PlainTextResponse("x"), lambda: done.append(1))
    assert done == []
    del standing_in
    assert done == [1]


async def test_a_request_cancelled_while_its_endpoint_runs_lets_its_place_go() -> None:
    # Stops: `except BaseException` in the wrapper becoming `except Exception`.
    limit, app = ConcurrencyLimit(1), FastAPI()
    inside = asyncio.Event()

    @app.get("/slow")
    @limit.held()
    async def slow() -> Response:
        inside.set()
        await asyncio.Event().wait()
        return PlainTextResponse("never")

    request = Served(app, "/slow")
    await inside.wait()
    assert limit.in_flight == 1
    request.task.cancel()
    assert isinstance(await request.over(), asyncio.CancelledError)
    assert limit.in_flight == 0


async def test_a_request_cancelled_while_its_response_is_sent_lets_its_place_go() -> None:
    # Stops: the `finally` in Sent.__call__ becoming "on success, or on an Exception".
    limit, app = ConcurrencyLimit(1), FastAPI()

    @app.get("/stream")
    @limit.held()
    async def stream() -> StreamingResponse:
        async def body() -> AsyncIterator[bytes]:
            yield b"some"
            await asyncio.Event().wait()

        return StreamingResponse(body())

    request = Served(app, "/stream")
    await until(lambda: request.pieces == 1)
    assert limit.in_flight == 1
    request.task.cancel()
    assert isinstance(await request.over(), asyncio.CancelledError)
    assert limit.in_flight == 0


async def test_the_middleware_lets_its_place_go_when_the_request_is_cancelled() -> None:
    # Stops: the `finally` in ConcurrencyLimitMiddleware.__call__ becoming `except Exception`.
    limit = ConcurrencyLimit(1)
    inside = asyncio.Event()

    async def slow(request: Request) -> Response:
        inside.set()
        await asyncio.Event().wait()
        return PlainTextResponse("never")

    app = Starlette(
        routes=[Route("/slow", slow)],
        middleware=[Middleware(ConcurrencyLimitMiddleware, limit=limit)],
    )
    request = Served(app, "/slow")
    await inside.wait()
    assert limit.in_flight == 1
    request.task.cancel()
    assert isinstance(await request.over(), asyncio.CancelledError)
    assert limit.in_flight == 0


async def test_the_middleware_takes_a_key_of_nothing_but_spaces_for_nobody() -> None:
    # Stops: `if not named or not named.strip()` losing its second half.
    limit = ConcurrencyLimit(1)
    seen: list[int] = []

    async def page(request: Request) -> Response:
        seen.append(limit.in_flight)
        return PlainTextResponse("ok")

    def blank(connection: HTTPConnection) -> str:
        return "   "

    app = Starlette(
        routes=[Route("/", page)],
        middleware=[
            Middleware(ConcurrencyLimitMiddleware, limit=limit, key=blank, on_missing_key="skip")
        ],
    )
    assert await Served(app, "/").over() is None
    assert seen == [0]
    assert vars(limit)["_pools"] == {}


async def test_a_limit_that_was_off_is_still_off_after_a_block() -> None:
    # Stops: disabled() putting back True instead of what it found.
    limit = ConcurrencyLimit(1, enabled=False)
    with limit.disabled():
        assert not limit.enabled
    assert not limit.enabled


async def test_a_place_handed_over_in_the_turn_its_wait_runs_out_is_kept() -> None:
    # The branch's test of this name takes either outcome, and in practice sees the wait
    # run out first: with the place dropped on that path it still passes, and only the
    # seeded stress notices. Here the loop is stalled past both moments, so that the
    # place is let go and the wait runs out in one turn of the loop, the place first.
    loop = asyncio.get_running_loop()
    limit = ConcurrencyLimit(1, wait=0.05)
    held = await limit.acquire()
    assert held is not None
    began = loop.time()
    late = asyncio.create_task(limit.acquire())
    await asyncio.sleep(0)
    loop.call_at(began + 0.03, time.sleep, 0.04)
    loop.call_at(began + 0.045, held.release)
    place = await late
    assert place is not None
    assert limit.in_flight == 1
    place.release()
    assert limit.in_flight == 0
    assert vars(limit)["_pools"] == {}


async def test_someone_who_leaves_a_line_that_is_gone_takes_nothing_from_who_came_after() -> None:
    # Stops: a key being forgotten again by whoever leaves a line, without a look at
    # whether the line is still the key's (as 8e0f39a's _forget had to check).
    limit = ConcurrencyLimit(1, wait=30)
    held = await limit.acquire("ada")
    assert held is not None
    gone = asyncio.create_task(limit.acquire("ada"))
    await asyncio.sleep(0)
    gone.cancel()  # stopped waiting, and has not yet run to leave the line
    held.release()  # passes them over: nobody holds a place, and the key is forgotten
    again = await limit.acquire("ada")  # the key's one place, counted afresh
    assert again is not None
    with pytest.raises(asyncio.CancelledError):
        await gone  # leaves the old line now
    late = asyncio.create_task(limit.acquire("ada"))
    await asyncio.sleep(0)
    assert not late.done()  # the place is still held, and still counted
    assert limit.in_flight == 1
    again.release()
    last = await late
    assert last is not None
    last.release()
    assert limit.in_flight == 0
    assert vars(limit)["_pools"] == {}


class Unsendable(Response):
    """A response whose sending fails, or never ends."""

    def __init__(self, how: str) -> None:
        super().__init__(b"")
        self._how = how

    async def __call__(self, scope: Scope, receive: object, send: object) -> None:
        if self._how == "fails":
            msg = "the connection dropped"
            raise RuntimeError(msg)
        await asyncio.Event().wait()


async def test_a_place_is_let_go_as_soon_as_the_sending_is_over_however_it_ends() -> None:
    # At once, and not only when the request's task ends or the response is forgotten:
    # here the task goes on, and the response is still in hand.
    done: list[str] = []
    failing = Sent(Unsendable("fails"), lambda: done.append("failed"))
    with pytest.raises(RuntimeError, match="the connection dropped"):
        await failing({"type": "http"}, None, None)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    assert done == ["failed"]
    hanging = Sent(Unsendable("hangs"), lambda: done.append("cancelled"))
    sending = asyncio.ensure_future(hanging({"type": "http"}, None, None))  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    await asyncio.sleep(0)
    sending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sending
    assert done == ["failed", "cancelled"]
    assert failing is not None  # both still in hand: neither was let go by being forgotten
    assert hanging is not None


async def test_a_place_is_let_go_when_its_task_ends_and_only_if_it_was_not_before() -> None:
    # A task that serves many requests, as a test does, or a worker: each place is let
    # go once, and nothing of it is left on the task to be let go again at its end.
    let_go: list[str] = []

    async def sent() -> None:
        over = at_the_latest(lambda: let_go.append("sent"))
        over()

    async def never_sent() -> None:
        at_the_latest(lambda: let_go.append("never sent"))

    await asyncio.ensure_future(sent())
    await asyncio.sleep(0)  # whatever is done when a task has ended
    assert let_go == ["sent"]
    await asyncio.ensure_future(never_sent())
    await asyncio.sleep(0)
    assert let_go == ["sent", "never sent"]


def test_a_limit_is_switched_with_true_or_false_and_nothing_else() -> None:
    limit = ConcurrencyLimit(1)
    limit.enabled = False
    assert not limit.enabled
    with pytest.raises(TypeError, match="enabled must be True or False"):
        limit.enabled = "yes"  # type: ignore[assignment]  # pyright: ignore[reportAttributeAccessIssue]  # ty: ignore[invalid-assignment]
    assert not limit.enabled
