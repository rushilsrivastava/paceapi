"""Turning away what matters least, for a whole app: `LoadSheddingMiddleware`."""

import asyncio
from typing import Annotated

import pytest
from fastapi import Header
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocket

from paceapi import RequestHeader
from paceapi.errors import PaceError
from paceapi.integrations.starlette import LoadSheddingMiddleware
from paceapi.traffic.exceeded import Overloaded
from paceapi.traffic.shed import LoadShedder
from tests.integrations import postponed_keys
from tests.integrations.test_held_places import Door, asking, until

pytestmark = pytest.mark.anyio

CLASSES = {"anonymous": 0.5, "free": 1.0}


def plan(connection: HTTPConnection) -> str | None:
    """A stand-in for whatever says how much a caller matters: here, a header."""
    return connection.headers.get("x-plan")


def a_site(door: Door, **options: object) -> Starlette:
    async def page(request: Request) -> Response:
        return PlainTextResponse(str(await door.through()))

    async def echo(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text("hello")
        await websocket.close()

    return Starlette(
        routes=[Route("/", page), WebSocketRoute("/ws", echo)],
        middleware=[Middleware(LoadSheddingMiddleware, **options)],  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - passed through as given
    )


async def test_the_class_that_matters_least_is_turned_away_and_the_rest_are_answered() -> None:
    shedder, door = LoadShedder(CLASSES, max_in_flight=4, retry_after=7), Door()
    app = a_site(door, shedder=shedder, priority=plan)
    paid = asyncio.create_task(asking(app, "/", "/", **{"X-Plan": "paid"}))
    await until(lambda: door.inside == 2)
    assert shedder.in_flight == 2  # half of what the process can do
    async with asyncio.timeout(5):  # one that got as far as the app would wait at the door
        (turned_away,) = await asking(app, "/", **{"X-Plan": "anonymous"})
    assert turned_away.status_code == 503
    assert turned_away.headers["retry-after"] == "7"
    assert turned_away.json() == {"detail": "The server is busy. Try again in 7 seconds."}
    assert door.inside == 2  # it never reached the app
    more = asyncio.create_task(asking(app, "/", **{"X-Plan": "free"}))  # not yet turned away
    nobody = asyncio.create_task(asking(app, "/"))  # of no class: never turned away
    await until(lambda: door.inside == 4)
    (full,) = await asking(app, "/", **{"X-Plan": "free"})
    assert full.status_code == 503
    door.open.set()
    async with asyncio.timeout(5):  # one that was let in by mistake waits behind nothing now
        answers = [*await paid, *await more, *await nobody]
    assert [answer.status_code for answer in answers] == [200, 200, 200, 200]
    assert shedder.in_flight == 0
    (now,) = await asking(app, "/", **{"X-Plan": "anonymous"})
    assert now.status_code == 200


async def test_a_request_is_in_flight_until_the_app_is_done_with_it_however_that_ends() -> None:
    shedder = LoadShedder(CLASSES, max_in_flight=4)

    async def broken(request: Request) -> Response:
        msg = f"it broke with {shedder.in_flight} in flight"
        raise RuntimeError(msg)

    app = Starlette(
        routes=[Route("/", broken)],
        middleware=[Middleware(LoadSheddingMiddleware, shedder=shedder, priority=plan)],
    )
    for _ in range(2):
        with pytest.raises(RuntimeError, match="it broke with 1 in flight"):
            await asking(app, "/")
        assert shedder.in_flight == 0


def test_what_is_not_a_request_is_not_counted_and_switched_off_nothing_is() -> None:
    shedder, door = LoadShedder(CLASSES, max_in_flight=1), Door()
    door.open.set()
    with TestClient(a_site(door, shedder=shedder, priority=plan)) as client:
        with client.websocket_connect("/ws") as websocket:
            assert websocket.receive_text() == "hello"
            assert shedder.in_flight == 0
        with shedder.disabled():
            assert client.get("/", headers={"X-Plan": "anonymous"}).text == "1"
    assert shedder.in_flight == 0


async def test_a_header_can_say_what_class_a_request_is() -> None:
    # A digest of the header's value is what the key gives, so the classes are named by
    # a function of one's own: this shows the key is asked, and what it gives is used.
    shedder, door = LoadShedder({"internal": 0.5}, max_in_flight=2), Door()

    async def kind(connection: HTTPConnection) -> str | None:
        return "internal" if await RequestHeader("X-Internal")(connection) else None

    app = a_site(door, shedder=shedder, priority=kind)
    held = asyncio.create_task(asking(app, "/"))
    await until(lambda: door.inside == 1)
    (internal,) = await asking(app, "/", **{"X-Internal": "1"})
    assert internal.status_code == 503
    door.open.set()
    await held


def test_the_error_is_a_503_that_says_when_to_try_again() -> None:
    shedder = LoadShedder(CLASSES, max_in_flight=1, retry_after=0.5)
    error = Overloaded(shedder)
    assert isinstance(error, PaceError)
    assert (error.status_code, error.headers) == (503, {"Retry-After": "1"})
    assert error.detail == "The server is busy. Try again in 1 second."
    assert error.shedder is shedder
    assert Overloaded(shedder, headers={"X-Why": "busy"}).headers == {
        "X-Why": "busy",
        "Retry-After": "1",
    }


def by_tenant(x_tenant: Annotated[str | None, Header()] = None) -> str | None:
    return x_tenant


def numbered(connection: HTTPConnection) -> int:
    return 7


async def test_a_class_that_is_not_text_is_an_error_for_the_request() -> None:
    shedder, door = LoadShedder(CLASSES, max_in_flight=1), Door()
    with pytest.raises(
        TypeError, match="priority gave 7 for LoadSheddingMiddleware, and a class is named by text"
    ):
        await asking(a_site(door, shedder=shedder, priority=numbered), "/")
    assert shedder.in_flight == 0


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"shedder": 10, "priority": plan}, "shedder must be a LoadShedder"),
        ({"shedder": LoadShedder, "priority": plan}, "shedder must be a LoadShedder"),
        (
            {"shedder": LoadShedder(CLASSES, max_lag=1), "priority": "plan"},
            "priority must be a key",
        ),
        (
            {"shedder": LoadShedder(CLASSES, max_lag=1), "priority": by_tenant},
            "by_tenant needs more than the connection",
        ),
        (
            {"shedder": LoadShedder(CLASSES, max_lag=1), "priority": postponed_keys.unread},
            "unread needs more than .* could not be read",
        ),
    ],
)
def test_options_that_make_no_sense_are_refused(options: dict[str, object], message: str) -> None:
    async def app(scope: object, receive: object, send: object) -> None: ...

    with pytest.raises(TypeError, match=message):
        LoadSheddingMiddleware(app, **options)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
