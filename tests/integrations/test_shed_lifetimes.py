"""How long a request is in flight for `LoadSheddingMiddleware`, and what is not counted."""

import asyncio
from collections.abc import AsyncIterator

import pytest
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.middleware import Middleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocket

from paceapi.integrations.starlette import LoadSheddingMiddleware
from paceapi.traffic.shed import LoadShedder
from tests.integrations.test_held_places import Door, asking, until

CLASSES = {"anonymous": 0.5, "free": 0.8}


def plan(connection: HTTPConnection) -> str | None:
    return connection.headers.get("x-plan")


@pytest.mark.anyio
async def test_a_streamed_response_is_in_flight_until_its_last_piece() -> None:
    # M12: a place let go when the response starts.
    shedder, door = LoadShedder(CLASSES, max_in_flight=4), Door()

    async def page(request: Request) -> Response:
        async def pieces() -> AsyncIterator[bytes]:
            yield b"first"
            await door.through()
            yield b"last"

        return StreamingResponse(pieces())

    app = Starlette(
        routes=[Route("/", page)],
        middleware=[Middleware(LoadSheddingMiddleware, shedder=shedder, priority=plan)],
    )
    streaming = asyncio.create_task(asking(app, "/"))
    await until(lambda: door.inside == 1)  # its status and first piece have gone out
    assert shedder.in_flight == 1
    door.open.set()
    await streaming
    assert shedder.in_flight == 0


@pytest.mark.anyio
async def test_a_background_task_is_in_flight_until_it_is_done() -> None:
    # M12 again: the work an app does after its response is work all the same.
    shedder, door = LoadShedder(CLASSES, max_in_flight=4), Door()

    async def page(request: Request) -> Response:
        return PlainTextResponse("ok", background=BackgroundTask(door.through))

    app = Starlette(
        routes=[Route("/", page)],
        middleware=[Middleware(LoadSheddingMiddleware, shedder=shedder, priority=plan)],
    )
    answered = asyncio.create_task(asking(app, "/"))
    await until(lambda: door.inside == 1)
    assert shedder.in_flight == 1
    door.open.set()
    await answered
    assert shedder.in_flight == 0


def test_a_websocket_is_not_counted_while_it_is_open() -> None:
    # M1b: the test there is looks once the socket's work is over, when a place taken
    # for it would have been let go again.
    shedder = LoadShedder(CLASSES, max_in_flight=1)
    seen: list[int] = []

    async def echo(websocket: WebSocket) -> None:
        await websocket.accept()
        seen.append(shedder.in_flight)
        await websocket.send_text("hello")
        await websocket.close()

    app = Starlette(
        routes=[WebSocketRoute("/ws", echo)],
        middleware=[Middleware(LoadSheddingMiddleware, shedder=shedder, priority=plan)],
    )
    with TestClient(app) as client, client.websocket_connect("/ws") as websocket:
        assert websocket.receive_text() == "hello"
    assert seen == [0]


def test_switched_off_the_key_is_not_asked() -> None:
    # M2: a key of one's own may be the very thing a test switches shedding off to avoid.
    shedder = LoadShedder(CLASSES, max_in_flight=1)
    asked: list[str] = []

    def noting(connection: HTTPConnection) -> str | None:
        asked.append(connection.url.path)
        return None

    async def page(request: Request) -> Response:
        return PlainTextResponse("ok")

    app = Starlette(
        routes=[Route("/", page)],
        middleware=[Middleware(LoadSheddingMiddleware, shedder=shedder, priority=noting)],
    )
    with TestClient(app) as client:
        with shedder.disabled():
            assert client.get("/").text == "ok"
        assert asked == []
        assert client.get("/").text == "ok"
    assert asked == ["/"]


@pytest.mark.parametrize("option", ["max_lag", "retry_after"])
def test_true_is_not_a_number_of_seconds(option: str) -> None:
    # S7.
    options: dict[str, object] = {"max_in_flight": 1, option: True}
    with pytest.raises(TypeError, match=f"{option} must be a number of seconds"):
        LoadShedder(CLASSES, **options)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def test_a_request_of_no_class_is_admitted_when_every_class_named_is_turned_away() -> None:
    # S18: the tests there are ask this only below full load.
    shedder = LoadShedder({"anonymous": 0.5, "free": 1.0}, max_in_flight=1)
    assert shedder.admit("paid") is not None
    assert shedder.load == 1.0
    assert shedder.admit("free") is None
    assert shedder.admit(None) is not None
    assert shedder.admit() is not None
