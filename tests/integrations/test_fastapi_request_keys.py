"""A key that asks for a `Request`, where there is none to give it."""

from typing import Annotated, cast

import pytest
from fastapi import Depends, FastAPI, Request, WebSocket
from fastapi.testclient import TestClient

from paceapi import Limiter, client_ip, combine


def tenant(request: Request) -> str:
    return request.headers.get("x-tenant", "nobody")


NO_REQUEST = cast("Request", object())
"""What a key is left with where FastAPI has no request to pass it."""


def tenant_if_asked(request: Request = NO_REQUEST) -> str:
    return "nobody" if request is NO_REQUEST else "somebody"


class Tenants:
    """Names a caller by a header, and counts how often it is asked."""

    def __init__(self) -> None:
        self.asked = 0

    def __call__(self, request: Annotated[Request, "the request"]) -> str:
        self.asked += 1
        return request.headers.get("x-tenant", "nobody")


def a_socket_limited_by(key: object) -> FastAPI:
    app = FastAPI()

    @app.websocket("/ws", dependencies=[Depends(Limiter().limit("5/minute", key=key))])  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - any key a test has
    async def ws(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text("hello")
        await websocket.close()

    return app


@pytest.mark.parametrize(
    ("key", "named"),
    [(tenant, "tenant"), (Tenants(), "Tenants"), (combine(tenant, client_ip), "tenant")],
)
def test_a_key_that_asks_for_a_request_says_what_to_do_on_a_websocket(
    key: object, named: str
) -> None:
    # FastAPI has no request to pass it, and calls it without: "tenant() missing 1
    # required positional argument", which says nothing of what to change.
    said = rf"The key {named} takes `request: Request`.*Annotate the parameter `HTTPConnection`"
    with (
        TestClient(a_socket_limited_by(key)) as client,
        pytest.raises(TypeError, match=said),
        client.websocket_connect("/ws"),
    ):
        pass


def test_a_key_that_can_do_without_a_request_is_left_to_on_a_websocket() -> None:
    with (
        TestClient(a_socket_limited_by(tenant_if_asked)) as client,
        client.websocket_connect("/ws") as socket,
    ):
        assert socket.receive_text() == "hello"


def test_a_key_that_asks_for_a_request_is_still_the_endpoints_own_dependency() -> None:
    # Asked once for a request, by the limit and the endpoint between them.
    tenants, app = Tenants(), FastAPI()

    @app.get("/", dependencies=[Depends(Limiter().limit("5/minute", key=tenants))])
    async def read(who: Annotated[str, Depends(tenants)]) -> str:
        return who

    with TestClient(app) as client:
        assert client.get("/", headers={"X-Tenant": "acme"}).json() == "acme"
    assert tenants.asked == 1
    assert "connection" not in str(app.openapi())  # and nothing of the check is documented


def test_a_key_replaced_through_dependency_overrides_is_not_checked_for_what_it_was() -> None:
    # FastAPI calls what the key was replaced with, which needs no request.
    app = a_socket_limited_by(tenant)
    app.dependency_overrides[tenant] = lambda: "tenant:1"
    with TestClient(app) as client, client.websocket_connect("/ws") as socket:
        assert socket.receive_text() == "hello"


class Signed(Request):
    """A request of an app's own kind."""


def of_a_kind(request: Signed) -> str:
    return request.headers.get("x-tenant", "nobody")


def written_as_text(request: "Request") -> str:
    return request.headers.get("x-tenant", "nobody")


def who() -> str:
    return "ada"


def after_another(user: Annotated[str, Depends(who)], request: Request) -> str:
    return f"{user}:{request.headers.get('x-tenant', 'nobody')}"


@pytest.mark.parametrize(
    ("key", "named"),
    [
        (of_a_kind, "of_a_kind"),
        (written_as_text, "written_as_text"),
        (after_another, "after_another"),
    ],
)
def test_a_request_is_asked_for_in_more_ways_than_one(key: object, named: str) -> None:
    # A subclass of it, its name written as text, and a parameter that is not the first.
    said = rf"The key {named} takes `request: Request`.*Annotate the parameter `HTTPConnection`"
    with (
        TestClient(a_socket_limited_by(key)) as client,
        pytest.raises(TypeError, match=said),
        client.websocket_connect("/ws"),
    ):
        pass
