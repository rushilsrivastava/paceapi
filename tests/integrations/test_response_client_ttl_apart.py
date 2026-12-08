"""Where a client is told no time untold: a cache many share could not tell responses apart."""

from typing import Annotated

from fastapi import FastAPI, Header
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from paceapi import Cache
from paceapi.integrations.starlette import ResponseCacheMiddleware
from paceapi.keys import RequestHeader
from tests.integrations.responses import ADA, BY_HEADER, GRACE, STORED, CurrentUser, Kept, user_id

A, B = {"Tenant": "a"}, {"Tenant": "b"}
HIT = "paceapi; hit"


def in_team(team: str, member: str) -> str:
    """Whose a response is, worked out from two parts of the path."""
    return f"{team}/{member}"


def for_tenant(team: str, tenant: str) -> str:
    """Whose a response is, worked out from the path and from a header."""
    return f"{tenant}/{team}"


def keyed(cache: Cache, *, of_namespace: float | None = None, own: float | None = None) -> FastAPI:
    """An app whose one route tells its responses apart by a header its key reads."""
    app = FastAPI()
    pages = cache.namespace("page", client_ttl=of_namespace)

    @app.get("/settings")
    @pages.response("settings", key="tenant", client_ttl=own)
    async def settings(tenant: Annotated[str, Header()]) -> str:
        return f"settings of {tenant}"

    return app


def test_a_route_with_a_key_tells_a_client_no_time_of_its_own() -> None:
    kept = Kept()
    with TestClient(keyed(kept.cache)) as client:
        made = client.get("/settings", headers=A)
        assert made.headers["cache-status"] == STORED
        # A cache between here and the next caller sees one URL, and not the header.
        assert "cache-control" not in made.headers
        again = client.get("/settings", headers=A)
        assert again.headers["cache-status"].startswith(HIT)
        assert "cache-control" not in again.headers
        assert client.get("/settings", headers=B).json() == "settings of b"


def test_a_signed_request_to_such_a_route_is_told_a_time_for_its_caller_alone_keeps_it() -> None:
    kept = Kept(BY_HEADER)
    with TestClient(keyed(kept.cache)) as client:
        hers = client.get("/settings", headers={**ADA, **A})
        # No cache that many callers share may keep it: only her own, which is hers alone.
        assert hers.headers["cache-control"] == "private, max-age=60"
        kept.clock.advance(20)
        again = client.get("/settings", headers={**ADA, **A})
        assert again.headers["cache-status"].startswith(HIT)
        assert again.headers["cache-control"] == "private, max-age=40"
        assert "cache-control" not in client.get("/settings", headers=A).headers  # for anyone


def test_a_callers_own_response_is_told_a_time_whatever_its_entity_is_read_from() -> None:
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/me")
    @kept.users.response("profile", entity=user_id)
    async def profile(user: CurrentUser) -> str:
        return f"{user.name} {kept.called()}"

    with TestClient(app) as client:
        assert client.get("/me", headers=ADA).headers["cache-control"] == "private, max-age=60"
        kept.clock.advance(15)
        assert client.get("/me", headers=ADA).headers["cache-control"] == "private, max-age=45"
        theirs = client.get("/me", headers=GRACE)
        assert (theirs.json(), theirs.headers["cache-control"]) == (
            "Grace 2",
            "private, max-age=60",
        )


def test_a_time_that_is_given_is_told_whatever_tells_the_responses_apart() -> None:
    given = [
        keyed(Cache(ttl=60, client_ttl=30)),
        keyed(Cache(ttl=60), of_namespace=30),
        keyed(Cache(ttl=60), own=30),
    ]
    for app in given:
        with TestClient(app) as client:
            assert client.get("/settings", headers=A).headers["cache-control"] == "max-age=30"
            assert client.get("/settings", headers=A).headers["cache-control"] == "max-age=30"


def test_an_entity_read_from_the_path_is_in_the_url_for_a_client_to_see() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/users/{user_id}")
    @kept.users.response("profile", entity="user_id")
    async def profile(user_id: int) -> int:
        return user_id

    @app.get("/teams/{team}/members/{member}")
    @kept.users.response("member", entity=in_team)
    async def member(team: str, member: str) -> str:
        return f"{member} of {team}"

    with TestClient(app) as client:
        assert client.get("/users/1").headers["cache-control"] == "max-age=60"
        assert client.get("/teams/tea/members/ada").headers["cache-control"] == "max-age=60"
        kept.clock.advance(20)
        assert client.get("/users/1").headers["cache-control"] == "max-age=40"
        assert client.get("/teams/tea/members/ada").headers["cache-control"] == "max-age=40"


def test_an_entity_read_from_anything_else_is_not() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/settings")
    @kept.users.response("settings", entity="tenant")
    async def settings(tenant: Annotated[str, Header()]) -> str:
        return f"settings of {tenant}"

    @app.get("/teams/{team}/settings")
    @kept.users.response("team", entity=for_tenant)
    async def team_settings(team: str, tenant: Annotated[str, Header()]) -> str:
        return f"settings of {team} for {tenant}"

    # A query is in the URL too. Which of an endpoint's arguments its query gave is not
    # known here, and one that is not known to be seen is taken not to be.
    @app.get("/search")
    @kept.users.response("search", entity="tenant")
    async def search(tenant: str) -> str:
        return f"found for {tenant}"

    with TestClient(app) as client:
        for path in ("/settings", "/teams/tea/settings", "/search?tenant=a"):
            made = client.get(path, headers=A)
            assert made.headers["cache-status"] == STORED
            assert "cache-control" not in made.headers
            again = client.get(path, headers=A)
            assert again.headers["cache-status"].startswith(HIT)
            assert "cache-control" not in again.headers
        assert client.get("/settings", headers=B).json() == "settings of b"


def site(kept: Kept, *, client_ttl: float | None = None) -> Starlette:
    """A site whose middleware keeps each caller's own responses, by the key they send."""

    async def usage(request: Request) -> PlainTextResponse:
        return PlainTextResponse(f"usage of {request.headers['X-API-Key']} {kept.called()}")

    kept_by = Middleware(
        ResponseCacheMiddleware,
        namespace=kept.pages,
        resource="usage",
        entity=RequestHeader("X-API-Key"),
        client_ttl=client_ttl,
    )
    return Starlette(routes=[Route("/usage", usage)], middleware=[kept_by])


def test_the_middleware_tells_a_time_for_what_is_one_callers_own() -> None:
    acme, globex = {"X-API-Key": "acme"}, {"X-API-Key": "globex"}
    kept = Kept()
    with TestClient(site(kept)) as client:
        made = client.get("/usage", headers=acme)
        assert made.headers["cache-status"] == STORED
        assert made.headers["cache-control"] == "private, max-age=60"
        kept.clock.advance(20)
        again = client.get("/usage", headers=acme)
        assert again.headers["cache-status"].startswith(HIT)
        assert again.headers["cache-control"] == "private, max-age=40"
        assert client.get("/usage", headers=globex).text == "usage of globex 2"
    with TestClient(site(Kept(), client_ttl=30)) as client:
        assert client.get("/usage", headers=acme).headers["cache-control"] == "private, max-age=30"
        assert client.get("/usage", headers=acme).headers["cache-control"] == "private, max-age=30"


def layered(
    kept: Kept, *, front: float | None = None, behind: float | None = None, ttl: float = 60
) -> FastAPI:
    """An app whose route keeps its own responses, behind a middleware that keeps them too."""
    app = FastAPI()

    @app.get("/count")
    @kept.pages.response("count", client_ttl=behind)
    async def count() -> int:
        return kept.called()

    app.add_middleware(
        ResponseCacheMiddleware,
        namespace=kept.cache.namespace("front"),
        resource="public",
        ttl=ttl,
        client_ttl=front,
    )
    return app


def test_a_route_behind_the_middleware_leaves_the_time_to_the_middleware() -> None:
    kept = Kept()
    with TestClient(layered(kept, ttl=300)) as client:
        made = client.get("/count")
        assert made.headers["cache-status"] == f"{STORED}, {STORED}"
        assert made.headers["cache-control"] == "max-age=300"  # as long as it is kept in front
        kept.clock.advance(299)
        again = client.get("/count")
        assert again.headers["cache-status"] == "paceapi; hit; ttl=1"  # from in front
        assert again.headers["cache-control"] == "max-age=1"  # and not the route's 60 again
    assert kept.calls == 1


def test_the_time_the_middleware_is_given_stands_for_a_route_behind_it() -> None:
    kept = Kept()
    with TestClient(layered(kept, front=0)) as client:
        assert client.get("/count").headers["cache-control"] == "max-age=0"
        assert client.get("/count").headers["cache-control"] == "max-age=0"
    assert kept.calls == 1


def test_a_time_the_route_behind_is_given_is_its_own_to_say() -> None:
    kept = Kept()
    with TestClient(layered(kept, front=0, behind=30)) as client:
        assert client.get("/count").headers["cache-control"] == "max-age=30"
        assert client.get("/count").headers["cache-control"] == "max-age=30"


def test_a_request_the_middleware_passes_on_is_told_the_time_by_its_route() -> None:
    kept = Kept(BY_HEADER)
    with TestClient(layered(kept)) as client:
        hers = client.get("/count", headers=ADA)
        assert hers.headers["cache-status"] == f"{STORED}, paceapi; fwd=bypass"
        assert hers.headers["cache-control"] == "private, max-age=60"
        kept.clock.advance(20)
        assert client.get("/count", headers=ADA).headers["cache-control"] == "private, max-age=40"


def test_a_middleware_behind_another_leaves_the_time_to_the_one_in_front() -> None:
    kept = Kept()

    async def hello(_: Request) -> PlainTextResponse:
        return PlainTextResponse(f"hello {kept.called()}")

    def keeping(name: str, ttl: float) -> Middleware:
        return Middleware(
            ResponseCacheMiddleware, namespace=kept.cache.namespace(name), resource="all", ttl=ttl
        )

    app = Starlette(
        routes=[Route("/hello", hello)], middleware=[keeping("front", 300), keeping("behind", 60)]
    )
    with TestClient(app) as client:
        assert client.get("/hello").headers["cache-control"] == "max-age=300"
        kept.clock.advance(100)
        assert client.get("/hello").headers["cache-control"] == "max-age=200"
    assert kept.calls == 1
