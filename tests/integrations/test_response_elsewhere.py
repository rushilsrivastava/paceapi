"""`@ns.response` where FastAPI is not what calls it, and where annotations are text."""

import inspect

from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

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
        assert sent_again.headers["vary"] == "Accept-Language"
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
    app.include_router(postponed_endpoints.router(Cache(clock=FrozenClock(), ttl=60), calls))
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
