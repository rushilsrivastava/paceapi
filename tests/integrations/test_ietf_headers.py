"""The IETF draft's headers, sent by every integration when the limiter is given the style."""

from typing import cast

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from paceapi import FixedWindow, Limiter
from paceapi.integrations.fastapi import too_many_requests
from paceapi.integrations.starlette import RateLimitMiddleware
from paceapi.ratelimit.headers import IETFRateLimitHeaders
from paceapi.testing import FrozenClock

POLICY = '"2/60s";q=2;w=60'


def new_limiter() -> Limiter:
    return Limiter(
        clock=FrozenClock(), algorithm=FixedWindow(), header_style=IETFRateLimitHeaders()
    )


def draft_headers(client: TestClient, path: str = "/") -> list[tuple[int, str, str, str | None]]:
    """Three requests: the status, the two headers of the draft, and Retry-After."""
    seen: list[tuple[int, str, str, str | None]] = []
    for _ in range(3):
        response = client.get(path)
        headers = response.headers
        seen.append(
            (
                response.status_code,
                headers["ratelimit-policy"],
                headers["ratelimit"],
                headers.get("retry-after"),
            )
        )
    return seen


EXPECTED = [
    (200, POLICY, '"2/60s";a=1;w=60', None),
    (200, POLICY, '"2/60s";a=0;w=60', None),
    (429, POLICY, '"2/60s";a=0;w=60', "60"),
]


async def hello(request: Request) -> PlainTextResponse:
    return PlainTextResponse("hello")


def test_a_fastapi_limit_sends_them() -> None:
    limiter = new_limiter()
    app = FastAPI()

    @app.get("/", dependencies=[Depends(limiter.limit("2/minute"))])
    async def index() -> dict[str, str]:
        return {}

    with TestClient(app) as client:
        assert draft_headers(client) == EXPECTED
        assert "x-ratelimit-limit" not in client.get("/").headers


def test_the_middleware_sends_them() -> None:
    counting = Middleware(RateLimitMiddleware, limiter=new_limiter(), rates="2/minute")
    with TestClient(Starlette(routes=[Route("/", hello)], middleware=[counting])) as client:
        assert draft_headers(client) == EXPECTED


def test_the_decorator_sends_them() -> None:
    index = new_limiter().limited("2/minute")(hello)
    with TestClient(Starlette(routes=[Route("/", index)])) as client:
        assert draft_headers(client) == EXPECTED


def test_the_documented_429_names_them() -> None:
    documented = too_many_requests(new_limiter())
    headers = cast("dict[str, dict[str, object]]", documented[429]["headers"])
    assert set(headers) == {"Retry-After", "RateLimit-Policy", "RateLimit"}
    assert headers["RateLimit"] == {
        "description": "How much of the quota is available, and for how many seconds.",
        "schema": {"type": "string"},
    }
