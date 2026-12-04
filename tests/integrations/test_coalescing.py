"""Requests for the same thing at the same moment, answered by one: `CoalescingMiddleware`."""

import asyncio

import httpx
import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocket

from paceapi.integrations.starlette import CoalescingMiddleware
from tests.integrations.test_held_places import Door, asking, until

pytestmark = pytest.mark.anyio


def a_site(door: Door, **options: object) -> Starlette:
    async def page(request: Request) -> Response:
        return PlainTextResponse(str(await door.through()))

    async def echo(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text("hello")
        await websocket.close()

    return Starlette(
        routes=[
            Route("/", page, methods=["GET", "POST"]),
            Route("/other", page),
            WebSocketRoute("/ws", echo),
        ],
        middleware=[Middleware(CoalescingMiddleware, **options)],  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - passed through as given
    )


def told(answers: list[httpx.Response]) -> list[tuple[int, str]]:
    return [(answer.status_code, answer.text) for answer in answers]


async def test_requests_for_the_same_thing_at_the_same_moment_reach_the_app_once() -> None:
    door = Door()
    app = a_site(door)
    three = asyncio.create_task(asking(app, "/", "/", "/"))
    await until(lambda: door.inside == 1)
    await asyncio.sleep(0.01)
    assert door.inside == 1  # the other two are waiting for the first
    door.open.set()
    assert told(await three) == [(200, "1"), (200, "1"), (200, "1")]
    assert door.inside == 1


async def test_a_shared_response_is_the_whole_response() -> None:
    async def page(request: Request) -> Response:
        await door.through()
        return PlainTextResponse("made", 201, {"X-Made-By": "the first"})

    door = Door()
    app = Starlette(routes=[Route("/", page)], middleware=[Middleware(CoalescingMiddleware)])
    both = asyncio.create_task(asking(app, "/", "/"))
    await until(lambda: door.inside == 1)
    await asyncio.sleep(0.01)
    door.open.set()
    for answer in await both:
        assert (answer.status_code, answer.text) == (201, "made")
        assert answer.headers["x-made-by"] == "the first"
        assert answer.headers["content-type"] == "text/plain; charset=utf-8"
        assert answer.headers["content-length"] == "4"
    assert door.inside == 1


async def test_requests_that_do_not_overlap_each_reach_the_app() -> None:
    door = Door()
    door.open.set()
    app = a_site(door)
    assert told(await asking(app, "/")) == [(200, "1")]
    assert told(await asking(app, "/")) == [(200, "2")]  # nothing was kept


async def test_once_a_response_is_out_the_next_request_begins_again() -> None:
    door = Door()
    app = a_site(door)
    both = asyncio.create_task(asking(app, "/", "/"))
    await until(lambda: door.inside == 1)
    await asyncio.sleep(0.01)
    door.open.set()
    assert told(await both) == [(200, "1"), (200, "1")]
    assert told(await asking(app, "/")) == [(200, "2")]  # nothing was kept for it


type Asked = tuple[str, dict[str, str]]
"""A path, and the headers it is asked for with."""

APART: dict[str, tuple[Asked, Asked]] = {
    "path": (("/", {}), ("/other", {})),
    "query": (("/?page=1", {}), ("/?page=2", {})),
    "host": (("/", {"Host": "a.example"}), ("/", {"Host": "b.example"})),
    "authorization": (("/", {"Authorization": "Bearer a"}), ("/", {"Authorization": "Bearer b"})),
    "authorization or none": (("/", {"Authorization": "Bearer a"}), ("/", {})),
    "cookie": (("/", {"Cookie": "session=a"}), ("/", {"Cookie": "session=b"})),
}


@pytest.mark.parametrize(("one", "other"), APART.values(), ids=APART.keys())
async def test_requests_that_differ_are_each_answered_by_the_app(one: Asked, other: Asked) -> None:
    door = Door()
    app = a_site(door)
    first = asyncio.create_task(asking(app, one[0], **one[1]))
    second = asyncio.create_task(asking(app, other[0], **other[1]))
    await until(lambda: door.inside == 2)  # neither waited for the other
    door.open.set()
    assert told([*await first, *await second]) == [(200, "2"), (200, "2")]


async def test_one_callers_own_requests_are_answered_by_one() -> None:
    door = Door()
    app = a_site(door)
    mine = asyncio.create_task(asking(app, "/", "/", Authorization="Bearer a"))
    await until(lambda: door.inside == 1)
    await asyncio.sleep(0.01)
    assert door.inside == 1
    door.open.set()
    assert told(await mine) == [(200, "1"), (200, "1")]


async def test_a_host_is_the_same_host_however_it_is_written() -> None:
    door = Door()
    app = a_site(door)
    first = asyncio.create_task(asking(app, "/", Host="Example.COM"))
    await until(lambda: door.inside == 1)
    second = asyncio.create_task(asking(app, "/", Host="example.com"))
    await asyncio.sleep(0.01)
    assert door.inside == 1
    door.open.set()
    assert told([*await first, *await second]) == [(200, "1"), (200, "1")]


async def test_a_header_named_in_vary_tells_requests_apart() -> None:
    door = Door()
    app = a_site(door, vary=["Accept-Language"])
    french = asyncio.create_task(asking(app, "/", "/", **{"Accept-Language": "fr"}))
    await until(lambda: door.inside == 1)
    english = asyncio.create_task(asking(app, "/", **{"accept-language": "en"}))
    await until(lambda: door.inside == 2)
    await asyncio.sleep(0.01)
    assert door.inside == 2  # the two who asked in French are answered by one
    door.open.set()
    assert len(await french) == 2
    assert len(await english) == 1


async def test_a_header_that_is_not_named_does_not_tell_requests_apart() -> None:
    door = Door()
    app = a_site(door)
    one = asyncio.create_task(asking(app, "/", **{"Accept-Language": "fr"}))
    await until(lambda: door.inside == 1)
    other = asyncio.create_task(asking(app, "/", **{"Accept-Language": "en"}))
    await asyncio.sleep(0.01)
    assert door.inside == 1
    door.open.set()
    assert told([*await one, *await other]) == [(200, "1"), (200, "1")]


async def test_credentials_of_your_own_take_the_place_of_the_two() -> None:
    door = Door()
    app = a_site(door, credentials=["X-API-Key"])
    one = asyncio.create_task(asking(app, "/", **{"X-API-Key": "a"}))
    other = asyncio.create_task(asking(app, "/", **{"X-API-Key": "b"}))
    await until(lambda: door.inside == 2)
    # Authorization is no longer looked at: the list given is the whole list.
    same = asyncio.create_task(asking(app, "/", **{"X-API-Key": "a", "Authorization": "x"}))
    await asyncio.sleep(0.01)
    assert door.inside == 2
    door.open.set()
    assert told([*await one, *await same]) == [(200, "2"), (200, "2")]
    assert len(await other) == 1


async def test_only_get_is_answered_by_another() -> None:
    door = Door()
    app = a_site(door)

    async def posting() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post("/")

    both = asyncio.gather(posting(), posting())
    await until(lambda: door.inside == 2)
    door.open.set()
    assert told(list(await both)) == [(200, "2"), (200, "2")]


async def test_a_get_with_a_body_is_not_answered_by_another() -> None:
    door = Door()
    app = a_site(door)

    async def searching(what: bytes) -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request("GET", "/", content=what)

    both = asyncio.gather(searching(b"cats"), searching(b"dogs"))
    await until(lambda: door.inside == 2)
    door.open.set()
    assert told(list(await both)) == [(200, "2"), (200, "2")]


def test_a_websocket_passes_straight_through() -> None:
    with TestClient(a_site(Door())) as client, client.websocket_connect("/ws") as websocket:
        assert websocket.receive_text() == "hello"
