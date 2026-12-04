"""A request a failed store let through is told nothing of a count that was never made."""

from collections.abc import Sequence

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from paceapi import IETFRateLimitHeaders, Limiter, MemoryStore, XRateLimitHeaders
from paceapi.integrations.starlette import RateLimitMiddleware
from paceapi.ratelimit.headers import HeaderStyle
from paceapi.stores.limiting import Bucket, Decision

OURS = ("x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset", "ratelimit")


class Down:
    """A store that cannot be reached."""

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        msg = "down"
        raise ConnectionError(msg)


def down(style: HeaderStyle | None = None) -> Limiter:
    return Limiter(Down(), store_cooldown=None, header_style=style or XRateLimitHeaders())


def said(headers: object) -> list[str]:
    return [name for name in OURS if name in headers]  # type: ignore[operator]  # pyright: ignore[reportOperatorIssue]  # ty: ignore[unsupported-operator]


@pytest.mark.parametrize("style", [XRateLimitHeaders(), IETFRateLimitHeaders()])
def test_a_fastapi_route_says_nothing_of_a_count_a_failed_store_did_not_make(
    style: HeaderStyle,
) -> None:
    app = FastAPI()

    @app.get("/", dependencies=[Depends(down(style).limit("5/minute"))])
    async def home() -> dict[str, str]:
        return {}

    with TestClient(app) as client:
        response = client.get("/")
    assert response.status_code == 200
    assert said(response.headers) == []


def test_the_middleware_says_nothing_of_a_count_a_failed_store_did_not_make() -> None:
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware, limiter=down(), rates="5/minute")

    @app.get("/")
    async def home() -> dict[str, str]:
        return {}

    with TestClient(app) as client:
        response = client.get("/")
    assert response.status_code == 200
    assert said(response.headers) == []


def test_a_limited_endpoint_says_nothing_of_a_count_a_failed_store_did_not_make() -> None:
    @down().limited("5/minute")
    async def home(request: Request) -> PlainTextResponse:
        return PlainTextResponse("home")

    with TestClient(Starlette(routes=[Route("/", home)])) as client:
        response = client.get("/")
    assert response.status_code == 200
    assert said(response.headers) == []


def test_a_limit_that_did_count_is_still_described_beside_one_that_could_not() -> None:
    app = FastAPI()
    counted = Limiter()

    @app.get(
        "/", dependencies=[Depends(down().limit("5/minute")), Depends(counted.limit("9/hour"))]
    )
    async def home() -> dict[str, str]:
        return {}

    with TestClient(app) as client:
        response = client.get("/")
    assert response.headers["x-ratelimit-limit"] == "9"
    assert response.headers["x-ratelimit-remaining"] == "8"


@pytest.mark.anyio
async def test_whoever_asks_the_limiter_itself_is_still_told_the_request_may_go_ahead() -> None:
    decision = await down().hit("user:1", "5/minute")
    assert isinstance(decision, Decision)
    assert (decision.allowed, decision.remaining, decision.retry_after) == (True, 5, 0.0)


class Flaky:
    """A store that counts until it is told it is down."""

    def __init__(self) -> None:
        self.down = False
        self._store = MemoryStore()

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        if self.down:
            msg = "down"
            raise ConnectionError(msg)
        return await self._store.apply(buckets, cost=cost, force=force, now=now)


def test_a_response_sent_again_does_not_keep_the_headers_of_a_count_made_before() -> None:
    # An endpoint may send one response object again and again. What a limit put on it
    # for a request it counted is not left there for one a failed store let through.
    store = Flaky()
    limiter = Limiter(store, store_cooldown=None)
    always = PlainTextResponse("home")

    @limiter.limited("5/minute")
    async def home(request: Request) -> PlainTextResponse:
        return always

    with TestClient(Starlette(routes=[Route("/", home)])) as client:
        assert said(client.get("/").headers) == list(OURS[:3])
        store.down = True
        assert said(client.get("/").headers) == []
        store.down = False
        assert said(client.get("/").headers) == list(OURS[:3])
