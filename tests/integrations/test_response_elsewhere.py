"""`@ns.response` where FastAPI is not what calls it, and where annotations are text."""

import inspect
import threading
from collections.abc import AsyncIterator, Iterator
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route
from starlette.websockets import WebSocket

from paceapi import Cache
from paceapi.testing import FrozenClock
from tests.integrations import postponed_endpoints
from tests.integrations.responses import ADA, STORED, Kept


def test_a_plain_starlette_endpoint_is_kept_too() -> None:
    kept = Kept()

    @kept.pages.response("home", client_ttl=30, vary=["Accept-Language"])
    async def home(request: Request) -> Response:
        return PlainTextResponse(f"hello {request.path_params['name']} {kept.called()}")

    @kept.pages.response("sync")
    def sync(request: Request) -> Response:
        return JSONResponse({"made": kept.called()})

    app = Starlette(routes=[Route("/hello/{name}", home), Route("/sync", sync)])
    with TestClient(app) as client:
        made = client.get("/hello/ada")
        assert made.text == "hello ada 1"
        assert made.headers["cache-status"] == STORED
        sent_again = client.get("/hello/ada")
        assert sent_again.text == "hello ada 1"
        assert sent_again.headers["cache-status"].startswith("paceapi; hit")
        assert sent_again.headers["cache-control"] == "max-age=30"
        assert sent_again.headers["vary"] == "Accept-Language, Authorization, Cookie"
        assert client.get("/hello/grace").text == "hello grace 2"
        tag = made.headers["etag"]
        assert client.get("/hello/ada", headers={"If-None-Match": tag}).status_code == 304
        assert client.get("/hello/ada", headers={"Cache-Control": "no-store"}).text == "hello ada 3"
        assert [client.get("/sync").json() for _ in range(2)] == [{"made": 4}, {"made": 4}]


def test_a_starlette_endpoint_that_returns_no_response_is_left_for_starlette_to_refuse() -> None:
    kept = Kept()

    @kept.pages.response("wrong")
    async def wrong(request: Request) -> str:
        return f"not a response {kept.called()}"

    app = Starlette(routes=[Route("/wrong", wrong)])
    with TestClient(app, raise_server_exceptions=False) as client:
        assert [client.get("/wrong").status_code for _ in range(2)] == [500, 500]
    assert kept.calls == 2  # and nothing was kept of it
    assert kept.watching.told == ["miss", "miss"]


def test_endpoints_whose_annotations_are_text_are_read_where_they_were_written() -> None:
    # FastAPI before 0.117 reads them against the module of the function it is handed. The
    # suite runs against that FastAPI too.
    calls: list[str] = []
    app = FastAPI()
    cache = Cache(clock=FrozenClock(), ttl=60, credentials=["Authorization"])
    app.include_router(postponed_endpoints.router(cache, calls))
    with TestClient(app) as client:
        assert client.get("/me?q=x", headers=ADA).json() == {"id": 1, "bio": "Ada x"}
        assert client.get("/me?q=x", headers=ADA).json() == {"id": 1, "bio": "Ada x"}
        assert client.get("/me?q=x").status_code == 401
        assert client.get("/sync", headers=ADA).json() == {"id": 1, "bio": "sync"}
        assert client.get("/sync", headers=ADA).json() == {"id": 1, "bio": "sync"}
        assert calls == ["me", "sync"]
        assert client.put("/me", headers=ADA).json() == {"id": 1, "bio": "changed"}
        assert client.get("/me?q=x", headers=ADA).headers["cache-status"] == STORED
        assert calls == ["me", "sync", "change", "me"]
        # One annotation that cannot be read does not leave the others unread.
        for _ in range(2):
            assert client.get("/priced", headers=ADA).json() == {"id": 1, "bio": "9.50"}
        assert client.put("/priced", headers=ADA).json() == {"id": 1, "bio": "9.50"}
        assert client.get("/priced", headers=ADA).headers["cache-status"] == STORED
    assert calls[4:] == ["priced", "reprice", "priced"]


def test_a_function_that_invalidates_says_what_it_takes_as_it_was_written() -> None:
    # So that it can be an endpoint as well, on a FastAPI that reads text annotations
    # against the wrapper's module.
    routes = postponed_endpoints.router(Cache(ttl=60), []).routes
    change = next(
        each for each in routes if isinstance(each, APIRoute) and "PUT" in (each.methods or ())
    )
    takes = inspect.signature(change.endpoint)
    assert takes.parameters["user"].annotation == postponed_endpoints.CurrentUser
    assert takes.return_annotation is postponed_endpoints.Profile


def test_an_endpoint_that_is_not_async_is_run_away_from_the_event_loop() -> None:
    kept, app = Kept(), FastAPI()

    async def loop_thread() -> int:
        return threading.get_ident()

    @app.get("/where")
    @kept.pages.response("where")
    def where(on_the_loop: Annotated[int, Depends(loop_thread)]) -> bool:
        return threading.get_ident() != on_the_loop

    with TestClient(app) as client:
        assert client.get("/where").json() is True


class Greeter:
    """An endpoint that is an object, as some apps write them."""

    def __init__(self, kept: Kept) -> None:
        self.kept = kept

    async def __call__(self, request: Request) -> Response:
        return PlainTextResponse(f"hello {self.kept.called()}")


class SyncGreeter(Greeter):
    def __call__(self, request: Request) -> Response:  # type: ignore[override]  # pyright: ignore[reportIncompatibleMethodOverride]  # ty: ignore[incompatible-method-override] - the sync form
        return PlainTextResponse(f"hello {self.kept.called()}")


def test_an_endpoint_that_is_an_object_is_kept_too() -> None:
    kept = Kept()
    routes = [
        Route("/async", kept.pages.response("async")(Greeter(kept))),
        Route("/sync", kept.pages.response("sync")(SyncGreeter(kept))),
    ]
    with TestClient(Starlette(routes=routes)) as client:
        assert [client.get("/async").text for _ in range(2)] == ["hello 1", "hello 1"]
        assert [client.get("/sync").text for _ in range(2)] == ["hello 2", "hello 2"]


def test_what_cannot_have_its_response_kept_is_refused_where_it_is_decorated() -> None:
    pages = Cache(ttl=60).namespace("page")

    async def lines() -> AsyncIterator[int]:
        yield 1

    def rows() -> Iterator[int]:
        yield 1

    async def socket(websocket: WebSocket) -> None: ...

    for streams in (lines, rows):
        with pytest.raises(TypeError, match="yields its response a piece at a time"):
            pages.response("stream")(streams)
    with pytest.raises(TypeError, match="socket\\(\\) is a WebSocket endpoint"):
        pages.response("socket")(socket)
