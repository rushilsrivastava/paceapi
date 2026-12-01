"""A rate limit on one Starlette endpoint, as a decorator."""

import threading
from typing import TYPE_CHECKING, cast

import pytest
from starlette.applications import Starlette
from starlette.endpoints import HTTPEndpoint
from starlette.middleware import Middleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from paceapi import FixedWindow, InvalidRateError, Limiter, RateLimitExceeded, RequestHeader
from paceapi.errors import MissingKeyError
from paceapi.integrations.starlette import PaceMiddleware, limited
from paceapi.testing import FrozenClock

if TYPE_CHECKING:
    from paceapi.ratelimit.limiter import MissingKeyPolicy


def new_limiter(*, headers: bool = True) -> Limiter:
    if headers:
        return Limiter(clock=FrozenClock(), algorithm=FixedWindow())
    return Limiter(clock=FrozenClock(), algorithm=FixedWindow(), headers=None)


def test_the_request_over_the_limit_gets_a_429_and_the_rest_carry_the_headers() -> None:
    limiter = new_limiter()

    @limited(limiter, "2/minute")
    async def search(request: Request) -> PlainTextResponse:
        return PlainTextResponse("found")

    with TestClient(Starlette(routes=[Route("/search", search)])) as client:
        first, second, third = (client.get("/search") for _ in range(3))
    assert (first.status_code, second.status_code, third.status_code) == (200, 200, 429)
    assert first.headers["x-ratelimit-remaining"] == "1"
    assert second.headers["x-ratelimit-remaining"] == "0"
    assert third.text == "Rate limit exceeded. Try again in 60 seconds."
    assert third.headers["retry-after"] == "60"
    assert third.headers["x-ratelimit-limit"] == "2"


def test_the_app_can_answer_a_denial_in_its_own_way() -> None:
    limiter = new_limiter()

    @limited(limiter, "1/minute")
    async def search(request: Request) -> PlainTextResponse:
        return PlainTextResponse("found")

    async def slow_down(request: Request, error: Exception) -> JSONResponse:
        assert isinstance(error, RateLimitExceeded)
        return JSONResponse({"wait": error.decision.retry_after}, status_code=429)

    app = Starlette(
        routes=[Route("/search", search)], exception_handlers={RateLimitExceeded: slow_down}
    )
    with TestClient(app) as client:
        client.get("/search")
        assert client.get("/search").json() == {"wait": 60.0}


def test_an_endpoint_that_is_not_async_still_runs_off_the_event_loop() -> None:
    limiter = new_limiter()
    threads: list[int] = []

    @limited(limiter, "2/minute")
    def blocking(request: Request) -> PlainTextResponse:
        threads.append(threading.get_ident())
        return PlainTextResponse("done")

    async def where_the_loop_runs(request: Request) -> PlainTextResponse:
        threads.append(threading.get_ident())
        return PlainTextResponse("loop")

    app = Starlette(routes=[Route("/blocking", blocking), Route("/loop", where_the_loop_runs)])
    with TestClient(app) as client:
        codes = [client.get("/blocking").status_code for _ in range(3)]
        client.get("/loop")
    assert codes == [200, 200, 429]
    assert threads[0] != threads[-1]


def test_a_method_of_an_endpoint_class_can_be_limited() -> None:
    limiter = new_limiter()

    class Items(HTTPEndpoint):
        @limited(limiter, "1/minute")
        async def get(self, request: Request) -> PlainTextResponse:
            return PlainTextResponse("items")

        async def post(self, request: Request) -> PlainTextResponse:
            return PlainTextResponse("made")

    with TestClient(Starlette(routes=[Route("/items", Items)])) as client:
        assert [client.get("/items").status_code for _ in range(2)] == [200, 429]
        assert client.post("/items").status_code == 200  # the limit is on `get` alone


def test_each_endpoint_keeps_its_own_count_unless_they_share_a_scope() -> None:
    limiter = new_limiter()

    @limited(limiter, "1/minute")
    async def one(request: Request) -> PlainTextResponse:
        return PlainTextResponse("one")

    @limited(limiter, "1/minute")
    async def other(request: Request) -> PlainTextResponse:
        return PlainTextResponse("other")

    @limited(limiter, "1/minute", scope="reports")
    async def daily(request: Request) -> PlainTextResponse:
        return PlainTextResponse("daily")

    @limited(limiter, "1/minute", scope="reports")
    async def weekly(request: Request) -> PlainTextResponse:
        return PlainTextResponse("weekly")

    routes = [
        Route("/one", one),
        Route("/other", other),
        Route("/daily", daily),
        Route("/weekly", weekly),
    ]
    with TestClient(Starlette(routes=routes)) as client:
        assert [client.get(path).status_code for path in ("/one", "/other")] == [200, 200]
        assert [client.get(path).status_code for path in ("/daily", "/weekly")] == [200, 429]


def test_a_key_and_a_cost_work_as_they_do_everywhere_else() -> None:
    limiter = new_limiter()

    @limited(limiter, "4/minute", key=RequestHeader("X-Tenant"), cost=2)
    async def export(request: Request) -> PlainTextResponse:
        return PlainTextResponse("exported")

    with TestClient(Starlette(routes=[Route("/export", export)])) as client:
        acme = [client.get("/export", headers={"X-Tenant": "acme"}).status_code for _ in range(3)]
        assert acme == [200, 200, 429]
        assert client.get("/export", headers={"X-Tenant": "initech"}).status_code == 200
        with pytest.raises(MissingKeyError, match="on_missing_key='skip'"):
            client.get("/export")


def test_a_key_that_names_nobody_can_mean_the_limit_does_not_apply() -> None:
    limiter = new_limiter()

    @limited(limiter, "1/minute", key=RequestHeader("X-Tenant"), on_missing_key="skip")
    async def export(request: Request) -> PlainTextResponse:
        return PlainTextResponse("exported")

    with TestClient(Starlette(routes=[Route("/export", export)])) as client:
        responses = [client.get("/export") for _ in range(3)]
    assert [response.status_code for response in responses] == [200, 200, 200]
    assert "x-ratelimit-limit" not in responses[0].headers


def test_with_the_middleware_as_well_the_headers_are_sent_once_and_show_the_tighter() -> None:
    limiter = new_limiter()

    @limited(limiter, "5/minute")
    async def search(request: Request) -> PlainTextResponse:
        return PlainTextResponse("found")

    def app_with(app_wide: str | None) -> Starlette:
        return Starlette(
            routes=[Route("/search", search)],
            middleware=[Middleware(PaceMiddleware, limiter=limiter, limit=app_wide)],
        )

    with TestClient(app_with(None)) as client:
        response = client.get("/search")
    assert response.headers.get_list("x-ratelimit-remaining") == ["4"]
    with TestClient(app_with("2/minute")) as client:
        response = client.get("/search")
    assert response.headers.get_list("x-ratelimit-limit") == ["2"]
    assert response.headers.get_list("x-ratelimit-remaining") == ["1"]


def test_a_limiter_told_to_send_no_headers_sends_none() -> None:
    limiter = new_limiter(headers=False)

    @limited(limiter, "1/minute")
    async def search(request: Request) -> PlainTextResponse:
        return PlainTextResponse("found")

    with TestClient(Starlette(routes=[Route("/search", search)])) as client:
        allowed, denied = client.get("/search"), client.get("/search")
    assert "x-ratelimit-limit" not in allowed.headers
    assert (denied.status_code, denied.headers["retry-after"]) == (429, "60")
    assert "x-ratelimit-limit" not in denied.headers


def test_a_disabled_limiter_limits_nothing() -> None:
    limiter = new_limiter()

    @limited(limiter, "1/minute")
    async def search(request: Request) -> PlainTextResponse:
        return PlainTextResponse("found")

    with TestClient(Starlette(routes=[Route("/search", search)])) as client, limiter.disabled():
        assert [client.get("/search").status_code for _ in range(3)] == [200, 200, 200]


def test_the_endpoint_keeps_its_name_and_its_docstring() -> None:
    @limited(new_limiter(), "1/minute")
    async def search(request: Request) -> PlainTextResponse:
        """Find things."""
        return PlainTextResponse("found")

    assert (search.__name__, search.__doc__) == ("search", "Find things.")


@pytest.mark.anyio
async def test_a_function_that_is_not_given_a_request_says_what_is_wrong() -> None:
    @limited(new_limiter(), "1/minute")
    async def not_an_endpoint(name: str) -> PlainTextResponse:
        return PlainTextResponse(name)

    with pytest.raises(TypeError, match="not_an_endpoint was called without a request"):
        await not_an_endpoint("ada")
    with pytest.raises(TypeError, match="not_an_endpoint was called without a request"):
        await not_an_endpoint(name="ada")


def needs_fastapi(connection: HTTPConnection, user: str) -> str:
    return user


def test_mistakes_are_refused_where_the_decorator_is_written() -> None:
    limiter = new_limiter()
    with pytest.raises(TypeError, match="at least one rate"):
        limited(limiter)
    with pytest.raises(InvalidRateError):
        limited(limiter, "twice a minute")
    with pytest.raises(TypeError, match="A rate must be a Rate"):
        limited(limiter, cast("str", 5))
    with pytest.raises(TypeError, match=r"needs_fastapi.*connection alone"):
        limited(limiter, "1/minute", key=needs_fastapi)
    with pytest.raises(ValueError, match="could never fit"):
        limited(limiter, "1/minute", cost=2)
    with pytest.raises(ValueError, match="scope must not be empty"):
        limited(limiter, "1/minute", scope=" ")
    with pytest.raises(ValueError, match="on_missing_key must be"):
        limited(limiter, "1/minute", on_missing_key=cast("MissingKeyPolicy", "ignore"))
    with pytest.raises(TypeError, match="limiter must be a Limiter"):
        limited(cast("Limiter", "limiter"), "1/minute")
