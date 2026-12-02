"""Which bucket a request counts against: one per route, however the route is reached."""

from typing import TYPE_CHECKING, cast

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient
from starlette.requests import HTTPConnection
from starlette.responses import Response

from paceapi import FixedWindow, Limiter
from paceapi.observe import DecisionEvent, StoreErrorEvent
from paceapi.testing import FrozenClock

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from paceapi import Decision


class Scopes:
    """An observer that records the scope of every decision."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    def on_decision(self, event: DecisionEvent) -> None:
        assert event.scope is not None  # a limit on a route always has one
        self.seen.append(event.scope)

    def on_store_error(self, event: StoreErrorEvent) -> None:
        raise NotImplementedError


def watched() -> tuple[Limiter, Scopes]:
    seen = Scopes()
    return Limiter(clock=FrozenClock(), algorithm=FixedWindow(), observers=[seen]), seen


def resource() -> APIRouter:
    """A router as many apps have several of: the same two paths, declared without a prefix."""
    router = APIRouter()

    @router.get("/")
    async def index() -> str:
        return "index"

    @router.get("/{item_id}")
    async def item(item_id: int) -> int:
        return item_id

    return router


def statuses(client: TestClient, path: str, count: int) -> list[int]:
    return [client.get(path).status_code for _ in range(count)]


def test_routers_included_under_different_prefixes_keep_separate_buckets() -> None:
    limiter, seen = watched()
    app = FastAPI(dependencies=[Depends(limiter.limit("2/minute"))])
    app.include_router(resource(), prefix="/users")
    app.include_router(resource(), prefix="/orders")
    with TestClient(app) as client:
        assert statuses(client, "/users/", 3) == [200, 200, 429]
        assert statuses(client, "/orders/", 1) == [200]
        assert statuses(client, "/orders/7", 1) == [200]
    assert set(seen.seen) == {"GET /users/", "GET /orders/", "GET /orders/{item_id}"}


def test_one_router_included_twice_keeps_a_bucket_for_each_place() -> None:
    limiter, seen = watched()
    shared = resource()
    app = FastAPI(dependencies=[Depends(limiter.limit("1/minute"))])
    app.include_router(shared, prefix="/v1")
    app.include_router(shared, prefix="/v2")
    with TestClient(app) as client:
        assert statuses(client, "/v1/5", 2) == [200, 429]
        assert statuses(client, "/v2/5", 2) == [200, 429]
    assert set(seen.seen) == {"GET /v1/{item_id}", "GET /v2/{item_id}"}


def test_a_route_in_nested_routers_is_named_by_its_whole_path() -> None:
    limiter, seen = watched()
    outer = APIRouter(prefix="/outer")
    outer.include_router(resource(), prefix="/inner")
    app = FastAPI(dependencies=[Depends(limiter.limit("5/minute"))])
    app.include_router(outer)
    with TestClient(app) as client:
        assert statuses(client, "/outer/inner/1", 1) == [200]
    assert seen.seen == ["GET /outer/inner/{item_id}"]


def mounted(limiter: Limiter) -> FastAPI:
    sub = FastAPI(dependencies=[Depends(limiter.limit("1/minute"))])
    sub.include_router(resource())
    return sub


def test_apps_mounted_in_different_places_keep_separate_buckets() -> None:
    limiter, seen = watched()
    app = FastAPI()
    app.mount("/admin", mounted(limiter))
    app.mount("/public", mounted(limiter))
    with TestClient(app) as client:
        assert statuses(client, "/admin/1", 2) == [200, 429]
        assert statuses(client, "/public/1", 2) == [200, 429]
    assert set(seen.seen) == {"GET /admin/{item_id}", "GET /public/{item_id}"}


def test_a_mount_with_a_parameter_cannot_be_used_to_make_new_buckets() -> None:
    limiter, seen = watched()
    app = FastAPI()
    app.mount("/t/{tenant}", mounted(limiter))
    with TestClient(app) as client:
        codes = [client.get(f"/t/{tenant}/1").status_code for tenant in ("a", "b", "c", "d")]
    assert codes == [200, 429, 429, 429]
    assert set(seen.seen) == {"GET /t/{tenant}/{item_id}"}


def test_a_mount_parameter_that_cannot_be_found_leaves_the_mount_out() -> None:
    # "007" is converted to 7, which is nowhere in the path the server matched.
    limiter, seen = watched()
    app = FastAPI()
    app.mount("/t/{tenant:int}", mounted(limiter))
    with TestClient(app) as client:
        assert statuses(client, "/t/7/1", 1) == [200]
        assert statuses(client, "/t/007/1", 1) == [200]
        assert statuses(client, "/t/0007/1", 1) == [429]  # no third bucket to be had
    assert seen.seen == ["GET /t/{tenant}/{item_id}", "GET /{item_id}", "GET /{item_id}"]


class Route:
    """What a router leaves in the scope: the route that matched, with its path."""

    def __init__(self, path: object) -> None:
        self.path = path


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({"route": Route("/a/{id}")}, "GET /a/{id}"),
        # FastAPI 0.137 and later: the route as declared, and the route as included.
        (
            {"route": Route("/{id}"), "fastapi": {"effective_route_context": Route("/a/{id}")}},
            "GET /a/{id}",
        ),
        ({"route": Route("/a"), "fastapi": {}}, "GET /a"),
        ({"route": Route("/a"), "fastapi": "something else's"}, "GET /a"),
        ({"route": Route(None)}, "GET /requested"),
        ({}, "GET /requested"),
        ({"route": Route("/a"), "root_path": "/api"}, "GET /api/a"),
        (
            {"route": Route("/x/{id}"), "root_path": "/t/acme", "path_params": {"tenant": "acme"}},
            "GET /t/{tenant}/x/{id}",
        ),
        (
            # The route's own parameter has the mount's value too. Only the mount's is replaced.
            {
                "route": Route("/x/{id:int}"),
                "root_path": "/t/7",
                "path_params": {"tenant": "7", "id": 7},
            },
            "GET /t/{tenant}/x/{id:int}",
        ),
    ],
)
async def test_the_scope_is_built_from_what_the_router_recorded(
    extra: dict[str, object], expected: str
) -> None:
    limiter, seen = watched()
    scope: dict[str, object] = {"type": "http", "method": "GET", "path": "/requested", **extra}
    scope["headers"] = []
    policy = cast("Callable[..., Awaitable[Decision]]", limiter.limit("5/minute"))
    await policy(connection=HTTPConnection(scope), response=Response(), identity="ip:1")
    assert seen.seen == [expected]
