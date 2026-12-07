"""An app-wide limit before routing, for any Starlette app."""

from collections.abc import Sequence
from typing import TYPE_CHECKING, cast

import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocket

from paceapi import Decision, FixedWindow, InvalidRateError, Limiter, RequestHeader, client_ip
from paceapi.errors import MissingKeyError
from paceapi.integrations.starlette import RateLimitMiddleware
from paceapi.policies import StoreErrorPolicy
from paceapi.stores.limiting import Bucket
from paceapi.testing import FrozenClock
from tests.integrations import postponed_keys

if TYPE_CHECKING:
    from paceapi.keys import Key
    from paceapi.policies import MissingKeyPolicy
    from paceapi.rates import RateLike


def new_limiter(**options: object) -> Limiter:
    return Limiter(
        cast("ExplodingStore | None", options.get("store")),
        clock=FrozenClock(),
        algorithm=FixedWindow(),
        on_store_error=cast("StoreErrorPolicy", options.get("on_store_error", "allow")),
    )


async def hello(request: Request) -> PlainTextResponse:
    return PlainTextResponse("hello")


async def other(request: Request) -> PlainTextResponse:
    return PlainTextResponse("other")


async def echo(socket: WebSocket) -> None:
    await socket.accept()
    await socket.send_text("hello")
    await socket.close()


def app_with(*middleware: Middleware) -> Starlette:
    routes = [Route("/", hello), Route("/other", other), WebSocketRoute("/ws", echo)]
    return Starlette(routes=routes, middleware=list(middleware))


def limited_by(  # noqa: PLR0913 - the middleware's own options, one for one
    limiter: Limiter,
    limit: "RateLike | Sequence[RateLike] | None" = None,
    *,
    key: "Key" = client_ip,
    cost: int = 1,
    scope: str = "app",
    on_missing_key: "MissingKeyPolicy" = "raise",
) -> Middleware:
    return Middleware(
        RateLimitMiddleware,
        limiter=limiter,
        rates=limit,
        key=key,
        cost=cost,
        scope=scope,
        on_missing_key=on_missing_key,
    )


def test_the_limit_is_shared_by_every_route_and_the_request_over_it_gets_a_429() -> None:
    app = app_with(limited_by(new_limiter(), limit="3/minute"))
    with TestClient(app) as client:
        codes = [client.get(path).status_code for path in ("/", "/other", "/", "/other")]
        denied = client.get("/")
    assert codes == [200, 200, 200, 429]
    assert denied.status_code == 429
    assert denied.json() == {"detail": "Rate limit exceeded. Try again in 60 seconds."}
    assert denied.headers["retry-after"] == "60"
    assert denied.headers["x-ratelimit-limit"] == "3"
    assert denied.headers["x-ratelimit-remaining"] == "0"


def test_each_caller_has_an_allowance_of_their_own() -> None:
    app = app_with(limited_by(new_limiter(), limit="2/minute"))
    with TestClient(app, client=("203.0.113.7", 50000)) as one:
        assert [one.get("/").status_code for _ in range(3)] == [200, 200, 429]
    with TestClient(app, client=("198.51.100.9", 50000)) as another:
        assert another.get("/").status_code == 200


def test_several_rates_apply_together() -> None:
    app = app_with(limited_by(new_limiter(), limit=["2/second", "100/minute"]))
    with TestClient(app) as client:
        codes = [client.get("/").status_code for _ in range(3)]
        denied = client.get("/")
    assert codes == [200, 200, 429]
    assert denied.headers["x-ratelimit-limit"] == "2"  # the rate that turned it away


def test_a_cost_counts_each_request_for_more() -> None:
    app = app_with(limited_by(new_limiter(), limit="4/minute", cost=2))
    with TestClient(app) as client:
        assert [client.get("/").status_code for _ in range(3)] == [200, 200, 429]


def test_a_key_of_ones_own_decides_who_shares_an_allowance() -> None:
    tenant = RequestHeader("X-Tenant")
    app = app_with(limited_by(new_limiter(), limit="1/minute", key=tenant))
    with TestClient(app) as client:
        acme = [client.get("/", headers={"X-Tenant": "acme"}).status_code for _ in range(2)]
        initech = client.get("/", headers={"X-Tenant": "initech"}).status_code
    assert (acme, initech) == ([200, 429], 200)


def test_two_limits_with_different_scopes_count_apart() -> None:
    limiter = new_limiter()
    apart = app_with(
        limited_by(limiter, limit="2/minute", scope="inner"),
        limited_by(limiter, limit="2/minute", scope="outer"),
    )
    with TestClient(apart) as client:
        assert [client.get("/").status_code for _ in range(3)] == [200, 200, 429]
    # With one scope, the same rate and the same caller, both count against one bucket:
    # every request is counted twice, and the second is turned away.
    shared = new_limiter()
    together = app_with(limited_by(shared, limit="2/minute"), limited_by(shared, limit="2/minute"))
    with TestClient(together) as client:
        assert [client.get("/").status_code for _ in range(2)] == [200, 429]


def test_a_key_that_names_nobody_fails_the_request_loudly() -> None:
    app = app_with(limited_by(new_limiter(), limit="3/minute", key=RequestHeader("X-Tenant")))
    with TestClient(app) as client, pytest.raises(MissingKeyError, match="on_missing_key='skip'"):
        client.get("/")


def test_a_caller_with_no_address_is_told_about_unix_sockets() -> None:
    app = app_with(limited_by(new_limiter(), limit="3/minute"))

    async def from_nowhere(scope: dict[str, object], receive: object, send: object) -> None:
        scope["client"] = None
        await app(scope, receive, send)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]

    with TestClient(from_nowhere) as client, pytest.raises(MissingKeyError, match="Unix socket"):  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
        client.get("/")


async def blank(connection: HTTPConnection) -> str:
    return "   "


async def numbered(connection: HTTPConnection) -> str:
    return cast("str", 42)


def test_a_blank_key_names_nobody_either() -> None:
    app = app_with(limited_by(new_limiter(), limit="3/minute", key=blank))
    with TestClient(app) as client, pytest.raises(MissingKeyError):
        client.get("/")
    skipping = app_with(
        limited_by(new_limiter(), limit="1/minute", key=blank, on_missing_key="skip")
    )
    with TestClient(skipping) as client:
        assert [client.get("/").status_code for _ in range(2)] == [200, 200]


def test_a_key_that_is_not_text_is_refused_with_the_reason() -> None:
    app = app_with(limited_by(new_limiter(), limit="3/minute", key=numbered))
    with TestClient(app) as client, pytest.raises(TypeError, match="key must be a string, not int"):
        client.get("/")


def test_a_key_that_names_nobody_can_mean_the_limit_does_not_apply() -> None:
    skipping = limited_by(
        new_limiter(), limit="1/minute", key=RequestHeader("X-Tenant"), on_missing_key="skip"
    )
    with TestClient(app_with(skipping)) as client:
        assert [client.get("/").status_code for _ in range(3)] == [200, 200, 200]
        named = [client.get("/", headers={"X-Tenant": "acme"}).status_code for _ in range(2)]
    assert named == [200, 429]


def test_a_disabled_limiter_limits_nothing() -> None:
    limiter = new_limiter()
    app = app_with(limited_by(limiter, limit="1/minute"))
    with TestClient(app) as client, limiter.disabled():
        assert [client.get("/").status_code for _ in range(3)] == [200, 200, 200]


def test_a_websocket_passes_straight_through() -> None:
    app = app_with(limited_by(new_limiter(), limit="1/minute"))
    with TestClient(app) as client:
        assert [client.get("/").status_code for _ in range(2)] == [200, 429]
        with client.websocket_connect("/ws") as socket:
            assert socket.receive_text() == "hello"


def test_without_a_limit_of_its_own_the_middleware_turns_nobody_away() -> None:
    app = app_with(limited_by(new_limiter()))
    with TestClient(app) as client:
        assert [client.get("/").status_code for _ in range(5)] == [200] * 5


class ExplodingStore:
    """A store that fails every call."""

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        msg = "store is down"
        raise ConnectionError(msg)


@pytest.mark.parametrize(("policy", "code"), [("allow", 200), ("deny", 429)])
def test_a_failing_store_follows_the_limiters_policy(policy: StoreErrorPolicy, code: int) -> None:
    limiter = new_limiter(store=ExplodingStore(), on_store_error=policy)
    with TestClient(app_with(limited_by(limiter, limit="3/minute"))) as client:
        response = client.get("/")
    assert response.status_code == code
    if code == 429:
        assert response.headers["retry-after"] == "1"


def test_a_failing_store_can_raise_its_error() -> None:
    limiter = new_limiter(store=ExplodingStore(), on_store_error="raise")
    app = app_with(limited_by(limiter, limit="3/minute"))
    with TestClient(app) as client, pytest.raises(ConnectionError, match="store is down"):
        client.get("/")


# Mistakes are refused when the middleware is made, which is when the app starts


def needs_fastapi(connection: HTTPConnection, user: str) -> str:
    return user


def make(**options: object) -> RateLimitMiddleware:
    limiter = cast("Limiter", options.pop("limiter", new_limiter()))
    return RateLimitMiddleware(
        app_with(),
        limiter=limiter,
        rates=cast("RateLike | Sequence[RateLike] | None", options.get("limit", "3/minute")),
        key=cast("Key", options.get("key", RequestHeader("X-Tenant"))),
        cost=cast("int", options.get("cost", 1)),
        scope=cast("str", options.get("scope", "app")),
        on_missing_key=cast("MissingKeyPolicy", options.get("on_missing_key", "raise")),
    )


def test_a_rate_that_cannot_be_read_is_refused() -> None:
    with pytest.raises(InvalidRateError):
        make(limit="three a minute")
    with pytest.raises(TypeError, match="rates must be a rate"):
        make(limit=3)
    with pytest.raises(TypeError, match="rates must be a rate"):
        make(limit=[])


def test_a_key_that_needs_fastapi_is_refused_with_the_reason() -> None:
    with pytest.raises(TypeError, match=r"needs_fastapi.*connection alone.*Limiter\.limit"):
        make(key=needs_fastapi)
    # Written for FastAPI, under an annotation that cannot be read here.
    with pytest.raises(TypeError, match=r"unread needs more than .* could not be read"):
        make(key=postponed_keys.unread)
    with pytest.raises(TypeError, match="key must be a callable"):
        make(key="client_ip")


@pytest.mark.parametrize(
    ("options", "error", "message"),
    [
        ({"limiter": "limiter"}, TypeError, "limiter must be a Limiter"),
        ({"cost": 1.5}, TypeError, "cost must be a whole number"),
        ({"cost": -1}, ValueError, "cost must not be negative"),
        ({"cost": len}, TypeError, "cost must be a whole number here"),
        ({"cost": 5}, ValueError, "A cost of 5 could never fit the rate 3/"),
        ({"scope": ""}, ValueError, "scope must not be empty"),
        ({"scope": None}, TypeError, "scope must be text"),
        ({"on_missing_key": "ignore"}, ValueError, "on_missing_key must be 'raise' or 'skip'"),
    ],
)
def test_other_mistakes_are_refused_too(
    options: dict[str, object], error: type[Exception], message: str
) -> None:
    with pytest.raises(error, match=message):
        make(**options)
