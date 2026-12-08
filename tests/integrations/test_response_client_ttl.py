"""How long a client is told it may keep a response: as long as it is kept here, unless told."""

from typing import cast

import pytest
from fastapi import FastAPI, HTTPException, Response
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from paceapi import Cache
from paceapi.integrations.starlette import ResponseCacheMiddleware
from paceapi.testing import FrozenClock
from tests.integrations.responses import ADA, BY_HEADER, MADE, STORED, Kept


def counting(kept: Kept, **options: object) -> FastAPI:
    app = FastAPI()

    @app.get("/count")
    @kept.pages.response("count", **options)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - passed through as given
    async def count() -> int:
        return kept.called()

    return app


def test_a_client_may_keep_a_response_for_as_long_as_it_is_kept_here() -> None:
    kept = Kept()
    with TestClient(counting(kept)) as client:
        made = client.get("/count")
        assert made.headers["cache-status"] == STORED
        assert made.headers["cache-control"] == "max-age=60"  # the cache's ttl
        kept.clock.advance(20)
        again = client.get("/count")
        assert again.headers["cache-status"] == "paceapi; hit; ttl=40"
        assert again.headers["cache-control"] == "max-age=40"  # what it has left here
        kept.clock.advance(39.5)
        assert client.get("/count").headers["cache-control"] == "max-age=0"  # never longer
    assert kept.calls == 1


def test_the_time_is_the_routes_own_where_it_has_one() -> None:
    kept = Kept()
    with TestClient(counting(kept, ttl=300)) as client:
        assert client.get("/count").headers["cache-control"] == "max-age=300"
        kept.clock.advance(100)
        assert client.get("/count").headers["cache-control"] == "max-age=200"


def test_a_client_that_has_the_response_already_is_told_how_long_as_well() -> None:
    kept = Kept()
    with TestClient(counting(kept)) as client:
        tag = client.get("/count").headers["etag"]
        kept.clock.advance(15)
        same = client.get("/count", headers={"If-None-Match": tag})
        assert same.status_code == 304
        assert same.headers["cache-control"] == "max-age=45"


def test_a_response_for_one_caller_is_theirs_to_keep_as_long() -> None:
    kept = Kept(BY_HEADER)
    with TestClient(counting(kept)) as client:
        assert client.get("/count", headers=ADA).headers["cache-control"] == "private, max-age=60"
        kept.clock.advance(10)
        assert client.get("/count", headers=ADA).headers["cache-control"] == "private, max-age=50"


@pytest.mark.parametrize(
    ("asked", "sent"), [(5, "max-age=5"), (0, "max-age=0"), (90, "max-age=90")]
)
def test_a_route_can_say_another_time_which_does_not_run_down(asked: float, sent: str) -> None:
    kept = Kept()
    with TestClient(counting(kept, client_ttl=asked)) as client:
        assert client.get("/count").headers["cache-control"] == sent
        kept.clock.advance(30)
        assert client.get("/count").headers["cache-control"] == sent


def pages_of(cache: Cache, **options: object) -> FastAPI:
    """An app with a route in each of two namespaces, and one that says its own time."""
    app = FastAPI()
    pages = cache.namespace("page", **options)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - passed through as given
    others = cache.namespace("other")

    @app.get("/page")
    @pages.response("page")
    async def page() -> str:
        return "page"

    @app.get("/own")
    @pages.response("own", client_ttl=30)
    async def own() -> str:
        return "own"

    @app.get("/other")
    @others.response("other")
    async def other() -> str:
        return "other"

    return app


def test_a_namespace_can_say_the_time_for_its_routes() -> None:
    cache = Cache(ttl=60, clock=FrozenClock())
    with TestClient(pages_of(cache, client_ttl=0)) as client:
        assert client.get("/page").headers["cache-control"] == "max-age=0"
        assert client.get("/page").headers["cache-control"] == "max-age=0"
        assert client.get("/own").headers["cache-control"] == "max-age=30"  # the route's stands
        assert client.get("/other").headers["cache-control"] == "max-age=60"  # not that namespace


def test_a_cache_can_say_the_time_for_every_route() -> None:
    cache = Cache(ttl=60, client_ttl=10, clock=FrozenClock())
    with TestClient(pages_of(cache)) as client:
        assert client.get("/page").headers["cache-control"] == "max-age=10"
        assert client.get("/other").headers["cache-control"] == "max-age=10"
        assert client.get("/own").headers["cache-control"] == "max-age=30"
    with TestClient(pages_of(cache, client_ttl=0)) as client:
        assert client.get("/page").headers["cache-control"] == "max-age=0"  # the namespace's
        assert client.get("/other").headers["cache-control"] == "max-age=10"


def test_a_response_kept_for_less_time_than_its_ttl_is_not_said_to_last_the_ttl() -> None:
    clock = FrozenClock()
    kept, app = Cache(ttl=100, jitter=0.5, clock=clock).namespace("page"), FastAPI()

    @app.get("/page")
    @kept.response("page")
    async def page() -> str:
        return "page"

    with TestClient(app) as client:
        made = client.get("/page").headers["cache-control"]
        seconds = int(made.removeprefix("max-age="))
        assert 50 <= seconds <= 100
        again = client.get("/page")
        assert again.headers["cache-control"] == made  # what it has left, to the second
        assert again.headers["cache-status"] == f"paceapi; hit; ttl={seconds}"


def test_a_response_that_is_not_kept_is_given_no_time() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/missing")
    @kept.pages.response("missing")
    async def missing() -> str:
        raise HTTPException(404)

    @app.get("/cookie")
    @kept.pages.response("cookie")
    async def cookie(response: Response) -> str:
        response.set_cookie("seen", "yes")
        return "cookie"

    with TestClient(app) as client:
        assert "cache-control" not in client.get("/missing").headers
        sent = client.get("/cookie")
        assert sent.headers["cache-status"] == MADE
        assert "cache-control" not in sent.headers


@pytest.mark.parametrize(
    ("options", "sent"), [({}, "max-age=0"), ({"client_ttl": 30}, "max-age=30")]
)
def test_a_response_that_could_not_be_kept_here_has_no_time_left_here(
    options: dict[str, object], sent: str
) -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/count")
    @kept.pages.response("count", **options)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - passed through as given
    async def count() -> int:
        # As a write elsewhere does while this is being made: what is made is not kept.
        await kept.pages.invalidate("count")
        return kept.called()

    with TestClient(app) as client:
        made = client.get("/count")
        assert made.headers["cache-status"] == MADE
        assert "etag" in made.headers  # a client that has it can still ask whether it stands
        assert made.headers["cache-control"] == sent  # unless the route says another time
    assert kept.calls == 1


def test_what_the_endpoint_says_about_keeping_stands_for_the_time_too() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/own")
    @kept.pages.response("own")
    async def own(response: Response) -> int:
        response.headers["Cache-Control"] = "max-age=5"
        return kept.called()

    with TestClient(app) as client:
        assert client.get("/own").headers["cache-control"] == "max-age=5"
        assert client.get("/own").headers["cache-control"] == "max-age=5"
    assert kept.calls == 1


def site(kept: Kept, **options: object) -> Starlette:
    async def hello(_: Request) -> PlainTextResponse:
        return PlainTextResponse(f"hello {kept.called()}")

    kept_by = Middleware(
        ResponseCacheMiddleware,
        namespace=kept.pages,
        resource="public",
        **options,  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - passed through as given
    )
    return Starlette(routes=[Route("/hello", hello)], middleware=[kept_by])


def test_the_middleware_tells_a_client_the_same() -> None:
    kept = Kept()
    with TestClient(site(kept)) as client:
        assert client.get("/hello").headers["cache-control"] == "max-age=60"
        kept.clock.advance(25)
        assert client.get("/hello").headers["cache-control"] == "max-age=35"
    with TestClient(site(Kept(), client_ttl=0)) as client:
        assert client.get("/hello").headers["cache-control"] == "max-age=0"
        assert client.get("/hello").headers["cache-control"] == "max-age=0"
    assert kept.calls == 1


@pytest.mark.parametrize(
    ("given", "error", "message"),
    [
        (-1, ValueError, "client_ttl must be zero or more, and finite; got -1."),
        (float("inf"), ValueError, "client_ttl must be zero or more, and finite; got inf."),
        (float("nan"), ValueError, "client_ttl must be zero or more, and finite; got nan."),
        # A whole number too large to be a number of seconds is not finite either.
        (10**400, ValueError, "client_ttl must be zero or more, and finite; got 1000"),
        ("30", TypeError, "client_ttl must be a number of seconds; got '30'."),
        (True, TypeError, "client_ttl must be a number of seconds; got True."),
    ],
)
def test_a_time_that_is_not_one_is_refused_where_it_is_given(
    given: object, error: type[Exception], message: str
) -> None:
    with pytest.raises(error, match=message):
        Cache(ttl=60, client_ttl=cast("float", given))
    with pytest.raises(error, match=message):
        Cache(ttl=60).namespace("page", client_ttl=cast("float", given))
