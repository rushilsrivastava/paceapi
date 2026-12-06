"""A kept response and HTTP: what a request may ask, validators, and what a client is told."""

from typing import Annotated

import pytest
from fastapi import Depends, FastAPI, Response
from fastapi.testclient import TestClient

from tests.integrations.responses import ADA, BY_HEADER, BYPASSED, STORED, Kept


def counting(kept: Kept, **options: object) -> FastAPI:
    app = FastAPI()

    @app.get("/count")
    @kept.pages.response("count", **options)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - passed through as given
    async def count() -> int:
        return kept.called()

    return app


@pytest.mark.parametrize(
    "asking",
    [
        {"Cache-Control": "no-cache"},
        {"Cache-Control": "max-age=0"},
        {"cache-control": "No-Cache, max-age=60"},
        {"Pragma": "no-cache"},
    ],
)
def test_a_request_can_ask_for_a_response_made_for_it(asking: dict[str, str]) -> None:
    kept = Kept()
    with TestClient(counting(kept)) as client:
        assert client.get("/count").json() == 1
        anew = client.get("/count", headers=asking)
        assert anew.json() == 2
        assert anew.headers["cache-status"] == "paceapi; fwd=request; stored"
        after = client.get("/count")
        assert after.json() == 2  # and what was made for it is what is kept now
        assert after.headers["cache-status"].startswith("paceapi; hit")
    assert kept.watching.told == ["miss", "set", "miss", "set", "hit"]


def test_a_request_can_ask_that_nothing_be_kept() -> None:
    kept = Kept()
    with TestClient(counting(kept)) as client:
        assert client.get("/count").json() == 1
        apart = client.get("/count", headers={"Cache-Control": "no-store"})
        assert apart.json() == 2
        assert apart.headers["cache-status"] == BYPASSED
        assert "etag" not in apart.headers
        assert client.get("/count").json() == 1  # what was kept was neither read nor replaced
    assert kept.watching.told == ["miss", "set", "hit"]


def test_what_a_request_asks_that_is_not_about_this_is_passed_over() -> None:
    kept = Kept()
    with TestClient(counting(kept)) as client:
        assert client.get("/count").json() == 1
        asking = {"Cache-Control": 'max-age=30, ext="no-cache, no-store"', "Pragma": "no-cache"}
        assert client.get("/count", headers=asking).json() == 1


def test_a_response_has_an_etag_and_a_client_that_has_it_is_told_so() -> None:
    kept = Kept()
    with TestClient(counting(kept, client_ttl=30, vary=["Accept"])) as client:
        made = client.get("/count")
        tag = made.headers["etag"]
        assert tag.startswith('"')  # of the bytes that are sent, and sent again as they are
        assert client.get("/count").headers["etag"] == tag
        same = client.get("/count", headers={"If-None-Match": tag})
        assert same.status_code == 304
        assert same.content == b""
        assert same.headers["etag"] == tag
        assert same.headers["cache-control"] == "max-age=30"
        assert same.headers["vary"] == "Accept, Authorization, Cookie"
        assert same.headers["cache-status"].startswith("paceapi; hit")
        assert "content-type" not in same.headers
        for also in (f"W/{tag}", f'"other", {tag}', "*"):
            assert client.get("/count", headers={"If-None-Match": also}).status_code == 304
        other = client.get("/count", headers={"If-None-Match": '"other"'})
        assert (other.status_code, other.json()) == (200, 1)
    assert kept.calls == 1


def test_a_client_that_has_what_was_just_made_is_told_so_as_well() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/steady")
    @kept.pages.response("steady")
    async def steady() -> str:
        kept.called()
        return "the same every time"

    with TestClient(app) as client:
        tag = client.get("/steady").headers["etag"]
        kept.clock.advance(61)
        again = client.get("/steady", headers={"If-None-Match": tag})
        assert again.status_code == 304  # made again, and found to be what the client has
        assert again.headers["cache-status"] == STORED
    assert kept.calls == 2


def test_a_client_is_told_what_it_may_keep_only_as_far_as_the_route_says() -> None:
    kept = Kept(BY_HEADER)
    with TestClient(counting(kept)) as client:
        assert "cache-control" not in client.get("/count").headers
        assert "cache-control" not in client.get("/count").headers
        # Whoever says who they are is sent what is theirs alone, and is told so.
        assert client.get("/count", headers=ADA).headers["cache-control"] == "private"
        assert client.get("/count", headers=ADA).headers["cache-control"] == "private"
    with TestClient(counting(Kept(BY_HEADER), client_ttl=30)) as client:
        assert client.get("/count").headers["cache-control"] == "max-age=30"
        assert client.get("/count", headers=ADA).headers["cache-control"] == "private, max-age=30"
        assert client.get("/count", headers=ADA).headers["cache-control"] == "private, max-age=30"


def test_what_the_endpoint_says_about_keeping_stands() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/own")
    @kept.pages.response("own", client_ttl=30)
    async def own(response: Response) -> int:
        response.headers["Cache-Control"] = "max-age=5"
        return kept.called()

    with TestClient(app) as client:
        assert client.get("/own").headers["cache-control"] == "max-age=5"
        assert client.get("/own").headers["cache-control"] == "max-age=5"
    assert kept.calls == 1


def test_what_the_endpoint_puts_on_its_response_is_sent_again_and_what_others_put_is_not() -> None:
    kept, app = Kept(), FastAPI()
    seen = iter(range(1, 100))

    def numbered(response: Response) -> None:
        # As a rate limit puts its headers on: for this request, and no other.
        response.headers["X-Request-Number"] = str(next(seen))

    @app.get("/page")
    @kept.pages.response("page")
    async def page(response: Response, _: Annotated[None, Depends(numbered)]) -> list[int]:
        response.headers["X-Total-Count"] = "42"
        response.headers.append("Link", "</page?p=2>; rel=next")
        response.headers.append("Link", "</page?p=9>; rel=last")
        response.status_code = 203
        return [kept.called()]

    with TestClient(app) as client:
        for expected in ("1", "2"):
            got = client.get("/page")
            assert (got.status_code, got.json()) == (203, [1])
            assert got.headers["x-total-count"] == "42"
            assert got.headers.get_list("link") == [
                "</page?p=2>; rel=next",
                "</page?p=9>; rel=last",
            ]
            assert got.headers["x-request-number"] == expected
    assert kept.calls == 1


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"client_ttl": -1}, "client_ttl must be zero or more"),
        ({"client_ttl": "30"}, "client_ttl must be a number of seconds"),
        ({"shared": "yes"}, "shared must be True or False"),
        ({"private": "yes"}, "private must be True or False"),
        ({"vary": "Accept"}, "vary must be a list of header names"),
        ({"vary": [1]}, "vary must be a list of header names"),
        ({"vary": ["*"]}, "vary cannot be"),
        ({"methods": "GET"}, "methods must be a list of method names"),
        ({"methods": []}, "methods must name at least one method"),
    ],
)
def test_options_that_make_no_sense_are_refused_where_the_route_is_written(
    options: dict[str, object], message: str
) -> None:
    with pytest.raises((TypeError, ValueError), match=message):
        counting(Kept(), **options)


@pytest.mark.parametrize(
    "names", [["Accept-Language, Cookie"], ["Accept Language"], ["Accept-Language:"], [""]]
)
def test_a_vary_that_could_never_be_a_header_name_is_refused(names: list[str]) -> None:
    with pytest.raises(ValueError, match="vary must be a list of header names"):
        counting(Kept(), vary=names)
