"""Rate limit headers on every response, whoever made the response."""

from collections.abc import AsyncIterator, Mapping
from typing import Protocol

import pytest
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send

from paceapi import FixedWindow, Limiter, RateLimitExceeded
from paceapi.integrations.starlette import RateLimitMiddleware
from paceapi.testing import FrozenClock


class HasHeaders(Protocol):
    """A response from the test client, whichever HTTP library is behind it."""

    @property
    def headers(self) -> Mapping[str, str]: ...


def new_limiter(*, headers: bool = True) -> Limiter:
    if headers:
        return Limiter(clock=FrozenClock(), algorithm=FixedWindow())
    return Limiter(clock=FrozenClock(), algorithm=FixedWindow(), header_style=None)


def rate_limit_headers(response: HasHeaders) -> dict[str, str]:
    return {
        name: value for name, value in response.headers.items() if name.startswith("x-ratelimit")
    }


def app_with(limiter: Limiter, *, app_wide: str | None = None) -> tuple[FastAPI, list[str]]:
    """A FastAPI app whose routes answer in every way a route can, each limited to 5 a minute."""
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware, limiter=limiter, rates=app_wide)
    limited = [Depends(limiter.limit("5/minute"))]
    ran: list[str] = []

    @app.get("/plain", dependencies=limited)
    async def plain() -> dict[str, str]:
        return {}

    @app.get("/own", dependencies=limited)
    async def own() -> Response:
        return PlainTextResponse("made by hand")

    @app.get("/stream", dependencies=limited)
    async def stream() -> StreamingResponse:
        async def chunks() -> AsyncIterator[bytes]:
            for chunk in (b"one ", b"two ", b"three"):
                yield chunk

        return StreamingResponse(chunks(), media_type="text/plain")

    @app.get("/missing", dependencies=limited)
    async def missing() -> None:
        raise HTTPException(status_code=404, detail="no such thing")

    @app.get("/later", dependencies=limited)
    async def later(tasks: BackgroundTasks) -> Response:
        tasks.add_task(ran.append, "afterwards")
        return PlainTextResponse("accepted", status_code=202, background=tasks)

    @app.get("/unlimited")
    async def unlimited() -> dict[str, str]:
        return {}

    return app, ran


EXPECTED = {"x-ratelimit-limit": "5", "x-ratelimit-remaining": "4", "x-ratelimit-reset": "60"}


def test_a_response_the_endpoint_built_itself_carries_the_headers() -> None:
    app, _ = app_with(new_limiter())
    with TestClient(app) as client:
        response = client.get("/own")
    assert response.text == "made by hand"
    assert rate_limit_headers(response) == EXPECTED


def test_a_streamed_response_carries_the_headers_and_still_arrives_in_pieces() -> None:
    app, _ = app_with(new_limiter())
    with TestClient(app) as client, client.stream("GET", "/stream") as response:
        chunks = list(response.iter_raw())
        assert rate_limit_headers(response) == EXPECTED
    assert b"".join(chunks) == b"one two three"


def test_an_error_response_carries_the_headers() -> None:
    app, _ = app_with(new_limiter())
    with TestClient(app) as client:
        response = client.get("/missing")
    assert response.status_code == 404
    assert rate_limit_headers(response) == EXPECTED


def test_a_background_task_still_runs() -> None:
    app, ran = app_with(new_limiter())
    with TestClient(app) as client:
        response = client.get("/later")
    assert response.status_code == 202
    assert rate_limit_headers(response) == EXPECTED
    assert ran == ["afterwards"]


def test_headers_that_are_already_there_are_not_sent_twice() -> None:
    app, _ = app_with(new_limiter())
    with TestClient(app) as client:
        response = client.get("/plain")
        denied = [client.get("/plain") for _ in range(5)][-1]
    assert response.headers.get_list("x-ratelimit-remaining") == ["4"]
    assert denied.status_code == 429
    assert denied.headers.get_list("x-ratelimit-remaining") == ["0"]
    assert denied.headers.get_list("retry-after") == ["60"]


def test_with_a_limit_on_the_app_and_one_on_the_route_the_headers_show_the_tighter() -> None:
    app, _ = app_with(new_limiter(), app_wide="3/minute")
    with TestClient(app) as client:
        first = client.get("/own")  # 2 of 3 left on the app, 4 of 5 on the route
    assert rate_limit_headers(first)["x-ratelimit-limit"] == "3"
    assert rate_limit_headers(first)["x-ratelimit-remaining"] == "2"
    roomy, _ = app_with(new_limiter(), app_wide="100/minute")
    with TestClient(roomy) as client:
        first = client.get("/own")  # 99 of 100 left on the app, 4 of 5 on the route
    assert rate_limit_headers(first) == EXPECTED


def test_a_route_without_a_limit_shows_the_apps_limit_or_nothing() -> None:
    app, _ = app_with(new_limiter(), app_wide="3/minute")
    with TestClient(app) as client:
        assert rate_limit_headers(client.get("/unlimited"))["x-ratelimit-remaining"] == "2"
    bare, _ = app_with(new_limiter())
    with TestClient(bare) as client:
        assert rate_limit_headers(client.get("/unlimited")) == {}


def test_a_limiter_told_to_send_no_headers_sends_none() -> None:
    app, _ = app_with(new_limiter(headers=False), app_wide="3/minute")
    with TestClient(app) as client:
        assert rate_limit_headers(client.get("/own")) == {}
        assert rate_limit_headers(client.get("/unlimited")) == {}


def test_a_plain_starlette_app_gets_the_headers_of_its_app_wide_limit() -> None:
    async def hello(request: Request) -> PlainTextResponse:
        return PlainTextResponse("hello")

    app = Starlette(
        routes=[Route("/", hello)],
        middleware=[Middleware(RateLimitMiddleware, limiter=new_limiter(), rates="3/minute")],
    )
    with TestClient(app) as client:
        remaining = [client.get("/").headers.get("x-ratelimit-remaining") for _ in range(3)]
    assert remaining == ["2", "1", "0"]


def test_a_429_from_a_route_keeps_the_headers_of_the_limit_that_turned_it_away() -> None:
    app, _ = app_with(new_limiter(), app_wide="100/minute")
    with TestClient(app) as client:
        denied = [client.get("/plain") for _ in range(6)][-1]
    assert denied.status_code == 429
    assert rate_limit_headers(denied) == {
        "x-ratelimit-limit": "5",
        "x-ratelimit-remaining": "0",
        "x-ratelimit-reset": "60",
    }


def test_a_routes_429_answered_without_headers_gets_those_of_the_limit_that_denied() -> None:
    limiter = new_limiter()
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware, limiter=limiter, rates="100/minute")

    @app.exception_handler(RateLimitExceeded)
    async def slow_down(request: Request, error: RateLimitExceeded) -> JSONResponse:
        return JSONResponse({"slow": "down"}, status_code=429)

    @app.get("/search", dependencies=[Depends(limiter.limit("1/minute"))])
    async def search() -> dict[str, str]:
        return {}

    with TestClient(app) as client:
        client.get("/search")
        denied = client.get("/search")
    assert denied.json() == {"slow": "down"}
    # Not the 98 of 100 left on the app, which would tell the caller to carry on.
    assert rate_limit_headers(denied)["x-ratelimit-limit"] == "1"
    assert rate_limit_headers(denied)["x-ratelimit-remaining"] == "0"


def test_a_quiet_limit_on_the_app_does_not_hide_the_headers_of_a_route() -> None:
    # Two limiters: the one on the whole app sends no headers, the one on the route does.
    quiet, talkative = new_limiter(headers=False), new_limiter()
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware, limiter=talkative)
    app.add_middleware(RateLimitMiddleware, limiter=quiet, rates="3/minute")

    @app.get("/own", dependencies=[Depends(talkative.limit("10/minute"))])
    async def own() -> Response:
        return PlainTextResponse("made by hand")

    with TestClient(app) as client:
        response = client.get("/own")
    assert rate_limit_headers(response)["x-ratelimit-limit"] == "10"
    assert rate_limit_headers(response)["x-ratelimit-remaining"] == "9"


def test_headers_under_another_spelling_are_not_sent_twice() -> None:
    async def shouting(scope: Scope, receive: Receive, send: Send) -> None:
        headers = [(b"X-RateLimit-Remaining", b"7")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": b""})

    wrapped = RateLimitMiddleware(shouting, limiter=new_limiter(), rates="3/minute")
    response = TestClient(wrapped).get("/")
    assert response.headers.get_list("x-ratelimit-remaining") == ["7"]
    # They are the app's numbers, so ours are not mixed in with them.
    assert "x-ratelimit-limit" not in response.headers
    assert "x-ratelimit-reset" not in response.headers


@pytest.mark.anyio
async def test_the_apps_own_messages_are_left_as_they_were() -> None:
    start = {"type": "http.response.start", "status": 200, "headers": [(b"x-app", b"yes")]}
    body = {"type": "http.response.body", "body": b"hello"}

    async def constant(scope: Scope, receive: Receive, send: Send) -> None:
        await send(start)  # the very same objects for every request
        await send(body)

    wrapped = RateLimitMiddleware(constant, limiter=new_limiter(), rates="3/minute")
    remaining: list[bytes] = []
    for _ in range(2):
        sent: list[Message] = []

        async def receive() -> Message:
            raise NotImplementedError

        async def send(message: Message) -> None:
            sent.append(message)  # noqa: B023 - used before the loop comes round

        scope: Scope = {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [],
            "client": ("a", 1),
        }
        await wrapped(scope, receive, send)
        remaining.append(dict(sent[0]["headers"])[b"x-ratelimit-remaining"])
        assert sent[1] is body  # only the start of a response is touched
    assert remaining == [b"2", b"1"]
    assert start["headers"] == [(b"x-app", b"yes")]


def test_headers_survive_a_server_with_no_state_and_a_layer_that_copies_the_scope() -> None:
    limiter = new_limiter()
    inner = FastAPI()

    @inner.get("/own", dependencies=[Depends(limiter.limit("5/minute"))])
    async def own() -> Response:
        return PlainTextResponse("made by hand")

    async def copying(scope: Scope, receive: Receive, send: Send) -> None:
        await inner(dict(scope), receive, send)  # as some middleware does

    wrapped = RateLimitMiddleware(copying, limiter=limiter)

    async def stateless(scope: Scope, receive: Receive, send: Send) -> None:
        scope.pop("state", None)  # a server that offers no lifespan state
        await wrapped(scope, receive, send)

    response = TestClient(stateless).get("/own")
    assert rate_limit_headers(response) == EXPECTED


def test_a_response_that_starts_without_any_headers_still_gets_them() -> None:
    async def bare(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 204})
        await send({"type": "http.response.body", "body": b""})

    wrapped = RateLimitMiddleware(bare, limiter=new_limiter(), rates="3/minute")
    response = TestClient(wrapped).get("/")
    assert response.status_code == 204
    assert response.headers["x-ratelimit-remaining"] == "2"
