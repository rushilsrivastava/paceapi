"""Rate limits as FastAPI dependencies."""

import sys
from typing import TYPE_CHECKING, Annotated, cast

import pytest
from fastapi import APIRouter, Depends, FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.requests import HTTPConnection
from starlette.responses import Response
from starlette.testclient import WebSocketDenialResponse

from paceapi import Decision, FixedWindow, InvalidRateError, Limiter
from paceapi.errors import MissingKeyError
from paceapi.observe import DecisionEvent, StoreErrorEvent
from paceapi.ratelimit.limiter import RateLimitDependency
from paceapi.testing import FrozenClock

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from paceapi.policies import MissingKeyPolicy


class Scopes:
    """An observer that records the scope of every decision."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    def on_decision(self, event: DecisionEvent) -> None:
        assert event.scope is not None  # a limit on a route always has one
        self.seen.append(event.scope)

    def on_store_error(self, event: StoreErrorEvent) -> None:
        raise NotImplementedError


def new_limiter(**options: object) -> tuple[Limiter, FrozenClock]:
    clock = FrozenClock()
    observers = cast("list[Scopes]", options.pop("observers", []))
    headers = options.pop("headers", "default")
    if headers == "default":
        return Limiter(clock=clock, algorithm=FixedWindow(), observers=observers), clock
    return Limiter(
        clock=clock, algorithm=FixedWindow(), observers=observers, header_style=None
    ), clock


def app_with(policy: RateLimitDependency) -> FastAPI:
    app = FastAPI()

    @app.get("/items/{item_id}", dependencies=[Depends(policy)])
    async def read_item(item_id: int) -> dict[str, int]:
        return {"item": item_id}

    return app


def statuses(client: TestClient, path: str, count: int) -> list[int]:
    return [client.get(path).status_code for _ in range(count)]


def test_requests_within_the_limit_pass_and_report_what_is_left() -> None:
    limiter, _ = new_limiter()
    with TestClient(app_with(limiter.limit("2/minute"))) as client:
        first, second = client.get("/items/1"), client.get("/items/1")
    assert (first.status_code, second.status_code) == (200, 200)
    assert first.headers["x-ratelimit-limit"] == "2"
    assert first.headers["x-ratelimit-remaining"] == "1"
    assert second.headers["x-ratelimit-remaining"] == "0"
    assert first.headers["x-ratelimit-reset"] == "60"


def test_the_request_over_the_limit_gets_a_429() -> None:
    limiter, clock = new_limiter()
    with TestClient(app_with(limiter.limit("1/minute"))) as client:
        client.get("/items/1")
        denied = client.get("/items/1")
        clock.advance(60)
        later = client.get("/items/1")
    assert denied.status_code == 429
    assert denied.json() == {"detail": "Rate limit exceeded. Try again in 60 seconds."}
    assert denied.headers["retry-after"] == "60"
    assert denied.headers["x-ratelimit-remaining"] == "0"
    assert later.status_code == 200


def test_a_route_template_is_one_bucket_whatever_the_path_parameter() -> None:
    limiter, _ = new_limiter()
    with TestClient(app_with(limiter.limit("1/minute"))) as client:
        assert [client.get("/items/1").status_code, client.get("/items/2").status_code] == [
            200,
            429,
        ]


def two_routes(policy: RateLimitDependency) -> FastAPI:
    app = FastAPI()

    @app.get("/a", dependencies=[Depends(policy)])
    async def a() -> str:
        return "a"

    @app.get("/b", dependencies=[Depends(policy)])
    async def b() -> str:
        return "b"

    return app


def test_one_policy_on_two_routes_keeps_a_bucket_for_each() -> None:
    limiter, _ = new_limiter()
    with TestClient(two_routes(limiter.limit("1/minute"))) as client:
        assert [client.get("/a").status_code, client.get("/b").status_code] == [200, 200]
        assert [client.get("/a").status_code, client.get("/b").status_code] == [429, 429]


def test_a_policy_with_a_scope_shares_one_bucket_across_routes() -> None:
    limiter, _ = new_limiter()
    with TestClient(two_routes(limiter.limit("1/minute", scope="shared"))) as client:
        assert [client.get("/a").status_code, client.get("/b").status_code] == [200, 429]


def test_a_limit_on_a_router_applies_to_each_included_route() -> None:
    seen = Scopes()
    limiter, _ = new_limiter(observers=[seen])
    router = APIRouter(prefix="/v1", dependencies=[Depends(limiter.limit("1/minute"))])

    @router.get("/a/{item_id}")
    async def a(item_id: int) -> int:
        return item_id

    @router.get("/b")
    async def b() -> str:
        return "b"

    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        assert statuses(client, "/v1/a/1", 2) == [200, 429]
        assert statuses(client, "/v1/b", 2) == [200, 429]
    assert sorted(set(seen.seen)) == ["GET /v1/a/{item_id}", "GET /v1/b"]


def test_a_limit_on_the_app_applies_to_every_route() -> None:
    limiter, _ = new_limiter()
    app = FastAPI(dependencies=[Depends(limiter.limit("1/minute"))])

    @app.get("/a")
    async def a() -> str:
        return "a"

    @app.get("/b")
    async def b() -> str:
        return "b"

    with TestClient(app) as client:
        assert statuses(client, "/a", 2) == [200, 429]
        assert statuses(client, "/b", 2) == [200, 429]


def test_a_sync_endpoint_can_take_the_decision_as_an_argument() -> None:
    limiter, _ = new_limiter()
    app = FastAPI()

    @app.get("/left")
    def left(decision: Annotated[Decision, Depends(limiter.limit("3/minute"))]) -> int:
        return decision.remaining

    with TestClient(app) as client:
        response = client.get("/left")
    assert response.json() == 2
    assert response.headers["x-ratelimit-remaining"] == "2"


def test_callers_at_different_addresses_are_counted_separately() -> None:
    limiter, _ = new_limiter()
    app = app_with(limiter.limit("1/minute"))
    with (
        TestClient(app, client=("203.0.113.7", 50000)) as one,
        TestClient(app, client=("203.0.113.8", 50000)) as other,
    ):
        assert statuses(one, "/items/1", 2) == [200, 429]
        assert statuses(other, "/items/1", 1) == [200]


def test_a_key_that_returns_nothing_is_an_error_that_says_what_to_do() -> None:
    limiter, _ = new_limiter()
    app = app_with(limiter.limit("1/minute", key=lambda: None))
    with (
        TestClient(app) as client,
        pytest.raises(MissingKeyError, match=r"GET /items/\{item_id\}.*first_of.*on_missing_key"),
    ):
        client.get("/items/1")


def test_a_missing_key_can_be_made_to_mean_not_limited() -> None:
    limiter, _ = new_limiter()
    policy = limiter.limit("1/minute", key=lambda: None, on_missing_key="skip")
    with TestClient(app_with(policy)) as client:
        responses = [client.get("/items/1") for _ in range(10)]
    assert [response.status_code for response in responses] == [200] * 10
    assert not any("x-ratelimit-limit" in response.headers for response in responses)


@pytest.mark.parametrize("order", [("5/minute", "2/minute"), ("2/minute", "5/minute")])
def test_with_two_limits_the_headers_describe_the_tighter_one(order: tuple[str, str]) -> None:
    limiter, _ = new_limiter()
    app = FastAPI()
    dependencies = [Depends(limiter.limit(rate, scope=rate)) for rate in order]

    @app.get("/both", dependencies=dependencies)
    async def both() -> str:
        return "ok"

    with TestClient(app) as client:
        first = client.get("/both")
        assert first.headers["x-ratelimit-limit"] == "2"
        assert first.headers["x-ratelimit-remaining"] == "1"
        assert statuses(client, "/both", 2) == [200, 429]


def test_headers_can_be_turned_off() -> None:
    limiter, _ = new_limiter(headers=None)
    with TestClient(app_with(limiter.limit("1/minute"))) as client:
        allowed, denied = client.get("/items/1"), client.get("/items/1")
    assert not any(name.startswith("x-ratelimit") for name in allowed.headers)
    assert not any(name.startswith("x-ratelimit") for name in denied.headers)
    assert denied.headers["retry-after"] == "60"


def test_a_disabled_limiter_lets_everything_through_and_is_restored_afterwards() -> None:
    limiter, _ = new_limiter()
    with TestClient(app_with(limiter.limit("1/minute"))) as client:
        with limiter.disabled():
            assert statuses(client, "/items/1", 3) == [200, 200, 200]
        assert statuses(client, "/items/1", 2) == [200, 429]


def fail_while_disabled(limiter: Limiter) -> None:
    with limiter.disabled():
        msg = "boom"
        raise RuntimeError(msg)


def test_disabling_is_undone_even_when_the_block_fails() -> None:
    limiter, _ = new_limiter()
    with pytest.raises(RuntimeError, match="boom"):
        fail_while_disabled(limiter)
    assert limiter.enabled


def test_a_policy_can_be_replaced_with_dependency_overrides() -> None:
    limiter, _ = new_limiter()
    policy = limiter.limit("1/minute")
    app = app_with(policy)
    app.dependency_overrides[policy] = lambda: None
    with TestClient(app) as client:
        assert statuses(client, "/items/1", 3) == [200, 200, 200]


def test_a_websocket_route_can_be_limited_too() -> None:
    limiter, _ = new_limiter()
    app = FastAPI()

    @app.websocket("/ws", dependencies=[Depends(limiter.limit("1/minute"))])
    async def ws(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text("hello")
        await websocket.close()

    with TestClient(app) as client:
        with client.websocket_connect("/ws") as socket:
            assert socket.receive_text() == "hello"
        with pytest.raises(WebSocketDenialResponse), client.websocket_connect("/ws"):
            pass  # the second connection is refused before it opens


@pytest.mark.anyio
async def test_without_a_route_the_scope_is_the_request_path() -> None:
    seen = Scopes()
    limiter, _ = new_limiter(observers=[seen])
    policy = cast("Callable[..., Awaitable[Decision]]", limiter.limit("5/minute"))
    scope = {"type": "http", "method": "GET", "path": "/raw", "client": ("203.0.113.7", 1)}
    connection = HTTPConnection({**scope, "headers": []})
    decision = await policy(connection=connection, response=Response(), identity="ip:203.0.113.7")
    assert decision.remaining == 4
    assert seen.seen == ["GET /raw"]


def test_a_policy_with_no_rates_fails_when_it_is_defined() -> None:
    with pytest.raises(TypeError, match="at least one rate"):
        Limiter().limit()


def test_a_policy_with_an_unreadable_rate_fails_when_it_is_defined() -> None:
    with pytest.raises(InvalidRateError):
        Limiter().limit("often")


def test_a_policy_with_a_negative_cost_fails_when_it_is_defined() -> None:
    with pytest.raises(ValueError, match="cost"):
        Limiter().limit("1/minute", cost=-1)


def test_a_policy_with_an_empty_scope_fails_when_it_is_defined() -> None:
    with pytest.raises(ValueError, match="scope must not be empty"):
        Limiter().limit("1/minute", scope=" ")


def test_a_policy_with_an_unknown_missing_key_policy_fails_when_it_is_defined() -> None:
    # cast: the value a typo would produce in code the type checker never saw.
    with pytest.raises(ValueError, match="'raise' or 'skip'"):
        Limiter().limit("1/minute", on_missing_key=cast("MissingKeyPolicy", "ignore"))


def test_limit_explains_itself_when_fastapi_is_not_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "fastapi", None)
    monkeypatch.delitem(sys.modules, "paceapi.integrations.fastapi", raising=False)
    monkeypatch.delitem(sys.modules, "paceapi.integrations._dependencies", raising=False)
    monkeypatch.delitem(sys.modules, "paceapi.integrations._request_keys", raising=False)
    with pytest.raises(ImportError, match="needs FastAPI installed"):
        Limiter().limit("1/minute")


def test_a_key_of_none_is_refused_when_the_limit_is_declared() -> None:
    limiter, _ = new_limiter()
    with pytest.raises(TypeError, match="key cannot be None"):
        limiter.limit("5/minute", key=None)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="key cannot be None"):
        limiter.meter("5/minute", key=None)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def test_a_callable_rate_string_is_classified_consistently_with_fixed_rates() -> None:
    class CallableRate(str):
        __slots__ = ()

        def __call__(self) -> str:
            return "1/minute"

    limiter, _ = new_limiter()
    # Validation and construction must classify a str subclass the same way: as a fixed rate.
    assert callable(limiter.limit(CallableRate("5/minute"), "10/hour"))
    assert callable(limiter.meter(CallableRate("5/minute"), "10/hour"))
