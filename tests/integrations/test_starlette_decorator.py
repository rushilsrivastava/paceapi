"""A rate limit on one Starlette endpoint, as a decorator."""

import functools
import threading
from typing import TYPE_CHECKING, cast

import pytest
from fastapi import FastAPI
from starlette.applications import Starlette
from starlette.endpoints import HTTPEndpoint
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient, WebSocketDenialResponse
from starlette.types import Receive, Scope, Send
from starlette.websockets import WebSocket

from paceapi import FixedWindow, InvalidRateError, Limiter, RateLimitExceeded, RequestHeader
from paceapi.errors import MissingKeyError
from paceapi.integrations.starlette import RateLimitMiddleware
from paceapi.testing import FrozenClock

if TYPE_CHECKING:
    from paceapi.policies import MissingKeyPolicy


def new_limiter(*, headers: bool = True) -> Limiter:
    if headers:
        return Limiter(clock=FrozenClock(), algorithm=FixedWindow())
    return Limiter(clock=FrozenClock(), algorithm=FixedWindow(), header_style=None)


def test_the_request_over_the_limit_gets_a_429_and_the_rest_carry_the_headers() -> None:
    limiter = new_limiter()

    @limiter.limited("2/minute")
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

    @limiter.limited("1/minute")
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

    @limiter.limited("2/minute")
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
        @limiter.limited("1/minute")
        async def get(self, request: Request) -> PlainTextResponse:
            return PlainTextResponse("items")

        async def post(self, request: Request) -> PlainTextResponse:
            return PlainTextResponse("made")

    with TestClient(Starlette(routes=[Route("/items", Items)])) as client:
        assert [client.get("/items").status_code for _ in range(2)] == [200, 429]
        assert client.post("/items").status_code == 200  # the limit is on `get` alone


def test_each_endpoint_keeps_its_own_count_unless_they_share_a_scope() -> None:
    limiter = new_limiter()

    @limiter.limited("1/minute")
    async def one(request: Request) -> PlainTextResponse:
        return PlainTextResponse("one")

    @limiter.limited("1/minute")
    async def other(request: Request) -> PlainTextResponse:
        return PlainTextResponse("other")

    @limiter.limited("1/minute", scope="reports")
    async def daily(request: Request) -> PlainTextResponse:
        return PlainTextResponse("daily")

    @limiter.limited("1/minute", scope="reports")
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

    @limiter.limited("4/minute", key=RequestHeader("X-Tenant"), cost=2)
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

    @limiter.limited("1/minute", key=RequestHeader("X-Tenant"), on_missing_key="skip")
    async def export(request: Request) -> PlainTextResponse:
        return PlainTextResponse("exported")

    with TestClient(Starlette(routes=[Route("/export", export)])) as client:
        responses = [client.get("/export") for _ in range(3)]
    assert [response.status_code for response in responses] == [200, 200, 200]
    assert "x-ratelimit-limit" not in responses[0].headers


def test_with_the_middleware_as_well_the_headers_are_sent_once_and_show_the_tighter() -> None:
    limiter = new_limiter()

    @limiter.limited("5/minute")
    async def search(request: Request) -> PlainTextResponse:
        return PlainTextResponse("found")

    def app_with(app_wide: str | None) -> Starlette:
        return Starlette(
            routes=[Route("/search", search)],
            middleware=[Middleware(RateLimitMiddleware, limiter=limiter, rates=app_wide)],
        )

    with TestClient(app_with(None)) as client:
        response = client.get("/search")
    assert response.headers.get_list("x-ratelimit-remaining") == ["4"]
    with TestClient(app_with("2/minute")) as client:
        response = client.get("/search")
    assert response.headers.get_list("x-ratelimit-limit") == ["2"]
    assert response.headers.get_list("x-ratelimit-remaining") == ["1"]


def test_two_limits_on_one_endpoint_show_the_tighter_whichever_is_outside() -> None:
    limiter = new_limiter()

    @limiter.limited("2/minute", scope="tight")
    @limiter.limited("100/minute", scope="roomy")
    async def tight_outside(request: Request) -> PlainTextResponse:
        return PlainTextResponse("found")

    @limiter.limited("100/minute", scope="roomy too")
    @limiter.limited("2/minute", scope="tight too")
    async def tight_inside(request: Request) -> PlainTextResponse:
        return PlainTextResponse("found")

    app = Starlette(routes=[Route("/outside", tight_outside), Route("/inside", tight_inside)])
    with TestClient(app) as client:
        for path in ("/outside", "/inside"):
            response = client.get(path)
            assert response.headers.get_list("x-ratelimit-limit") == ["2"]
            assert response.headers.get_list("x-ratelimit-remaining") == ["1"]


def test_a_response_object_sent_again_and_again_shows_the_count_of_the_day() -> None:
    limiter = new_limiter()
    always = PlainTextResponse("the same object every time")

    @limiter.limited("5/minute")
    async def search(request: Request) -> PlainTextResponse:
        return always

    with TestClient(Starlette(routes=[Route("/search", search)])) as client:
        remaining = [client.get("/search").headers["x-ratelimit-remaining"] for _ in range(3)]
    assert remaining == ["4", "3", "2"]


def test_an_error_from_a_limited_endpoint_carries_the_headers_behind_the_middleware() -> None:
    limiter = new_limiter()

    @limiter.limited("5/minute")
    async def missing(request: Request) -> PlainTextResponse:
        raise HTTPException(status_code=404)

    app = Starlette(
        routes=[Route("/missing", missing)],
        middleware=[Middleware(RateLimitMiddleware, limiter=limiter)],
    )
    with TestClient(app) as client:
        response = client.get("/missing")
    assert response.status_code == 404
    assert response.headers["x-ratelimit-limit"] == "5"
    assert response.headers["x-ratelimit-remaining"] == "4"


def test_a_denial_answered_without_headers_gets_those_of_the_limit_that_denied() -> None:
    limiter = new_limiter()

    @limiter.limited("1/minute")
    async def search(request: Request) -> PlainTextResponse:
        return PlainTextResponse("found")

    async def slow_down(request: Request, error: Exception) -> JSONResponse:
        return JSONResponse({"slow": "down"}, status_code=429)

    app = Starlette(
        routes=[Route("/search", search)],
        exception_handlers={RateLimitExceeded: slow_down},
        middleware=[Middleware(RateLimitMiddleware, limiter=limiter, rates="100/minute")],
    )
    with TestClient(app) as client:
        client.get("/search")
        denied = client.get("/search")
    assert denied.json() == {"slow": "down"}
    # Not the 98 of 100 left on the app, which would tell the caller to carry on.
    assert denied.headers["x-ratelimit-limit"] == "1"
    assert denied.headers["x-ratelimit-remaining"] == "0"


def test_an_endpoint_that_does_not_return_a_response_is_limited_all_the_same() -> None:
    limiter = new_limiter()
    app = FastAPI()

    @app.get("/items")
    @limiter.limited("2/minute")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    async def items(request: Request) -> dict[str, str]:
        return {"items": "none"}

    with TestClient(app) as client:
        replies = [client.get("/items") for _ in range(3)]
    assert [reply.status_code for reply in replies] == [200, 200, 429]
    assert replies[0].json() == {"items": "none"}


def test_a_websocket_endpoint_is_limited_when_it_connects() -> None:
    limiter = new_limiter()

    @limiter.limited("1/minute")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    async def echo(socket: WebSocket) -> None:
        await socket.accept()
        await socket.send_text("hello")
        await socket.close()

    with TestClient(Starlette(routes=[WebSocketRoute("/ws", echo)])) as client:
        with client.websocket_connect("/ws") as socket:
            assert socket.receive_text() == "hello"
        with pytest.raises(WebSocketDenialResponse) as refused, client.websocket_connect("/ws"):
            raise AssertionError
    assert refused.value.status_code == 429


class Greeter:
    """An endpoint that is an object with an async `__call__`."""

    async def __call__(self, request: Request) -> PlainTextResponse:
        return PlainTextResponse("hello")


def test_an_endpoint_that_is_an_object_is_awaited_too() -> None:
    limiter = new_limiter()
    greet = limiter.limited("1/minute", scope="greeting")(Greeter())
    wrapped = limiter.limited("1/minute", scope="wrapped")(functools.partial(Greeter()))
    with TestClient(Starlette(routes=[Route("/", greet), Route("/wrapped", wrapped)])) as client:
        first, second = client.get("/"), client.get("/")
        assert client.get("/wrapped").text == "hello"
    assert (first.text, second.status_code) == ("hello", 429)


async def report(request: Request, kind: str = "daily") -> PlainTextResponse:
    return PlainTextResponse(kind)


def test_an_endpoint_with_no_name_of_its_own_has_to_be_given_a_scope() -> None:
    limiter = new_limiter()
    weekly = functools.partial(report, kind="weekly")
    with pytest.raises(TypeError, match=r"no name of its own.*scope="):
        limiter.limited("1/minute")(weekly)
    named = limiter.limited("1/minute", scope="weekly reports")(weekly)
    with TestClient(Starlette(routes=[Route("/weekly", named)])) as client:
        assert [client.get("/weekly").status_code for _ in range(2)] == [200, 429]


def test_a_class_is_refused_because_the_limit_goes_on_its_methods() -> None:
    limiter = new_limiter()

    class Items(HTTPEndpoint):
        async def get(self, request: Request) -> PlainTextResponse:
            return PlainTextResponse("items")

    with pytest.raises(TypeError, match="on a method of Items"):
        limiter.limited("1/minute")(Items)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


@pytest.mark.anyio
async def test_the_request_is_found_when_it_is_passed_by_name() -> None:
    @new_limiter().limited("1/minute")
    async def search(request: Request) -> PlainTextResponse:
        return PlainTextResponse("found")

    def a_request() -> Request:
        scope: Scope = {"type": "http", "method": "GET", "path": "/", "headers": [], "state": {}}
        return Request({**scope, "client": ("203.0.113.7", 50000)})

    assert (await search(request=a_request())).status_code == 200
    with pytest.raises(RateLimitExceeded):
        await search(request=a_request())


def test_no_key_means_the_callers_address_as_it_does_for_a_fastapi_limit() -> None:
    limiter = new_limiter()

    @limiter.limited("1/minute")
    async def search(request: Request) -> PlainTextResponse:
        return PlainTextResponse("found")

    app = Starlette(
        routes=[Route("/search", search)],
        middleware=[Middleware(RateLimitMiddleware, limiter=limiter, rates="5/minute")],
    )
    with TestClient(app, client=("203.0.113.7", 50000)) as one:
        assert [one.get("/search").status_code for _ in range(2)] == [200, 429]
    with TestClient(app, client=("198.51.100.9", 50000)) as another:
        assert another.get("/search").status_code == 200


def test_a_key_of_none_is_refused_when_the_limit_is_made() -> None:
    # A rate limit always counts against someone. None used to mean the caller's address,
    # which is what leaving the key out says, and what a reader could not have guessed.
    limiter = new_limiter()

    async def app(scope: Scope, receive: Receive, send: Send) -> None: ...

    with pytest.raises(TypeError, match="key cannot be None"):
        limiter.limited("1/minute", key=None)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="key cannot be None"):
        RateLimitMiddleware(
            app,
            limiter=limiter,
            rates="5/minute",
            key=None,  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
        )


def test_a_quiet_limit_on_an_endpoint_does_not_speak_through_another_limiters_headers() -> None:
    quiet, talkative = new_limiter(headers=False), new_limiter()

    @quiet.limited("2/minute")
    async def search(request: Request) -> PlainTextResponse:
        return PlainTextResponse("found")

    app = Starlette(
        routes=[Route("/search", search)],
        middleware=[Middleware(RateLimitMiddleware, limiter=talkative, rates="100/minute")],
    )
    with TestClient(app) as client:
        response = client.get("/search")
    assert response.headers["x-ratelimit-limit"] == "100"
    assert response.headers["x-ratelimit-remaining"] == "99"


def test_a_limiter_told_to_send_no_headers_sends_none() -> None:
    limiter = new_limiter(headers=False)

    @limiter.limited("1/minute")
    async def search(request: Request) -> PlainTextResponse:
        return PlainTextResponse("found")

    with TestClient(Starlette(routes=[Route("/search", search)])) as client:
        allowed, denied = client.get("/search"), client.get("/search")
    assert "x-ratelimit-limit" not in allowed.headers
    assert (denied.status_code, denied.headers["retry-after"]) == (429, "60")
    assert "x-ratelimit-limit" not in denied.headers


def test_a_disabled_limiter_limits_nothing() -> None:
    limiter = new_limiter()

    @limiter.limited("1/minute")
    async def search(request: Request) -> PlainTextResponse:
        return PlainTextResponse("found")

    with TestClient(Starlette(routes=[Route("/search", search)])) as client, limiter.disabled():
        responses = [client.get("/search") for _ in range(3)]
    assert [response.status_code for response in responses] == [200, 200, 200]
    assert "x-ratelimit-limit" not in responses[0].headers  # nothing was counted, so nothing to say


def test_the_endpoint_keeps_its_name_and_its_docstring() -> None:
    @new_limiter().limited("1/minute")
    async def search(request: Request) -> PlainTextResponse:
        """Find things."""
        return PlainTextResponse("found")

    assert (search.__name__, search.__doc__) == ("search", "Find things.")


@pytest.mark.anyio
async def test_a_function_that_is_not_given_a_request_says_what_is_wrong() -> None:
    @new_limiter().limited("1/minute")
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
        limiter.limited()
    with pytest.raises(InvalidRateError):
        limiter.limited("twice a minute")
    with pytest.raises(TypeError, match="A rate must be a Rate"):
        limiter.limited(cast("str", 5))
    with pytest.raises(TypeError, match=r"needs_fastapi.*connection alone"):
        limiter.limited("1/minute", key=needs_fastapi)
    with pytest.raises(ValueError, match="could never fit"):
        limiter.limited("1/minute", cost=2)
    with pytest.raises(ValueError, match="scope must not be empty"):
        limiter.limited("1/minute", scope=" ")
    with pytest.raises(ValueError, match="on_missing_key must be"):
        limiter.limited("1/minute", on_missing_key=cast("MissingKeyPolicy", "ignore"))
    with pytest.raises(TypeError, match="limiter must be a Limiter"):
        Limiter.limited(cast("Limiter", "limiter"), "1/minute")
