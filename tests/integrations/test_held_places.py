"""A place held for a request: `ConcurrencyLimit.held`, on FastAPI and on plain Starlette."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Annotated

import httpx
import pytest
from fastapi import BackgroundTasks, Depends, FastAPI, Header
from fastapi.testclient import TestClient
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Scope
from starlette.websockets import WebSocket

from paceapi import Cache
from paceapi.errors import MissingKeyError
from paceapi.traffic.concurrency import ConcurrencyLimit
from tests.integrations import postponed_places

pytestmark = pytest.mark.anyio


class Door:
    """Lets requests into an endpoint, and keeps them there until it is opened."""

    def __init__(self) -> None:
        self.open = asyncio.Event()
        self.inside = 0

    async def through(self) -> int:
        self.inside += 1
        await self.open.wait()
        return self.inside


async def asking(app: ASGIApp, *paths: str, **headers: str) -> list[httpx.Response]:
    """Ask for several things at the same moment."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return list(await asyncio.gather(*(client.get(path, headers=headers) for path in paths)))


async def until(what: Callable[[], bool]) -> None:
    for _ in range(200):
        if what():
            return
        await asyncio.sleep(0.001)
    pytest.fail("it never came about")


async def test_one_request_more_than_there_are_places_for_is_told_to_come_back() -> None:
    limit, door, app = ConcurrencyLimit(2, retry_after=3), Door(), FastAPI()

    @app.get("/report")
    @limit.held()
    async def report() -> int:
        return await door.through()

    three = asyncio.create_task(asking(app, "/report", "/report", "/report"))
    await until(lambda: door.inside == 2)
    await asyncio.sleep(0.01)
    assert door.inside == 2  # the third never reached the endpoint
    assert limit.in_flight == 2
    door.open.set()
    answers = await three
    assert sorted(answer.status_code for answer in answers) == [200, 200, 503]
    turned_away = next(answer for answer in answers if answer.status_code == 503)
    assert turned_away.headers["retry-after"] == "3"
    assert turned_away.json() == {"detail": "Too many requests in flight. Try again in 3 seconds."}
    assert limit.in_flight == 0
    assert [answer.status_code for answer in await asking(app, "/report", "/report")] == [200, 200]


async def test_with_a_wait_the_next_request_is_let_in_when_a_place_comes_free() -> None:
    limit, door, app = ConcurrencyLimit(1, wait=30), Door(), FastAPI()

    @app.get("/report")
    @limit.held()
    async def report() -> int:
        return await door.through()

    both = asyncio.create_task(asking(app, "/report", "/report"))
    await until(lambda: door.inside == 1)
    door.open.set()
    assert sorted(answer.json() for answer in await both) == [1, 2]
    assert limit.in_flight == 0


async def test_each_caller_has_places_of_their_own() -> None:
    limit, door, app = ConcurrencyLimit(1), Door(), FastAPI()

    async def current_user(x_user: Annotated[str | None, Header()] = None) -> str | None:
        return x_user

    @app.get("/export")
    @limit.held(key="user", on_missing_key="skip")
    async def export(user: Annotated[str | None, Depends(current_user)]) -> int:
        return await door.through()

    ada = asyncio.create_task(asking(app, "/export", "/export", **{"X-User": "ada"}))
    grace = asyncio.create_task(asking(app, "/export", **{"X-User": "grace"}))
    nobody = asyncio.create_task(asking(app, "/export", "/export"))
    await until(lambda: door.inside == 4)  # one of hers, Grace's, and both that are nobody's
    assert limit.in_flight == 2  # told to let by a request that names nobody
    door.open.set()
    assert sorted(answer.status_code for answer in await ada) == [200, 503]
    assert [answer.status_code for answer in await grace] == [200]
    assert [answer.status_code for answer in await nobody] == [200, 200]
    assert limit.in_flight == 0


def by_tenant_and_user(tenant: str, user: int) -> str:
    return f"{tenant}/{user}"


async def test_a_key_can_be_a_function_of_the_endpoints_arguments() -> None:
    limit, door, app = ConcurrencyLimit(1), Door(), FastAPI()

    @app.get("/{tenant}/export")
    @limit.held(key=by_tenant_and_user)
    async def export(tenant: str, user: int) -> int:
        return await door.through()

    same = asyncio.create_task(asking(app, "/acme/export?user=1", "/acme/export?user=1"))
    other = asyncio.create_task(asking(app, "/acme/export?user=2", "/other/export?user=1"))
    await until(lambda: door.inside == 3)
    door.open.set()
    assert sorted(answer.status_code for answer in await same) == [200, 503]
    assert [answer.status_code for answer in await other] == [200, 200]


class Sent:
    """What reached the client, in order, alongside what the app noted on the way."""

    def __init__(self, limit: ConcurrencyLimit, *, leave_after: int | None = None) -> None:
        self.limit = limit
        self.log: list[str] = []
        self._leave_after = leave_after
        self._gone = asyncio.Event()
        self._pieces = 0

    def note(self, what: str) -> None:
        self.log.append(f"{what} ({self.limit.in_flight} in flight)")

    async def receive(self) -> Message:
        await self._gone.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            self.note("start")
        elif message.get("more_body"):
            self._pieces += 1
            self.note("piece")
            if self._pieces == self._leave_after:
                self._gone.set()
                await asyncio.sleep(0.01)
        else:
            self.note("end")

    async def get(self, app: ASGIApp, path: str) -> list[str]:
        scope: Scope = {
            "type": "http",
            "method": "GET",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [],
            "client": ("203.0.113.7", 1),
            "server": ("test", 80),
            "scheme": "http",
            "http_version": "1.1",
            "root_path": "",
        }
        await app(scope, self.receive, self.send)
        self.log.append(f"over ({self.limit.in_flight} in flight)")
        return self.log


def an_app(limit: ConcurrencyLimit, sent: Sent) -> FastAPI:
    app = FastAPI()

    @app.get("/value")
    @limit.held()
    async def value() -> dict[str, int]:
        sent.note("endpoint")
        return {"ok": 1}

    @app.get("/built")
    @limit.held()
    async def built() -> Response:
        sent.note("endpoint")
        return JSONResponse({"ok": 1}, status_code=201, headers={"X-Own": "1"})

    @app.get("/stream")
    @limit.held()
    async def stream() -> StreamingResponse:
        async def body() -> AsyncIterator[bytes]:
            for _ in range(2):
                yield b"x"
                await asyncio.sleep(0)

        sent.note("endpoint")
        return StreamingResponse(body())

    @app.get("/task")
    @limit.held()
    async def task(tasks: BackgroundTasks) -> Response:
        tasks.add_task(sent.note, "task")
        sent.note("endpoint")
        return PlainTextResponse("ok")

    return app


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        # FastAPI makes a response of a value after the endpoint has returned.
        ("/value", ["endpoint (1", "start (0", "end (0", "over (0"]),
        ("/built", ["endpoint (1", "start (1", "end (1", "over (0"]),
        ("/stream", ["endpoint (1", "start (1", "piece (1", "piece (1", "end (1", "over (0"]),
        # What the route does after its response is part of the work as well.
        ("/task", ["endpoint (1", "start (1", "end (1", "task (1", "over (0"]),
    ],
)
async def test_a_place_is_held_until_the_response_has_been_sent(
    path: str, expected: list[str]
) -> None:
    limit = ConcurrencyLimit(5)
    sent = Sent(limit)
    log = await sent.get(an_app(limit, sent), path)
    assert [entry.partition(" in flight")[0] for entry in log] == expected


async def test_a_place_is_let_go_when_the_client_goes_away() -> None:
    limit = ConcurrencyLimit(5)
    sent = Sent(limit, leave_after=1)
    log = await sent.get(an_app(limit, sent), "/stream")
    assert log[-1] == "over (0 in flight)"
    assert "end (1 in flight)" not in log


def test_what_the_endpoint_built_is_sent_as_it_built_it() -> None:
    limit = ConcurrencyLimit(5)
    with TestClient(an_app(limit, Sent(limit))) as client:
        built = client.get("/built")
        assert (built.status_code, built.json(), built.headers["x-own"]) == (201, {"ok": 1}, "1")
        assert built.headers["content-type"] == "application/json"
        assert client.get("/stream").text == "xx"
    assert limit.in_flight == 0


async def test_an_endpoint_that_fails_lets_its_place_go() -> None:
    limit, app = ConcurrencyLimit(1), FastAPI()

    @app.get("/broken")
    @limit.held()
    async def broken() -> None:
        msg = "it broke"
        raise RuntimeError(msg)

    for _ in range(2):
        with pytest.raises(RuntimeError, match="it broke"):
            await asking(app, "/broken")
        assert limit.in_flight == 0


async def test_a_response_that_fails_on_its_way_out_lets_its_place_go() -> None:
    limit, app = ConcurrencyLimit(1), FastAPI()

    @app.get("/stream")
    @limit.held()
    async def stream() -> StreamingResponse:
        async def body() -> AsyncIterator[bytes]:
            yield b"some"
            msg = "the source dried up"
            raise RuntimeError(msg)

        return StreamingResponse(body())

    for _ in range(2):
        # Raised as it is by a newer Starlette, and inside a group by an older one.
        with pytest.RaisesGroup(
            pytest.RaisesExc(RuntimeError, match="the source dried up"),
            allow_unwrapped=True,
            flatten_subgroups=True,
        ):
            await asking(app, "/stream")
        assert limit.in_flight == 0


def test_an_endpoint_that_is_not_async_holds_a_place_as_well() -> None:
    limit, app = ConcurrencyLimit(1), FastAPI()
    seen: list[int] = []

    @app.get("/plain")
    @limit.held()
    def plain() -> int:
        seen.append(limit.in_flight)
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()  # in a thread, as FastAPI runs it: never on the loop
        return len(seen)

    with TestClient(app) as client:
        assert [client.get("/plain").json() for _ in range(2)] == [1, 2]
    assert seen == [1, 1]
    assert limit.in_flight == 0


class Report(BaseModel):
    month: str
    pages: int = 3


def test_fastapi_sees_the_endpoint_as_it_was_written() -> None:
    limit, app = ConcurrencyLimit(1), FastAPI()

    @app.get("/reports/{month}")
    @limit.held()
    async def report(month: str, pages: int = 3) -> Report:
        """The month's report."""
        return Report(month=month, pages=pages)

    with TestClient(app) as client:
        assert client.get("/reports/2026-11?pages=7").json() == {"month": "2026-11", "pages": 7}
        assert client.get("/reports/2026-11?pages=many").status_code == 422
        described = client.get("/openapi.json").json()["paths"]["/reports/{month}"]["get"]
    assert described["summary"] == "Report"
    assert described["description"] == "The month's report."
    assert [parameter["name"] for parameter in described["parameters"]] == ["month", "pages"]
    answered = described["responses"]["200"]["content"]["application/json"]["schema"]
    assert answered == {"$ref": "#/components/schemas/Report"}
    assert report.__name__ == "report"


def test_an_endpoint_whose_annotations_are_postponed_is_read_where_it_was_written() -> None:
    # Its annotations are text, to be read against its own module and not against the
    # module the wrapper was made in.
    with TestClient(postponed_places.an_app(ConcurrencyLimit(1))) as client:
        assert client.get("/reports/2026-11").json() == {"month": "2026-11", "by": "ada"}
        described = client.get("/openapi.json").json()["paths"]["/reports/{month}"]["get"]
    assert [parameter["name"] for parameter in described["parameters"]] == ["month"]


async def test_a_plain_starlette_endpoint_holds_a_place() -> None:
    limit, door = ConcurrencyLimit(1), Door()

    @limit.held()
    async def report(request: Request) -> Response:
        return PlainTextResponse(str(await door.through()))

    def who(request: Request) -> str | None:
        return request.headers.get("x-user")

    @limit.held(key=who)
    async def export(request: Request) -> Response:
        return PlainTextResponse(str(await door.through()))

    app = Starlette(routes=[Route("/report", report), Route("/export", export)])
    two = asyncio.create_task(asking(app, "/report", "/report"))
    mine = asyncio.create_task(asking(app, "/export", "/export", **{"X-User": "ada"}))
    await until(lambda: door.inside == 2)
    door.open.set()
    assert sorted(answer.status_code for answer in await two) == [200, 503]
    assert sorted(answer.status_code for answer in await mine) == [200, 503]
    assert limit.in_flight == 0


def test_switched_off_nothing_is_held_and_nobody_is_turned_away() -> None:
    limit, app = ConcurrencyLimit(1, enabled=False), FastAPI()
    seen: list[int] = []

    @app.get("/report")
    @limit.held()
    async def report() -> Response:
        seen.append(limit.in_flight)
        return PlainTextResponse("ok")

    with TestClient(app) as client:
        assert client.get("/report").text == "ok"
    assert seen == [0]


async def test_a_key_that_is_neither_text_nor_a_number_is_an_error_for_the_request() -> None:
    limit, app = ConcurrencyLimit(1), FastAPI()

    @app.get("/export")
    @limit.held(key="tags")
    async def export(tags: Annotated[list[str], Header()]) -> int:
        return 1

    with pytest.raises(TypeError, match=r"key gave a list for export\(\)"):
        await asking(app, "/export", tags="a")
    assert limit.in_flight == 0


async def test_a_request_that_names_nobody_fails_unless_the_limit_says_to_let_it_by() -> None:
    # A key that comes out as nothing, or as blank text, names nobody. A place of
    # nobody's would be shared by all of them, and no place at all is no limit: so it is
    # an error, as it is for a rate limit, unless the limit says otherwise.
    limit, app = ConcurrencyLimit(1), FastAPI()

    @app.get("/strict")
    @limit.held(key="x_user")
    async def strict(x_user: Annotated[str | None, Header()] = None) -> int:
        return limit.in_flight

    @app.get("/lenient")
    @limit.held(key="x_user", on_missing_key="skip")
    async def lenient(x_user: Annotated[str | None, Header()] = None) -> int:
        return limit.in_flight

    for nobody in ({}, {"X-User": "   "}):
        with pytest.raises(
            MissingKeyError, match=r"The key of the concurrency limit on strict\(\)"
        ):
            await asking(app, "/strict", **nobody)
        assert [answer.json() for answer in await asking(app, "/lenient", **nobody)] == [0]
    assert [answer.json() for answer in await asking(app, "/strict", **{"X-User": "ada"})] == [1]
    with limit.disabled():  # switched off, nobody is asked who they are
        assert [answer.json() for answer in await asking(app, "/strict")] == [0]
    assert vars(limit)["_pools"] == {}


async def test_a_key_may_give_a_whole_number() -> None:
    limit, door, app = ConcurrencyLimit(1), Door(), FastAPI()

    @app.get("/users/{user_id}/export")
    @limit.held(key="user_id")
    async def export(user_id: int) -> int:
        return await door.through()

    all_three = asyncio.create_task(
        asking(app, "/users/1/export", "/users/1/export", "/users/2/export")
    )
    await until(lambda: door.inside == 2)
    door.open.set()
    assert sorted(answer.status_code for answer in await all_three) == [200, 200, 503]


async def an_async_generator() -> AsyncIterator[bytes]:
    yield b""


async def a_websocket(websocket: WebSocket) -> None: ...


async def an_endpoint(user_id: int) -> int:
    return user_id


class AClass:
    async def get(self) -> int:
        return 1


@pytest.mark.parametrize(
    ("endpoint", "options", "message"),
    [
        (AClass, {}, "held\\(\\) goes on a function, the endpoint itself"),
        (42, {}, "held\\(\\) goes on a function, the endpoint itself"),
        (an_async_generator, {}, "an_async_generator\\(\\) yields its response"),
        (a_websocket, {}, "a_websocket\\(\\) is a WebSocket endpoint"),
        (an_endpoint, {"key": "user"}, "key names 'user', which is not an argument"),
        (an_endpoint, {"key": by_tenant_and_user}, "key takes 'tenant', which is not an argument"),
        (an_endpoint, {"key": 7}, "key must be the name of an argument or a function"),
        (an_endpoint, {"key": ["user_id"]}, "key must be the name of an argument or a function"),
        (an_endpoint, {"on_missing_key": "ignore"}, "on_missing_key must be 'raise' or 'skip'"),
    ],
)
def test_what_cannot_hold_a_place_is_refused_when_it_is_decorated(
    endpoint: Callable[..., Awaitable[object]], options: dict[str, object], message: str
) -> None:
    with pytest.raises((TypeError, ValueError), match=message):
        ConcurrencyLimit(1).held(**options)(endpoint)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


async def test_a_kept_response_takes_no_place_where_the_cache_is_written_above_the_limit() -> None:
    # The decorator written above is the one a request meets first.
    limit, app = ConcurrencyLimit(1), FastAPI()
    pages = Cache(ttl=60).namespace("pages")

    @app.get("/above")
    @pages.response("above")
    @limit.held()
    async def above() -> str:
        return "made"

    @app.get("/below")
    @limit.held()
    @pages.response("below")
    async def below() -> str:
        return "made"

    assert [reply.status_code for reply in await asking(app, "/above", "/below")] == [200, 200]
    held = await limit.acquire()  # every place is held from here on
    assert held is not None
    try:
        kept, turned_away = await asking(app, "/above", "/below")
    finally:
        held.release()
    assert (kept.status_code, kept.json()) == (200, "made")  # answered before a place is asked for
    assert turned_away.status_code == 503  # a place first, and there is none
