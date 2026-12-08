"""Two routes never answer for each other: not by a host, nor by where an app is mounted."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse
from starlette.routing import Host, Mount, Route, Router

from paceapi.integrations._routes import route_kept, route_scope
from tests.integrations.responses import STORED, Kept

A, B = {"host": "a.example.org"}, {"host": "b.example.org"}
HIT = "paceapi; hit"


def a_site(kept: Kept, text: str, resource: str | None) -> FastAPI:
    """One site of several: each has an endpoint of the same name at the same path."""
    site = FastAPI()

    @site.get("/")
    @kept.pages.response(resource)
    async def index() -> str:
        kept.called()
        return text

    return site


@pytest.mark.parametrize("resource", ["index", None])
def test_sites_told_apart_by_their_host_keep_their_own_responses(resource: str | None) -> None:
    kept = Kept()
    app = Starlette(
        routes=[
            Host("a.example.org", a_site(kept, "a", resource)),
            Host("b.example.org", a_site(kept, "b", resource)),
        ]
    )
    with TestClient(app) as client:
        first = client.get("/", headers=A)
        assert (first.json(), first.headers["cache-status"]) == ("a", STORED)
        second = client.get("/", headers=B)
        assert (second.json(), second.headers["cache-status"]) == ("b", STORED)
        again = client.get("/", headers=A)
        assert again.json() == "a"
        assert again.headers["cache-status"].startswith(HIT)
        assert client.get("/", headers={"host": "b.example.org:8000"}).json() == "b"
    assert kept.calls == 2


def test_a_host_with_a_parameter_keeps_one_response_for_each_value() -> None:
    kept = Kept()
    app = Starlette(routes=[Host("{site}.example.org", a_site(kept, "any", "index"))])
    with TestClient(app) as client:
        assert client.get("/", headers=A).headers["cache-status"] == STORED
        assert client.get("/", headers=B).headers["cache-status"] == STORED
        assert client.get("/", headers=A).headers["cache-status"].startswith(HIT)


def test_a_host_under_a_mount_tells_its_site_apart_too() -> None:
    kept = Kept()
    sites = Router(
        routes=[
            Host("a.example.org", a_site(kept, "a", "index")),
            Host("b.example.org", a_site(kept, "b", "index")),
        ]
    )
    app = Starlette(routes=[Mount("/sites", app=sites)])
    with TestClient(app) as client:
        assert client.get("/sites/", headers=A).json() == "a"
        assert client.get("/sites/", headers=B).json() == "b"
        assert client.get("/sites/", headers=A).json() == "a"


def test_mounts_whose_parameter_cannot_be_put_back_by_name_keep_their_own_responses() -> None:
    kept = Kept()

    @kept.pages.response("home")
    async def home_t(request: Request) -> JSONResponse:
        return JSONResponse(f"t {kept.called()}")

    @kept.pages.response("home")
    async def home_u(request: Request) -> JSONResponse:
        return JSONResponse(f"u {kept.called()}")

    app = Starlette(
        routes=[
            Mount("/t/{n:int}", routes=[Route("/", home_t)]),
            Mount("/u/{n:int}", routes=[Route("/", home_u)]),
        ]
    )
    with TestClient(app) as client:
        # `/t/007` is matched with `n == 7`, and there is no `/7` in it to name.
        assert client.get("/t/007/").json() == "t 1"
        assert client.get("/u/007/").json() == "u 2"
        assert client.get("/t/007/").json() == "t 1"
        assert client.get("/u/007/").json() == "u 2"


def test_plain_routes_under_hosts_keep_their_own_responses() -> None:
    kept = Kept()

    def site(text: str) -> Router:
        @kept.pages.response("home")
        async def home(request: Request) -> JSONResponse:
            kept.called()
            return JSONResponse(text)

        return Router(routes=[Route("/", home)])

    app = Starlette(routes=[Host("a.example.org", site("a")), Host("b.example.org", site("b"))])
    with TestClient(app) as client:
        assert client.get("/", headers=A).json() == "a"
        assert client.get("/", headers=B).json() == "b"
        assert client.get("/", headers=A).json() == "a"
    assert kept.calls == 2


def test_an_app_that_is_mounted_in_itself_is_gone_through_once() -> None:
    kept = Kept()

    @kept.pages.response("x")
    async def x(request: Request) -> JSONResponse:
        return JSONResponse(kept.called())

    app = Starlette(routes=[Route("/x", x)])
    app.router.routes.append(Mount("/v1", app=app))
    with TestClient(app) as client:
        assert client.get("/x").json() == 1
        assert client.get("/v1/x").json() == 2
        assert client.get("/x").json() == 1


def named(extra: dict[str, object]) -> tuple[str, str]:
    """What a request is named for its bucket, and for what is kept for it."""
    scope: dict[str, object] = {
        "type": "http",
        "method": "GET",
        "path": "/requested",
        "headers": [(b"host", b"a.example.org")],
        **extra,
    }
    return route_scope(HTTPConnection(scope)), route_kept(HTTPConnection(scope))


@pytest.mark.parametrize(
    "extra",
    [
        {"route": Route("/a/{id}", a_site)},
        {},
        {"route": Route("/a", a_site), "root_path": "/api"},
        {
            "route": Route("/x/{id}", a_site),
            "root_path": "/t/acme",
            "path_params": {"tenant": "acme"},
        },
        # A router with no host to route by, and one whose host is another's.
        {"route": Route("/a", a_site), "router": Router(routes=[Route("/a", a_site)])},
        {
            "route": Route("/a", a_site),
            "router": Router(routes=[Host("b.example.org", Router()), Mount("/m", Router())]),
        },
        {"route": Route("/a", a_site), "router": "not a router"},
    ],
)
def test_a_route_no_host_or_lost_mount_tells_apart_is_named_as_its_bucket_is(
    extra: dict[str, object],
) -> None:
    # What was kept before this was told apart is still found: the name has not changed.
    bucket, kept = named(extra)
    assert kept == bucket


def test_what_is_kept_is_named_by_each_host_and_by_a_mount_as_it_was_asked_for() -> None:
    routed = Router(
        routes=[
            Host("a.example.org", Router()),
            Mount("/m", routes=[Host("{site}.example.org", Router())]),
        ]
    )
    route = Route("/x", a_site)
    assert named({"route": route, "router": routed}) == (
        "GET /x",
        "GET //a.example.org//{site}.example.org/x",
    )
    lost: dict[str, object] = {"route": route, "root_path": "/t/007", "path_params": {"n": 7}}
    assert named(lost) == ("GET /x", "GET /t/007/x")
    # A router that records no route, as Starlette's did not once, still has its hosts.
    assert named({"router": routed}) == (
        "GET /requested",
        "GET //a.example.org//{site}.example.org/requested",
    )
