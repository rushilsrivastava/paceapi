"""So many requests in flight for a whole app: `ConcurrencyLimitMiddleware`."""

import asyncio
from collections.abc import AsyncIterator
from typing import Annotated

import pytest
from fastapi import BackgroundTasks, FastAPI, Header
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocket

from paceapi import RequestHeader, client_ip
from paceapi.errors import MissingKeyError
from paceapi.integrations.starlette import ConcurrencyLimitMiddleware
from paceapi.traffic.concurrency import ConcurrencyLimit
from tests.integrations import postponed_keys
from tests.integrations.test_held_places import Door, Sent, asking, until

pytestmark = pytest.mark.anyio


def a_site(door: Door, **options: object) -> Starlette:
    async def page(request: Request) -> Response:
        return PlainTextResponse(str(await door.through()))

    async def echo(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text("hello")
        await websocket.close()

    return Starlette(
        routes=[Route("/a", page), Route("/b", page), WebSocketRoute("/ws", echo)],
        middleware=[Middleware(ConcurrencyLimitMiddleware, **options)],  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - passed through as given
    )


async def test_the_whole_app_has_only_so_many_places() -> None:
    limit, door = ConcurrencyLimit(2, retry_after=4), Door()
    app = a_site(door, limit=limit)
    three = asyncio.create_task(asking(app, "/a", "/b", "/a"))
    await until(lambda: door.inside == 2)
    await asyncio.sleep(0.01)
    assert (door.inside, limit.in_flight) == (2, 2)  # the third never reached the app
    door.open.set()
    answers = await three
    assert sorted(answer.status_code for answer in answers) == [200, 200, 503]
    turned_away = next(answer for answer in answers if answer.status_code == 503)
    assert turned_away.headers["retry-after"] == "4"
    assert turned_away.json() == {"detail": "Too many requests in flight. Try again in 4 seconds."}
    assert limit.in_flight == 0


async def test_with_a_key_each_caller_has_places_of_their_own() -> None:
    limit, door = ConcurrencyLimit(1), Door()
    by_key = RequestHeader("X-API-Key")
    app = a_site(door, limit=limit, key=by_key, on_missing_key="skip")
    ada = asyncio.create_task(asking(app, "/a", "/b", **{"X-API-Key": "ada"}))
    grace = asyncio.create_task(asking(app, "/a", **{"X-API-Key": "grace"}))
    nobody = asyncio.create_task(asking(app, "/a", "/b"))
    await until(lambda: door.inside == 4)
    assert limit.in_flight == 2  # told to let by a request that names nobody
    door.open.set()
    assert sorted(answer.status_code for answer in await ada) == [200, 503]
    assert [answer.status_code for answer in await grace] == [200]
    assert [answer.status_code for answer in await nobody] == [200, 200]


async def test_a_place_is_held_for_everything_the_app_does_with_a_request() -> None:
    limit = ConcurrencyLimit(5)
    sent, app = Sent(limit), FastAPI()
    app.add_middleware(ConcurrencyLimitMiddleware, limit=limit)

    @app.get("/value")
    async def value(tasks: BackgroundTasks) -> dict[str, int]:
        tasks.add_task(sent.note, "task")
        sent.note("endpoint")
        return {"ok": 1}

    @app.get("/stream")
    async def stream() -> StreamingResponse:
        async def body() -> AsyncIterator[bytes]:
            yield b"x"

        return StreamingResponse(body())

    log = await sent.get(app, "/value")
    assert log == [
        "endpoint (1 in flight)",
        "start (1 in flight)",
        "end (1 in flight)",
        "task (1 in flight)",
        "over (0 in flight)",
    ]
    gone = Sent(limit, leave_after=1)
    assert (await gone.get(app, "/stream"))[-1] == "over (0 in flight)"


async def test_an_app_that_fails_lets_its_place_go() -> None:
    limit, app = ConcurrencyLimit(1), FastAPI()
    app.add_middleware(ConcurrencyLimitMiddleware, limit=limit)

    @app.get("/broken")
    async def broken() -> None:
        msg = "it broke"
        raise RuntimeError(msg)

    for _ in range(2):
        with pytest.raises(RuntimeError, match="it broke"):
            await asking(app, "/broken")
        assert limit.in_flight == 0


def test_what_is_not_a_request_takes_no_place_and_a_limit_switched_off_holds_none() -> None:
    limit, door = ConcurrencyLimit(1), Door()
    door.open.set()
    with TestClient(a_site(door, limit=limit)) as client:  # the lifespan among them
        with client.websocket_connect("/ws") as websocket:
            assert websocket.receive_text() == "hello"
            assert limit.in_flight == 0
        with limit.disabled():
            assert client.get("/a").text == "1"
        assert client.get("/a").text == "2"
    assert limit.in_flight == 0


async def test_a_request_that_names_nobody_fails_unless_the_middleware_is_told_to_let_it_by() -> (
    None
):
    # An address is a key that can come out as nothing: behind a Unix socket there is
    # none. Left to pass, the limit would limit nobody and say nothing.
    limit, door = ConcurrencyLimit(1), Door()
    door.open.set()

    def numbered(connection: HTTPConnection) -> int | None:
        return 7 if "x-user" in connection.headers else None

    strict = a_site(door, limit=limit, key=RequestHeader("X-API-Key"))
    with pytest.raises(MissingKeyError, match="The key of ConcurrencyLimitMiddleware named nobody"):
        await asking(strict, "/a")
    with limit.disabled():
        assert [answer.status_code for answer in await asking(strict, "/a")] == [200]
    by_number = a_site(door, limit=limit, key=numbered, on_missing_key="skip")
    assert [answer.status_code for answer in await asking(by_number, "/a")] == [200]
    assert [answer.status_code for answer in await asking(by_number, "/a", **{"X-User": "a"})] == [
        200
    ]
    assert limit.in_flight == 0


def by_tenant(x_tenant: Annotated[str | None, Header()] = None) -> str | None:
    return x_tenant


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"limit": 10}, "limit must be a ConcurrencyLimit"),
        ({"limit": ConcurrencyLimit}, "limit must be a ConcurrencyLimit"),
        ({"limit": ConcurrencyLimit(1), "key": "user"}, "key must be a key"),
        ({"limit": ConcurrencyLimit(1), "key": by_tenant}, "by_tenant needs more than the conn"),
        (
            {"limit": ConcurrencyLimit(1), "key": postponed_keys.unread},
            "unread needs more than .* could not be read",
        ),
        ({"limit": ConcurrencyLimit(1), "on_missing_key": "x"}, "on_missing_key must be 'raise'"),
    ],
)
def test_options_that_make_no_sense_are_refused(options: dict[str, object], message: str) -> None:
    async def app(scope: object, receive: object, send: object) -> None: ...

    with pytest.raises((TypeError, ValueError), match=message):
        ConcurrencyLimitMiddleware(app, **options)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


async def test_an_address_is_a_key_like_any_other() -> None:
    limit, door = ConcurrencyLimit(1), Door()
    app = a_site(door, limit=limit, key=client_ip)
    both = asyncio.create_task(asking(app, "/a", "/b"))  # from the one address
    await until(lambda: door.inside == 1)
    door.open.set()
    assert sorted(answer.status_code for answer in await both) == [200, 503]
