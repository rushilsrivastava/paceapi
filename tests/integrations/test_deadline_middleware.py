"""So long to start answering, for a whole app: `DeadlineMiddleware`."""

import asyncio
from collections.abc import AsyncIterator

import pytest
from fastapi import Depends, FastAPI
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocket

from paceapi import Limiter
from paceapi.integrations.starlette import DeadlineMiddleware
from paceapi.traffic.deadline import Deadline
from tests.integrations.test_deadlines import Work
from tests.integrations.test_held_places import asking, until
from tests.ratelimit.failing import HungStore, Seen

pytestmark = pytest.mark.anyio


def a_site(work: Work, deadline: Deadline) -> Starlette:
    async def slow(request: Request) -> Response:
        return PlainTextResponse(await work.wait())

    async def stream(request: Request) -> Response:
        async def body() -> AsyncIterator[bytes]:
            for _ in range(3):
                await asyncio.sleep(0.1)  # 0.3 seconds in all: longer than the deadline
                yield b"x"

        return StreamingResponse(body())

    async def late(request: Request) -> Response:
        await asyncio.sleep(0.03)
        return PlainTextResponse("made")

    async def own(request: Request) -> Response:
        msg = "the database gave up"
        raise TimeoutError(msg)

    async def echo(websocket: WebSocket) -> None:
        await websocket.accept()
        await asyncio.sleep(0.03)  # longer than the deadline, which is not a websocket's
        await websocket.send_text("hello")
        await websocket.close()

    routes = [
        Route("/slow", slow),
        Route("/stream", stream),
        Route("/late", late),
        Route("/own", own),
        WebSocketRoute("/ws", echo),
    ]
    return Starlette(routes=routes, middleware=[Middleware(DeadlineMiddleware, deadline=deadline)])


async def test_an_app_that_has_not_started_to_answer_in_time_is_stopped() -> None:
    work = Work()
    (answer,) = await asking(a_site(work, Deadline(0.02)), "/slow")
    assert answer.status_code == 504
    assert answer.json() == {"detail": "The request took longer than its deadline of 0.02 seconds."}
    assert work.log == ["cancelled"]


async def test_a_response_that_has_started_is_sent_however_long_it_takes() -> None:
    # A deadline with room in it: the response has to start inside it on any machine.
    (answer,) = await asking(a_site(Work(), Deadline(0.25)), "/stream")
    assert (answer.status_code, answer.text) == (200, "xxx")


async def test_a_timeout_of_the_apps_own_is_not_the_deadlines() -> None:
    with pytest.raises(TimeoutError, match="the database gave up"):
        await asking(a_site(Work(), Deadline(30)), "/own")


def test_what_is_not_a_request_has_no_deadline_and_one_switched_off_is_not_enforced() -> None:
    work, deadline = Work(), Deadline(0.01)
    with TestClient(a_site(work, deadline)) as client:
        with client.websocket_connect("/ws") as websocket:
            assert websocket.receive_text() == "hello"
        with deadline.disabled():
            assert client.get("/late").text == "made"
        assert client.get("/late").status_code == 504


async def test_a_limit_whose_store_hangs_is_stopped_and_its_store_put_in_doubt() -> None:
    # The limit is a dependency: it runs before the endpoint, and only a deadline on the
    # whole request is over it. Its store's own timeout is the longer of the two.
    store, seen, app = HungStore(), Seen(), FastAPI()
    limiter = Limiter(store, store_timeout=30, store_cooldown=30, observers=[seen])
    # Long enough that a slow machine still answers a request that is let through in time.
    app.add_middleware(DeadlineMiddleware, deadline=Deadline(0.1))

    @app.get("/limited", dependencies=[Depends(limiter.limit("5/minute"))])
    async def limited() -> str:
        return "made"

    for _ in range(3):
        (answer,) = await asking(app, "/limited")
        assert answer.status_code == 504
    assert [type(event.error) for event in seen.errors] == [TimeoutError] * 3
    # In doubt: the next request finds out, and those after it are let through uncounted.
    finding_out = asyncio.create_task(asking(app, "/limited"))
    await until(lambda: store.calls == 4)  # it has asked the store, and is waiting on it
    (answer,) = await asking(app, "/limited")
    assert (answer.status_code, answer.json()) == (200, "made")
    assert store.calls == 4
    await finding_out


@pytest.mark.parametrize("deadline", [5, "5", Deadline])
def test_a_deadline_is_a_deadline(deadline: object) -> None:
    async def app(scope: object, receive: object, send: object) -> None: ...

    with pytest.raises(TypeError, match="deadline must be a Deadline, such as Deadline\\(5\\)"):
        DeadlineMiddleware(app, deadline=deadline)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
