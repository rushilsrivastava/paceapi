"""A route whose responses are each their entity's own: `private=True`."""

import logging
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.security import APIKeyHeader
from fastapi.testclient import TestClient

from tests.integrations.responses import (
    ADA,
    BY_HEADER,
    BYPASSED,
    GRACE,
    STORED,
    Kept,
    User,
    said,
    user_id,
)

SIGNED_IN = {
    "Bearer ada": User(id=1, name="Ada"),
    "Bearer ada-again": User(id=1, name="Ada"),  # the token she was given when the first ran out
    "ada-session": User(id=1, name="Ada"),
    "Bearer grace": User(id=2, name="Grace"),
}

AGAIN = {"Authorization": "Bearer ada-again"}
BY_COOKIE = {"Cookie": "session=ada-session; seen=1"}
UNSEEN = {"X-Session": "Bearer ada"}
"""Signed in by a header the cache is not told of: to the cache, a request from nobody."""


def whoever(request: Request) -> User:
    """Whoever signed in: with a token, a session cookie, or a header of the app's own."""
    by = (
        request.headers.get("authorization")
        or request.cookies.get("session")
        or request.headers.get("x-session")
    )
    if by not in SIGNED_IN:
        raise HTTPException(401, "Not signed in")
    return SIGNED_IN[by]


Whoever = Annotated[User, Depends(whoever)]


def test_a_private_route_keeps_one_response_for_each_entity_however_they_signed_in() -> None:
    # The entity is the caller, so it alone says whose a response is. A token that was
    # rotated and a cookie that changed are the same user, and are sent the same copy.
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/me")
    @kept.users.response("profile", entity=user_id, private=True)
    async def me(user: Whoever) -> dict[str, object]:
        return {"name": user.name, "made": kept.called()}

    changed = {"Cookie": "session=ada-session; seen=2"}
    with TestClient(app) as client:
        for hers in (ADA, AGAIN, BY_COOKIE, changed):
            answer = client.get("/me", headers=hers)
            assert answer.json() == {"name": "Ada", "made": 1}
            assert said(answer) == ["private"]
            assert said(answer, "vary") == ["authorization", "cookie"]
        assert client.get("/me", headers=GRACE).json() == {"name": "Grace", "made": 2}
        assert client.get("/me", headers=ADA).json() == {"name": "Ada", "made": 1}
        assert client.get("/me").status_code == 401  # and still nobody is let in unasked
    assert kept.watching.told == ["miss", "set", "hit", "hit", "hit", "miss", "set", "hit"]
    assert {event.entity for event in kept.watching.events} == {"1", "2"}
    assert kept.calls == 2


def test_what_a_private_route_keeps_is_invalidated_with_its_entity() -> None:
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/me")
    @kept.users.response("profile", entity=user_id, private=True)
    async def me(user: Whoever) -> int:
        return kept.called()

    @app.put("/me")
    @kept.users.invalidates("profile", entity=user_id)
    async def change(user: Whoever) -> str:
        return "changed"

    with TestClient(app) as client:
        assert client.get("/me", headers=ADA).json() == 1
        assert client.get("/me", headers=GRACE).json() == 2
        assert client.put("/me", headers=BY_COOKIE).json() == "changed"
        assert client.get("/me", headers=AGAIN).json() == 3  # hers, whatever she asks with
        assert client.get("/me", headers=GRACE).json() == 2


def test_a_private_route_keeps_for_someone_the_cache_cannot_tell_from_another(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The cache was not told what its callers sign in with, so a route that keeps each
    # caller's own keeps nothing for them. This one says whose each response is itself.
    kept, app = Kept(), FastAPI()

    @app.get("/me")
    @kept.users.response("profile", entity=user_id, private=True)
    async def me(user: Whoever) -> int:
        return kept.called()

    with TestClient(app) as client, caplog.at_level(logging.WARNING, logger="paceapi"):
        assert [client.get("/me", headers=ADA).json() for _ in range(2)] == [1, 1]
        assert client.get("/me", headers=AGAIN).json() == 1
        assert client.get("/me", headers=GRACE).json() == 2
    assert caplog.records == []


def test_a_private_route_keeps_for_a_caller_a_security_scheme_names() -> None:
    kept, app = Kept(), FastAPI()
    accounts = {"acme-key": 7, "globex-key": 8}
    api_key = APIKeyHeader(name="X-API-Key")

    def account(key: Annotated[str, Depends(api_key)]) -> int:
        return accounts[key]

    @app.get("/usage")
    @kept.users.response("usage", entity="account", private=True, client_ttl=30)
    async def usage(account: Annotated[int, Depends(account)]) -> int:
        return kept.called()

    acme, globex = {"X-API-Key": "acme-key"}, {"X-API-Key": "globex-key"}
    with TestClient(app) as client:
        assert [client.get("/usage", headers=acme).json() for _ in range(2)] == [1, 1]
        theirs = client.get("/usage", headers=globex)
        assert theirs.json() == 2
        assert sorted(said(theirs)) == ["max-age=30", "private"]
        assert said(theirs, "vary") == ["authorization", "cookie", "x-api-key"]


def test_a_private_response_is_private_whoever_the_cache_takes_its_request_to_be_from() -> None:
    # The app knows this caller by a header the cache was not told of. The response is one
    # entity's all the same: no cache further on may store it, as it could not tell the
    # next caller's request from this one.
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/me")
    @kept.users.response("profile", entity=user_id, private=True, client_ttl=30)
    async def me(user: Whoever) -> int:
        return kept.called()

    with TestClient(app) as client:
        made = client.get("/me", headers=UNSEEN)
        again = client.get("/me", headers=UNSEEN)
        assert (made.json(), again.json()) == (1, 1)
        assert made.headers["cache-status"] == STORED
        for answer in (made, again):
            assert sorted(said(answer)) == ["no-store", "private"]
            assert said(answer, "vary") == ["authorization", "cookie"]
        by_token = client.get("/me", headers=ADA)
        assert by_token.json() == 1  # the same entity, so the same copy
        assert sorted(said(by_token)) == ["max-age=30", "private"]


def test_an_endpoint_cannot_call_public_what_a_private_route_sends(
    caplog: pytest.LogCaptureFixture,
) -> None:
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/me")
    @kept.users.response("profile", entity=user_id, private=True)
    async def me(user: Whoever, response: Response) -> int:
        response.headers["Cache-Control"] = "public, max-age=60"
        return kept.called()

    with TestClient(app) as client, caplog.at_level(logging.WARNING, logger="paceapi"):
        for _ in range(2):  # made, and then sent from what is kept
            unseen = client.get("/me", headers=UNSEEN)
            assert sorted(said(unseen)) == ["max-age=60", "no-store", "private"]
        assert sorted(said(client.get("/me", headers=ADA))) == ["max-age=60", "private"]
    warned = [record.getMessage() for record in caplog.records]
    assert len(warned) == 1  # once for the route, however many requests
    assert (
        "me() says its response is public (Cache-Control), and its route is private=True"
        in (warned[0])
    )


def test_what_an_endpoint_says_is_one_callers_is_kept_on_a_private_route() -> None:
    # On a route that shares its responses, either header means the response is not one to
    # keep. Here each is kept as its entity's own, which is what the headers say of it.
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/me")
    @kept.users.response("profile", entity=user_id, private=True)
    async def me(user: Whoever) -> Response:
        headers = {"Cache-Control": "private, max-age=5", "Vary": "Authorization"}
        return Response(str(kept.called()), headers=headers)

    with TestClient(app) as client:
        assert [client.get("/me", headers=ADA).text for _ in range(2)] == ["1", "1"]
        again = client.get("/me", headers=AGAIN)
        assert again.text == "1"
        assert sorted(said(again)) == ["max-age=5", "private"]


def test_a_private_route_keeps_nothing_for_a_request_that_is_about_nobody() -> None:
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/greeting")
    @kept.users.response("greeting", entity="user_id", private=True, client_ttl=30)
    async def greeting(user_id: int | None = None) -> int:
        return kept.called()

    with TestClient(app) as client:
        assert client.get("/greeting").json() == 1
        again = client.get("/greeting")
        assert again.json() == 2
        assert again.headers["cache-status"] == BYPASSED
        assert sorted(said(again)) == ["no-store", "private"]  # not kept, and private still
    assert kept.watching.told == ["skip", "skip"]


def test_a_private_route_has_to_say_whose_each_response_is() -> None:
    users = Kept().users
    with pytest.raises(TypeError, match=r"private=True keeps one response for each entity.*\."):
        users.response("profile", private=True)
    # A handle with an entity already keeps the one response for everyone who asks.
    with pytest.raises(TypeError, match=r"pass entity=.*on the namespace itself\."):
        users.entity(5).response("profile", private=True)


def test_a_route_is_private_or_shared_and_not_both() -> None:
    users = Kept().users
    with pytest.raises(TypeError, match="shared=True and private=True cannot both be set"):
        users.response("profile", entity="user_id", shared=True, private=True)
