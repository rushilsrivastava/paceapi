"""A header a FastAPI security scheme reads says who a request is from, told of it or not."""

import functools
import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated

import pytest
from fastapi import APIRouter, Depends, FastAPI, Security
from fastapi.security import (
    APIKeyCookie,
    APIKeyHeader,
    APIKeyQuery,
    HTTPBasic,
    HTTPBearer,
    OAuth2PasswordBearer,
    OpenIdConnect,
)
from fastapi.testclient import TestClient
from starlette.authentication import AuthCredentials, AuthenticationBackend, BaseUser
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import HTTPConnection, Request

from paceapi.integrations._security import headers_read
from paceapi.integrations.starlette import ResponseCacheMiddleware
from tests.integrations.responses import ADA, BY_HEADER, BYPASSED, MADE, STORED, Kept, said
from tests.integrations.test_response_callers import Member

KEY = APIKeyHeader(name="X-API-Key")
A = {"X-API-Key": "a"}
B = {"X-API-Key": "b"}

type Scheme = Callable[..., object]
"""A security scheme, as a route depends on it."""


def key_of(key: Annotated[str, Depends(KEY)]) -> str:
    """Who a request is from, as an app's own dependency finds out: by the scheme."""
    return key


@functools.wraps(KEY)
async def traced_key(request: Request) -> str | None:
    """The scheme as an app wraps one, to log or to time it."""
    return await KEY(request)


def a_site(kept: Kept, security: Scheme = KEY, *, where: str = "route") -> FastAPI:
    """An app with one kept route, whose callers are known by a security scheme.

    Args:
        kept: The cache the route's responses are kept in.
        security: The scheme.
        where: What the scheme is declared on: `"route"`, `"dependency"`,
            `"router"`, `"include"` or `"app"`.
    """
    needs = [Security(security)]
    app = FastAPI(dependencies=needs if where == "app" else [])
    router = APIRouter(dependencies=needs if where == "router" else [])
    on_route = {"route": needs, "dependency": [Depends(key_of)]}.get(where, [])

    @router.get("/me", dependencies=on_route)
    @kept.pages.response("me")
    async def me(request: Request) -> dict[str, object]:
        return {"made": kept.called()}

    app.include_router(router, dependencies=needs if where == "include" else [])
    return app


def made(client: TestClient, *asked: dict[str, str], path: str = "/me") -> list[object]:
    """Which call of the endpoint answered each of some requests, by their headers."""
    return [client.get(path, headers=headers).json()["made"] for headers in asked]


@pytest.mark.parametrize("where", ["route", "dependency", "router", "include", "app"])
def test_what_was_made_for_one_api_key_is_not_sent_to_another(where: str) -> None:
    kept = Kept()
    with TestClient(a_site(kept, where=where)) as client:
        assert made(client, A, B, A) == [1, 2, 3]  # nothing tells one key's from another's
        answer = client.get("/me", headers=B)
    assert answer.headers["cache-status"] == BYPASSED
    assert said(answer) == ["private"]
    # A browser two keys were used in is told what the response was answered by.
    assert "x-api-key" in said(answer, "vary")


def test_a_scheme_says_who_a_request_is_from_through_what_wraps_it() -> None:
    kept = Kept()
    with TestClient(a_site(kept, traced_key)) as client:
        assert made(client, A, B, A) == [1, 2, 3]
        assert said(client.get("/me", headers=B)) == ["private"]
    told = Kept(credentials=[*BY_HEADER, "X-API-Key"])
    with TestClient(a_site(told, traced_key)) as client:
        assert made(client, A, B, A, B) == [1, 2, 1, 2]
    # FastAPI finds a scheme through a partial as well, where it can call one.
    partly = SimpleNamespace(call=functools.partial(functools.partial(KEY)), dependencies=[])
    assert headers_read(partly, None) == ("x-api-key",)

    # However many times over, and in whichever order.
    @functools.wraps(functools.partial(traced_key))
    async def twice(request: Request) -> str | None:
        return await KEY(request)

    assert headers_read(SimpleNamespace(call=twice, dependencies=[]), None) == ("x-api-key",)


def test_a_cache_told_of_the_header_keeps_each_keys_own() -> None:
    kept = Kept(credentials=[*BY_HEADER, "X-API-Key"])
    with TestClient(a_site(kept)) as client:
        assert made(client, A, B, A, B) == [1, 2, 1, 2]


def test_a_cache_told_of_other_headers_keeps_nothing_for_an_api_key() -> None:
    kept = Kept(credentials=BY_HEADER)
    with TestClient(a_site(kept)) as client:
        assert made(client, A, B, A) == [1, 2, 3]
        # Nor under a header it was told of: the key is not in what tells them apart.
        assert made(client, {**ADA, **A}, {**ADA, **B}, {**ADA, **A}) == [4, 5, 6]


BASIC_A = {"Authorization": "Basic YTph"}
BASIC_B = {"Authorization": "Basic Yjpi"}
TOKEN_A = {"Authorization": "Bearer a"}
TOKEN_B = {"Authorization": "Bearer b"}

READ: dict[str, tuple[Scheme, list[str], dict[str, str], dict[str, str]]] = {
    "cookie": (
        APIKeyCookie(name="session"),
        ["Authorization"],
        {"Cookie": "session=a"},
        {"Cookie": "session=b"},
    ),
    "basic": (HTTPBasic(), ["Cookie"], BASIC_A, BASIC_B),
    "bearer": (HTTPBearer(), ["Cookie"], TOKEN_A, TOKEN_B),
    "oauth2": (OAuth2PasswordBearer(tokenUrl="token"), ["Cookie"], TOKEN_A, TOKEN_B),
    "openid": (OpenIdConnect(openIdConnectUrl="https://id.test/"), ["Cookie"], TOKEN_A, TOKEN_B),
}
"""A scheme, what a cache was told of that leaves out the header it reads, and two callers."""


@pytest.mark.parametrize("kind", READ)
def test_whichever_header_a_scheme_reads_says_who_a_request_is_from(kind: str) -> None:
    security, told, one, other = READ[kind]
    kept = Kept(credentials=told)
    with TestClient(a_site(kept, security)) as client:
        assert made(client, one, other, one) == [1, 2, 3]


def test_a_key_in_the_query_is_part_of_what_was_asked_for() -> None:
    kept = Kept()
    with TestClient(a_site(kept, APIKeyQuery(name="api_key"))) as client:
        asked = ["/me?api_key=a", "/me?api_key=b", "/me?api_key=a"]
        assert [client.get(path).json()["made"] for path in asked] == [1, 2, 1]


def test_a_request_that_carries_no_key_is_answered_from_what_is_kept() -> None:
    kept = Kept()
    with TestClient(a_site(kept, APIKeyHeader(name="X-API-Key", auto_error=False))) as client:
        assert made(client, {}, {}) == [1, 1]
        answer = client.get("/me")
        # What a browser keeps of it is not for a request that carries a key.
        assert "x-api-key" in said(answer, "vary")
        assert made(client, A, {}, B) == [2, 1, 3]


def test_a_route_that_shares_its_responses_shares_them_among_keys() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/catalog", dependencies=[Security(KEY)])
    @kept.pages.response("catalog", shared=True)
    async def catalog(request: Request) -> dict[str, object]:
        return {"made": kept.called()}

    with TestClient(app) as client:
        assert made(client, A, B, path="/catalog") == [1, 1]


def test_why_a_request_with_a_key_was_not_cached_is_logged_once_for_a_route(
    caplog: pytest.LogCaptureFixture,
) -> None:
    kept = Kept()
    with caplog.at_level(logging.WARNING, logger="paceapi"), TestClient(a_site(kept)) as client:
        made(client, A, B)
    (logged,) = [record.getMessage() for record in caplog.records]
    assert "me()" in logged
    assert "x-api-key" in logged
    assert 'Cache(credentials=["Authorization", "Cookie", "x-api-key"])' in logged


def behind_the_middleware(
    kept: Kept, credentials: Sequence[str] | None = None, *, needed: bool = True
) -> FastAPI:
    """An app behind the middleware, with a route for whoever a key names and one for anyone.

    Args:
        kept: The cache the middleware keeps responses in.
        credentials: What the middleware is told of, where that is not its default.
        needed: Whether a request without a key is turned away.
    """
    app = FastAPI()
    app.add_middleware(
        ResponseCacheMiddleware, namespace=kept.pages, resource="site", credentials=credentials
    )
    scheme = APIKeyHeader(name="X-API-Key", auto_error=needed)

    @app.get("/me")
    async def me(key: Annotated[str | None, Depends(scheme)]) -> dict[str, object]:
        return {"made": kept.called()}

    @app.get("/open")
    async def open_to_all() -> dict[str, object]:
        return {"made": kept.called()}

    return app


def test_the_middleware_does_not_store_what_was_made_for_an_api_key() -> None:
    kept = Kept()
    with TestClient(behind_the_middleware(kept)) as client:
        assert made(client, A, B, A) == [1, 2, 3]
        assert client.get("/me", headers=B).headers["cache-status"] == MADE
        # A route that reads no key is kept for a request that happens to carry one.
        opened = [client.get("/open", headers=A), client.get("/open", headers=B)]
    assert [answer.json()["made"] for answer in opened] == [5, 5]
    assert opened[0].headers["cache-status"] == STORED


def test_the_middleware_told_of_the_header_passes_such_a_request_by() -> None:
    kept = Kept()
    with TestClient(behind_the_middleware(kept, [*BY_HEADER, "X-API-Key"])) as client:
        assert made(client, A, B) == [1, 2]
        assert client.get("/me", headers=A).headers["cache-status"] == BYPASSED


def test_the_middleware_stores_nothing_for_a_route_whose_key_it_was_not_told_of() -> None:
    # A request is looked for before it is matched to a route. Kept for a request
    # without a key, a response would be sent to the next request with one.
    kept = Kept()
    with TestClient(behind_the_middleware(kept, needed=False)) as client:
        assert made(client, {}, {}, A, {}) == [1, 2, 3, 4]


def test_the_middleware_told_of_the_header_keeps_what_was_made_for_nobody() -> None:
    kept = Kept()
    told = [*BY_HEADER, "X-API-Key"]
    with TestClient(behind_the_middleware(kept, told, needed=False)) as client:
        assert made(client, {}, {}, A, {}) == [1, 1, 2, 1]


def test_why_the_middleware_stored_nothing_is_logged_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    kept = Kept()
    app = behind_the_middleware(kept, needed=False)
    with caplog.at_level(logging.WARNING, logger="paceapi"), TestClient(app) as client:
        made(client, {}, A, {})
    (logged,) = [record.getMessage() for record in caplog.records]
    assert "GET /me" in logged
    assert "x-api-key" in logged
    assert 'credentials=["Authorization", "Cookie", "x-api-key"]' in logged


def current_key() -> str:
    """Who a request is from, left for an app to say how that is found out."""
    raise NotImplementedError


@pytest.mark.parametrize(
    "real", [key_of, KEY, traced_key], ids=["a dependency", "the scheme", "the scheme, wrapped"]
)
def test_a_scheme_put_in_place_of_a_dependency_says_who_a_request_is_from(real: Scheme) -> None:
    kept, app = Kept(), FastAPI()
    app.dependency_overrides[current_key] = real

    @app.get("/me")
    @kept.pages.response("me")
    async def me(key: Annotated[str, Depends(current_key)]) -> dict[str, object]:
        return {"made": kept.called()}

    with TestClient(app) as client:
        assert made(client, A, B, A) == [1, 2, 3]


@pytest.mark.skipif(not hasattr(APIRouter, "frontend"), reason="this FastAPI serves no frontend")
def test_the_middleware_stores_nothing_of_a_frontend_behind_a_key(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<p>built</p>")
    kept, pages, app = Kept(), APIRouter(), FastAPI()
    pages.frontend("/", directory=tmp_path)
    app.include_router(pages, dependencies=[Security(KEY)])
    app.add_middleware(ResponseCacheMiddleware, namespace=kept.pages, resource="site")
    with TestClient(app) as client:
        assert client.get("/index.html", headers=A).status_code == 200
        # Not what the request with a key was sent.
        assert client.get("/index.html").status_code in {401, 403}


class KnownByKey(AuthenticationBackend):
    """Authentication by the key the route's scheme reads. One user may hold two keys."""

    async def authenticate(self, conn: HTTPConnection) -> tuple[AuthCredentials, BaseUser] | None:
        key = conn.headers.get("x-api-key")
        return (AuthCredentials(["authenticated"]), Member(key[0])) if key else None


def test_a_user_the_apps_authentication_knows_is_kept_for_by_user_and_by_key() -> None:
    kept = Kept()
    app = a_site(kept)
    app.add_middleware(AuthenticationMiddleware, backend=KnownByKey())
    again = {"X-API-Key": "a2"}  # the same user's other key
    with TestClient(app) as client:
        assert made(client, A, B, A, B, again, again) == [1, 2, 1, 2, 3, 3]
