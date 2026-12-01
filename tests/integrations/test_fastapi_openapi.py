"""The 429 of a rate limit, in the app's OpenAPI document."""

from collections.abc import Mapping
from typing import cast

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient

from paceapi import Decision, FixedWindow, Limiter
from paceapi.integrations.fastapi import too_many_requests
from paceapi.integrations.starlette import PaceMiddleware
from paceapi.ratelimit.headers import X_RATE_LIMIT, HeaderStyle
from paceapi.testing import FrozenClock

X_HEADERS = {"X-RateLimit-Limit", "X-RateLimit-Remaining", "X-RateLimit-Reset"}


def new_limiter(headers: HeaderStyle | None = X_RATE_LIMIT) -> Limiter:
    return Limiter(clock=FrozenClock(), algorithm=FixedWindow(), headers=headers)


def responses(app: FastAPI, path: str, method: str = "get") -> dict[str, dict[str, object]]:
    """What the app's OpenAPI document says one operation can answer."""
    document = app.openapi()
    return cast("dict[str, dict[str, object]]", document["paths"][path][method]["responses"])


def test_a_route_documents_the_429_it_is_given() -> None:
    limiter = new_limiter()
    app = FastAPI()
    limit = Depends(limiter.limit("5/minute"))

    @app.get("/search", dependencies=[limit], responses=too_many_requests(limiter))
    async def search() -> dict[str, str]:
        return {}

    @app.get("/plain")
    async def plain() -> dict[str, str]:
        return {}

    documented = responses(app, "/search")
    assert sorted(documented) == ["200", "429"]
    assert documented["429"]["description"] == "Too many requests"
    assert documented["429"]["content"] == {
        "application/json": {
            "schema": {
                "type": "object",
                "properties": {"detail": {"type": "string"}},
                "required": ["detail"],
            },
            "example": {"detail": "Rate limit exceeded. Try again in 30 seconds."},
        }
    }
    headers = cast("dict[str, dict[str, object]]", documented["429"]["headers"])
    assert set(headers) == {"Retry-After", *X_HEADERS}
    assert headers["Retry-After"] == {
        "description": "Whole seconds to wait before trying again.",
        "schema": {"type": "integer"},
    }
    assert headers["X-RateLimit-Remaining"] == {
        "description": "How many requests are left right now.",
        "schema": {"type": "integer"},
    }
    assert sorted(responses(app, "/plain")) == ["200"]


def test_what_is_documented_is_what_a_caller_over_the_limit_is_sent() -> None:
    limiter = new_limiter()
    app = FastAPI()
    limit = Depends(limiter.limit("1/minute"))

    @app.get("/search", dependencies=[limit], responses=too_many_requests(limiter))
    async def search() -> dict[str, str]:
        return {}

    with TestClient(app) as client:
        client.get("/search")
        refused = client.get("/search")
    documented = responses(app, "/search")["429"]
    assert refused.status_code == 429
    for name in cast("dict[str, object]", documented["headers"]):
        assert name.lower() in refused.headers
    assert set(refused.json()) == {"detail"}


def test_a_router_documents_it_for_all_of_its_routes() -> None:
    limiter = new_limiter()
    app = FastAPI()
    limit = Depends(limiter.limit("5/minute"))
    router = APIRouter(prefix="/v1", dependencies=[limit], responses=too_many_requests(limiter))

    @router.get("/a")
    async def a() -> dict[str, str]:
        return {}

    @router.post("/b")
    async def b() -> dict[str, str]:
        return {}

    @app.get("/plain")
    async def plain() -> dict[str, str]:
        return {}

    app.include_router(router, prefix="/api")
    assert "429" in responses(app, "/api/v1/a")
    assert "429" in responses(app, "/api/v1/b", "post")
    assert "429" not in responses(app, "/plain")


def test_the_app_documents_it_for_every_route_as_a_limit_in_the_middleware_needs() -> None:
    limiter = new_limiter()
    app = FastAPI(responses=too_many_requests(limiter))
    app.add_middleware(PaceMiddleware, limiter=limiter, limit="100/minute")

    @app.get("/a")
    async def a() -> dict[str, str]:
        return {}

    router = APIRouter()

    @router.get("/b")
    async def b() -> dict[str, str]:
        return {}

    app.include_router(router)
    assert "429" in responses(app, "/a")
    assert "429" in responses(app, "/b")


def test_a_limiter_that_sends_no_headers_documents_retry_after_alone() -> None:
    quiet = too_many_requests(new_limiter(headers=None))
    assert set(cast("dict[str, object]", quiet[429]["headers"])) == {"Retry-After"}


class Terse:
    """A header style of an app's own."""

    def headers(self, decision: Decision) -> Mapping[str, str]:
        return {"X-Left": str(decision.remaining), "X-Plan": "free"}


def test_a_header_style_of_ones_own_is_documented_by_the_names_it_sends() -> None:
    documented = too_many_requests(new_limiter(headers=Terse()))
    headers = cast("dict[str, dict[str, object]]", documented[429]["headers"])
    assert set(headers) == {"Retry-After", "X-Left", "X-Plan"}
    assert headers["X-Left"] == {
        "description": "Where the caller stands against the rate limit.",
        "schema": {"type": "integer"},
    }
    assert headers["X-Plan"]["schema"] == {"type": "string"}


def test_several_limiters_document_the_headers_of_them_all() -> None:
    documented = too_many_requests(new_limiter(), new_limiter(headers=Terse()))
    headers = cast("dict[str, object]", documented[429]["headers"])
    assert set(headers) == {"Retry-After", *X_HEADERS, "X-Left", "X-Plan"}


def test_it_sits_beside_the_responses_a_route_documents_itself() -> None:
    limiter = new_limiter()
    app = FastAPI()

    @app.get(
        "/items/{item}",
        responses={**too_many_requests(limiter), 404: {"description": "No such item"}},
    )
    async def read(item: int) -> dict[str, int]:
        return {"item": item}

    assert sorted(responses(app, "/items/{item}")) == ["200", "404", "422", "429"]


def test_each_call_makes_a_description_of_its_own() -> None:
    limiter = new_limiter()
    first = too_many_requests(limiter)
    first[429]["description"] = "Slow down"
    cast("dict[str, object]", first[429]["headers"]).clear()
    again = too_many_requests(limiter)
    assert again[429]["description"] == "Too many requests"
    assert "Retry-After" in cast("dict[str, object]", again[429]["headers"])


def test_it_needs_the_limiters_whose_429_it_describes() -> None:
    with pytest.raises(TypeError, match="needs at least one limiter"):
        too_many_requests()
    with pytest.raises(TypeError, match="takes limiters"):
        too_many_requests(cast("Limiter", "5/minute"))
