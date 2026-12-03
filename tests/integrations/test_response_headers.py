"""What a kept response is sent with, and what on a response says it is not to be kept."""

from typing import Annotated

import pytest
from fastapi import Depends, FastAPI, Response
from fastapi.responses import RedirectResponse
from fastapi.testclient import TestClient
from starlette.responses import PlainTextResponse

from paceapi import Cache
from paceapi.testing import FrozenClock
from tests.integrations.responses import (
    ADA,
    BY_HEADER,
    BYPASSED,
    MADE,
    STORED,
    CurrentUser,
    Kept,
    user_id,
)


def directives(response: object) -> set[str]:
    said = getattr(response, "headers", {}).get("cache-control", "")
    return {each.strip() for each in said.split(",") if each.strip()}


@pytest.mark.parametrize("own", ["Accept-Language", "*", "Accept, Accept-Language"])
def test_a_response_that_depends_on_a_header_the_route_did_not_declare_is_not_kept(
    own: str,
) -> None:
    # Kept, what was made for one language would be sent to a request in another.
    kept, app = Kept(), FastAPI()

    @app.get("/built")
    @kept.pages.response("built", vary=["Accept"])
    async def built() -> Response:
        return PlainTextResponse(str(kept.called()), headers={"Vary": own})

    @app.get("/returned")
    @kept.pages.response("returned", vary=["Accept"])
    async def returned(response: Response) -> int:
        response.headers["Vary"] = own
        return kept.called()

    with TestClient(app) as client:
        assert [client.get("/built").text for _ in range(2)] == ["1", "2"]
        assert client.get("/built").headers["cache-status"] == MADE
        assert [client.get("/returned").json() for _ in range(2)] == [4, 5]


def test_what_the_endpoint_and_the_route_vary_by_are_sent_together() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/built")
    @kept.pages.response("built", vary=["accept-language", "X-Tenant"])
    async def built() -> Response:
        response = PlainTextResponse(str(kept.called()))
        response.headers.append("Vary", "Accept-Language")
        response.headers.append("Vary", "X-Tenant")  # on a line of its own
        return response

    def encoded(response: Response) -> None:
        response.headers["Vary"] = "Accept-Encoding"  # as something in front of the route might

    @app.get("/returned")
    @kept.pages.response("returned", vary=["Accept-Encoding", "Accept-Language"])
    async def returned(_: Annotated[None, Depends(encoded)]) -> int:
        return kept.called()

    with TestClient(app) as client:
        for _ in range(2):
            got = client.get("/built")
            assert got.text == "1"
            assert got.headers["vary"] == "Accept-Language, X-Tenant, Authorization, Cookie"
        for _ in range(2):
            got = client.get("/returned")
            assert got.json() == 2
            assert got.headers["vary"] == "Accept-Encoding, Accept-Language, Authorization, Cookie"


def test_what_is_already_said_about_keeping_a_response_is_heeded_and_left() -> None:
    kept, app = Kept(), FastAPI()

    def never(response: Response) -> None:
        response.headers["Cache-Control"] = "private, no-store"

    @app.get("/dependency")
    @kept.pages.response("dependency", client_ttl=300)
    async def dependency(_: Annotated[None, Depends(never)]) -> int:
        return kept.called()

    @app.get("/each-time")
    @kept.pages.response("each-time", client_ttl=300)
    async def each_time() -> Response:
        # "Ask me before you use this again": so it is asked, every time.
        return PlainTextResponse(str(kept.called()), headers={"Cache-Control": "no-cache"})

    with TestClient(app) as client:
        for expected in (1, 2):
            got = client.get("/dependency")
            assert got.json() == expected
            assert got.headers["cache-control"] == "private, no-store"
            assert got.headers["cache-status"] == MADE
        for text in ("3", "4"):
            got = client.get("/each-time")
            assert got.text == text
            assert got.headers["cache-control"] == "no-cache"


def test_a_route_that_is_private_says_so_whatever_else_is_said() -> None:
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/own")
    @kept.users.response("own", entity=user_id, client_ttl=30)
    async def own(user: CurrentUser, response: Response) -> int:
        response.headers["Cache-Control"] = "max-age=5"
        return kept.called()

    @app.get("/already")
    @kept.users.response("already", entity=user_id)
    async def already(user: CurrentUser) -> Response:
        return PlainTextResponse("x", headers={"Cache-Control": "Private, max-age=5"})

    with TestClient(app) as client:
        for _ in range(2):
            assert directives(client.get("/own", headers=ADA)) == {"max-age=5", "private"}
            said = client.get("/already", headers=ADA).headers["cache-control"]
            assert said == "Private, max-age=5"  # said already, and not said twice


def test_private_for_one_header_alone_is_not_private_for_the_response() -> None:
    # `private="Set-Cookie"` keeps a shared cache from storing that one header, and lets
    # it store the rest: the body, which was made for one caller.
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/partly")
    @kept.users.response("partly", entity=user_id)
    async def partly(user: CurrentUser) -> Response:
        said = {"Cache-Control": 'private="X-Session", max-age=5'}
        return PlainTextResponse("hers", headers=said)

    with TestClient(app) as client:
        for _ in range(2):
            said = client.get("/partly", headers=ADA).headers["cache-control"]
            assert said == 'private="X-Session", max-age=5, private'


def test_a_response_that_is_passed_on_still_says_what_the_route_says_of_it() -> None:
    # Whether it is kept here or not, it is for one user, and depends on what it depends on.
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/me")
    @kept.users.response("me", entity=user_id, client_ttl=30, vary=["Accept"])
    async def me(user: CurrentUser) -> int:
        return kept.called()

    @app.get("/maybe")
    @kept.users.response("maybe", entity="who", vary=["Accept"])
    async def maybe(who: int | None = None) -> Response:
        return PlainTextResponse("x", status_code=404 if who else 200)

    with TestClient(app) as client:
        apart = client.get("/me", headers={**ADA, "Cache-Control": "no-store"})
        assert apart.headers["cache-status"] == BYPASSED
        assert apart.headers["cache-control"] == "private"  # and not for how long: nothing was kept
        assert apart.headers["vary"] == "Accept, Authorization, Cookie"
        for path in ("/maybe", "/maybe?who=1"):  # nobody to keep it for; not one to keep
            passed_on = client.get(path)
            # It carried nothing to say who asked, so nothing says it is one caller's.
            assert "cache-control" not in passed_on.headers
            assert passed_on.headers["vary"] == "Accept, Authorization, Cookie"


def test_this_cache_says_how_it_came_by_a_response_after_those_that_said_so_before() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/through")
    @kept.pages.response("through")
    async def through(status: int = 200) -> Response:
        upstream = {"Cache-Status": "ExampleCDN; hit"}
        return PlainTextResponse(str(kept.called()), status_code=status, headers=upstream)

    with TestClient(app) as client:
        assert (
            client.get("/through?status=404").headers["cache-status"] == f"ExampleCDN; hit, {MADE}"
        )
        assert client.get("/through").headers["cache-status"] == f"ExampleCDN; hit, {STORED}"
        # What is kept does not carry what was said of the sending it was made from.
        assert client.get("/through").headers["cache-status"] == "paceapi; hit; ttl=60"


def test_a_client_that_has_it_is_told_so_with_the_headers_that_go_with_that() -> None:
    kept, app = Kept(), FastAPI()
    seen = iter(range(1, 100))

    def numbered(response: Response) -> None:
        response.headers["X-Request-Number"] = str(next(seen))

    @app.get("/built")
    @kept.pages.response("built")
    async def built() -> Response:
        headers = {"Content-Location": "/built/v1", "X-Frame-Options": "DENY", "ETag": '"v1"'}
        return PlainTextResponse("hello", headers=headers)

    @app.get("/returned")
    @kept.pages.response("returned")
    async def returned(_: Annotated[None, Depends(numbered)]) -> str:
        return "hello"

    @app.post("/posted")
    @kept.pages.response("posted", methods=["POST"], key="q")
    async def posted(q: str = "") -> str:
        return "hello"

    with TestClient(app) as client:
        client.get("/built")
        same = client.get("/built", headers={"If-None-Match": '"v1"'})
        assert same.status_code == 304
        assert same.headers["content-location"] == "/built/v1"
        assert same.headers["x-frame-options"] == "DENY"
        assert "content-type" not in same.headers
        assert "content-length" not in same.headers
        # For a value, what was put on this request's response goes with the 304 too.
        tag = client.get("/returned").headers["etag"]
        same = client.get("/returned", headers={"If-None-Match": tag})
        assert same.status_code == 304
        assert same.headers["x-request-number"] == "2"
        # Only for a request that reads: for any other the header means something else.
        tag = client.post("/posted").headers["etag"]
        assert client.post("/posted", headers={"If-None-Match": tag}).status_code == 200
        assert client.post("/posted", headers={"If-None-Match": "*"}).status_code == 200


def test_an_endpoint_that_returns_nothing_is_kept_like_any_other() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/nothing")
    @kept.pages.response("nothing")
    async def nothing(response: Response) -> None:
        kept.called()
        response.headers.append("X-Thing", "once")

    with TestClient(app) as client:
        for _ in range(2):
            got = client.get("/nothing")
            assert got.json() is None
            assert got.headers.get_list("x-thing") == ["once"]
    assert kept.calls == 1


def test_a_redirect_is_not_kept() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/old")
    @kept.pages.response("old")
    async def old() -> Response:
        return RedirectResponse(f"/new/{kept.called()}")

    with TestClient(app, follow_redirects=False) as client:
        assert [client.get("/old").headers["location"] for _ in range(2)] == ["/new/1", "/new/2"]


def test_a_time_to_live_is_spread_by_the_namespaces_jitter() -> None:
    clock, app = FrozenClock(), FastAPI()
    pages = Cache(clock=clock, ttl=100, jitter=0.5).namespace("page")

    @app.get("/page/{number}")
    @pages.response("page")
    async def page(number: int) -> int:
        return number

    with TestClient(app) as client:
        left: set[int] = set()
        for number in range(30):
            client.get(f"/page/{number}")
            said = client.get(f"/page/{number}").headers["cache-status"]
            left.add(int(said.rpartition("ttl=")[2]))
    assert all(49 <= each <= 100 for each in left)
    assert len(left) > 5  # not all kept for the same time
