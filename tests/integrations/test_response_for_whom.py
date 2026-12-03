"""Who a kept response is for: nobody is sent what was made for somebody else."""

import logging

import pytest
from fastapi import Depends, FastAPI, Response
from fastapi.testclient import TestClient

from paceapi import Cache
from tests.integrations.responses import (
    ADA,
    BYPASSED,
    GRACE,
    MADE,
    STORED,
    CurrentUser,
    Kept,
    current_user,
    user_id,
    user_name,
)


def test_a_request_that_says_who_it_is_from_is_not_sent_what_is_kept_for_anyone() -> None:
    # The route is behind a login and nothing says whose each response is. Kept as it
    # is told by the request alone, Ada's would be sent to Grace.
    kept, app = Kept(), FastAPI()

    @app.get("/me")
    @kept.pages.response("me")
    async def me(user: CurrentUser) -> dict[str, object]:
        return {"secret_of": user.name, "made": kept.called()}

    with TestClient(app) as client:
        assert client.get("/me", headers=ADA).json() == {"secret_of": "Ada", "made": 1}
        hers = client.get("/me", headers=ADA)
        assert hers.json() == {"secret_of": "Ada", "made": 2}  # made each time, and never kept
        assert hers.headers["cache-status"] == BYPASSED
        assert "etag" not in hers.headers
        assert client.get("/me", headers=GRACE).json() == {"secret_of": "Grace", "made": 3}
    assert kept.watching.told == ["skip", "skip", "skip"]


@pytest.mark.parametrize("says_who", [{"Authorization": "Bearer x"}, {"Cookie": "session=x"}])
def test_what_is_kept_for_anyone_stays_for_those_who_do_not_say_who_they_are(
    says_who: dict[str, str],
) -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/page")
    @kept.pages.response("page")
    async def page() -> int:
        return kept.called()

    with TestClient(app) as client:
        assert client.get("/page").json() == 1
        assert client.get("/page", headers=says_who).json() == 2  # not read
        assert client.get("/page").json() == 1  # and not kept in its place
        assert client.get("/page", headers=says_who).headers["cache-status"] == BYPASSED


def test_a_route_can_say_its_response_is_shared_by_everyone_who_is_let_in() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/plans", dependencies=[Depends(current_user)])
    @kept.pages.response("plans", shared=True)
    async def plans() -> int:
        return kept.called()

    with TestClient(app) as client:
        assert client.get("/plans", headers=ADA).json() == 1
        theirs = client.get("/plans", headers=GRACE)
        assert theirs.json() == 1
        assert theirs.headers["cache-status"].startswith("paceapi; hit")
        assert client.get("/plans").status_code == 401  # shared by those who are let in, only


def test_a_route_that_tells_callers_apart_keeps_what_they_ask_for() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/scoped")
    @kept.users.response("scoped", entity=user_id)
    async def scoped(user: CurrentUser) -> int:
        return kept.called()

    @app.get("/keyed")
    @kept.pages.response("keyed", key=user_name)
    async def keyed(user: CurrentUser) -> int:
        return kept.called()

    @app.get("/varied")
    @kept.pages.response("varied", vary=["authorization"])
    async def varied(user: CurrentUser) -> int:
        return kept.called()

    with TestClient(app) as client:
        for path in ("/scoped", "/keyed", "/varied"):
            hers = client.get(path, headers=ADA).json()
            assert client.get(path, headers=GRACE).json() != hers
            assert client.get(path, headers=ADA).json() == hers
            assert client.get(path, headers=ADA).headers["cache-status"].startswith("paceapi; hit")
        # A header the route varies by is told apart; another that says who is not.
        with_cookie = client.get("/varied", headers={**ADA, "Cookie": "session=x"})
        assert with_cookie.headers["cache-status"] == BYPASSED


def test_a_route_is_said_once_why_nothing_of_it_is_kept(caplog: pytest.LogCaptureFixture) -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/me")
    @kept.pages.response("me")
    async def me(user: CurrentUser) -> int:
        return kept.called()

    with caplog.at_level(logging.WARNING, logger="paceapi"), TestClient(app) as client:
        for _ in range(3):
            client.get("/me", headers=ADA)
    (said,) = [record.getMessage() for record in caplog.records]
    assert "me()" in said
    assert "entity=" in said
    assert "shared=True" in said


def test_private_needs_something_to_tell_one_users_response_from_the_next() -> None:
    kept = Kept()
    with pytest.raises(TypeError, match="private=True says a response is for one user"):
        kept.pages.response("me", private=True)
    with pytest.raises(TypeError, match="private=True says a response is for one user"):
        kept.pages.response("me", private=True, vary=["Accept-Language"])  # not who it is from
    # Any of these says whose it is.
    kept.users.response("me", private=True, entity=user_id)
    kept.users.entity(1).response("me", private=True)
    kept.pages.response("me", private=True, key=user_name)
    kept.pages.response("me", private=True, vary=["Authorization"])
    kept.pages.response("me", private=True, vary=["Accept-Language", "cookie"])
    with pytest.raises(TypeError, match="shared must be True or False"):
        kept.pages.response("me", shared="yes")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]


def test_what_an_endpoint_calls_private_is_kept_only_for_one_entity() -> None:
    # Whatever else the route says: a key or a header may tell users apart, or may not.
    kept, app = Kept(), FastAPI()

    @app.get("/built")
    @kept.pages.response("built", private=True, key=user_name)
    async def built(user: CurrentUser) -> Response:
        return Response(str(kept.called()), headers={"Cache-Control": "private, max-age=5"})

    @app.get("/returned")
    @kept.pages.response("returned", shared=True)
    async def returned(response: Response) -> int:
        response.headers["Cache-Control"] = "private"
        return kept.called()

    @app.get("/theirs")
    @kept.users.response("theirs", entity=user_id)
    async def theirs(user: CurrentUser, response: Response) -> int:
        response.headers["Cache-Control"] = "private"
        return kept.called()

    with TestClient(app) as client:
        assert [client.get("/built", headers=ADA).text for _ in range(2)] == ["1", "2"]
        assert client.get("/built", headers=ADA).headers["cache-status"] == MADE
        assert [client.get("/returned").json() for _ in range(2)] == [4, 5]
        assert [client.get("/theirs", headers=ADA).json() for _ in range(2)] == [6, 6]
        assert client.get("/theirs", headers=GRACE).headers["cache-status"] == STORED


def test_a_cache_with_no_time_to_live_is_told_so_before_whose_it_is() -> None:
    with pytest.raises(TypeError, match="ttl"):
        Cache().namespace("page").response("count", private=True)
