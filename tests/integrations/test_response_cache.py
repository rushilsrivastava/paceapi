"""A route's response, kept by `@ns.response`: what is kept, for whom, and under what."""

from typing import Annotated

import pytest
from fastapi import APIRouter, Depends, FastAPI, Query
from fastapi.testclient import TestClient

from paceapi.observe import CacheEvent
from tests.integrations.responses import (
    ADA,
    BY_HEADER,
    BYPASSED,
    GRACE,
    STORED,
    CurrentUser,
    Kept,
    Profile,
    User,
    current_user,
    user_id,
    user_name,
)


def test_a_response_is_made_once_and_then_sent_from_what_is_kept() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/items/{item_id}")
    @kept.pages.response("item")
    async def item(item_id: int) -> dict[str, int]:
        return {"item": item_id, "made": kept.called()}

    with TestClient(app) as client:
        first = client.get("/items/7")
        assert (first.status_code, first.json()) == (200, {"item": 7, "made": 1})
        assert first.headers["cache-status"] == STORED
        again = client.get("/items/7")
        assert (again.status_code, again.json()) == (200, {"item": 7, "made": 1})
        assert again.headers["cache-status"] == "paceapi; hit; ttl=60"
        kept.clock.advance(20)
        assert client.get("/items/7").headers["cache-status"] == "paceapi; hit; ttl=40"
        kept.clock.advance(41)
        late = client.get("/items/7")
        assert late.json() == {"item": 7, "made": 2}  # its time was up
        assert late.headers["cache-status"] == STORED
    assert kept.watching.told == ["miss", "set", "hit", "hit", "miss", "set"]


def test_a_time_to_live_of_the_routes_own_comes_before_the_namespaces() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/brief")
    @kept.pages.response("brief", ttl=5)
    async def brief() -> int:
        return kept.called()

    with TestClient(app) as client:
        assert client.get("/brief").json() == 1
        kept.clock.advance(6)
        assert client.get("/brief").json() == 2


def test_a_kept_response_is_never_sent_to_someone_who_has_not_been_let_in() -> None:
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/me")
    @kept.users.response("profile", entity=user_id)
    async def me(user: CurrentUser) -> Profile:
        kept.called()
        return Profile(id=user.id)

    @app.get("/secret", dependencies=[Depends(current_user)])
    @kept.pages.response("secret", shared=True)
    async def secret() -> dict[str, str]:
        kept.called()
        return {"secret": "yes"}

    with TestClient(app) as client:
        for path in ("/me", "/secret"):
            assert client.get(path, headers=ADA).status_code == 200
            assert client.get(path, headers=ADA).headers["cache-status"].startswith("paceapi; hit")
            # It is kept, and still nobody without a name is given it.
            assert client.get(path).status_code == 401
            assert client.get(path, headers={"Authorization": "Bearer mallory"}).status_code == 401
    assert kept.calls == 2


def test_each_entity_has_a_response_of_its_own() -> None:
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/me")
    @kept.users.response("profile", entity=user_id)
    async def me(user: CurrentUser) -> dict[str, object]:
        return {"name": user.name, "made": kept.called()}

    @app.get("/users/{user_id}")
    @kept.users.response("public", entity="user_id")
    async def public(user_id: int) -> dict[str, int]:
        return {"user": user_id, "made": kept.called()}

    with TestClient(app) as client:
        assert client.get("/me", headers=ADA).json() == {"name": "Ada", "made": 1}
        assert client.get("/me", headers=GRACE).json() == {"name": "Grace", "made": 2}
        assert client.get("/me", headers=ADA).json() == {"name": "Ada", "made": 1}
        assert client.get("/users/1").json() == {"user": 1, "made": 3}
        assert client.get("/users/2").json() == {"user": 2, "made": 4}
        assert client.get("/users/1").json() == {"user": 1, "made": 3}


def test_what_is_kept_for_an_entity_is_invalidated_with_it() -> None:
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/me")
    @kept.users.response("profile", entity=user_id)
    async def me(user: CurrentUser) -> int:
        return kept.called()

    @app.put("/me")
    @kept.users.invalidates("profile", entity=user_id)
    async def change(user: CurrentUser) -> str:
        return "changed"

    @app.delete("/users/{user_id}/profile")
    async def forget(user_id: int) -> None:
        await kept.users.entity(user_id).invalidate("profile")  # as a service or a worker would

    with TestClient(app) as client:
        assert client.get("/me", headers=ADA).json() == 1
        assert client.get("/me", headers=GRACE).json() == 2
        assert client.put("/me", headers=ADA).json() == "changed"
        assert client.get("/me", headers=ADA).json() == 3  # hers was made again
        assert client.get("/me", headers=GRACE).json() == 2  # and Grace's was left
        client.delete("/users/2/profile")
        assert client.get("/me", headers=GRACE).json() == 4


def test_with_nobody_to_keep_it_for_nothing_is_kept() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/greeting")
    @kept.users.response("greeting", entity="user_id")
    async def greeting(user_id: int | None = None) -> int:
        return kept.called()

    with TestClient(app) as client:
        assert client.get("/greeting").json() == 1
        again = client.get("/greeting")
        assert again.json() == 2  # never kept under a placeholder for the next anonymous caller
        assert again.headers["cache-status"] == BYPASSED
        assert client.get("/greeting?user_id=5").json() == 3
        assert client.get("/greeting?user_id=5").json() == 3
    assert kept.watching.told == ["skip", "skip", "miss", "set", "hit"]


@pytest.mark.parametrize(
    "path", ["/users/%20", "/users/%20%09%20", "/found?user_id=", "/found?user_id=%20"]
)
def test_a_blank_entity_is_nobody_to_keep_it_for_either(path: str) -> None:
    # Whoever sends a request chooses its path and its query. A space there is theirs to
    # be answered for by the endpoint, and not an error of the app's.
    kept, app = Kept(), FastAPI()

    def whose(user_id: str) -> str:
        return user_id

    @app.get("/users/{user_id}")
    @kept.users.response("public", entity="user_id")
    async def public(user_id: str) -> int:
        return kept.called()

    @app.get("/found")
    @kept.users.response("found", entity=whose)
    async def found(user_id: str) -> int:
        return kept.called()

    with TestClient(app) as client:
        assert client.get(path).json() == 1
        again = client.get(path)
        assert (again.status_code, again.json()) == (200, 2)
        assert again.headers["cache-status"] == BYPASSED
    assert kept.watching.told == ["skip", "skip"]
    assert [event.entity for event in kept.watching.events] == [None, None]


def test_a_response_is_told_by_its_route_its_path_and_its_query() -> None:
    kept, app = Kept(), FastAPI()
    router = APIRouter()

    @router.get("/items/{item_id}")
    @kept.pages.response("item")
    async def item(
        item_id: int,
        q: str | None = None,
        tag: Annotated[list[str] | None, Query()] = None,
    ) -> int:
        return kept.called()

    @router.get("/other/{item_id}")
    @kept.pages.response("item")
    async def other(item_id: int) -> int:
        return kept.called()

    app.include_router(router, prefix="/v1")
    with TestClient(app) as client:
        assert client.get("/v1/items/1").json() == 1
        assert client.get("/v1/items/2").json() == 2  # another path
        assert client.get("/v1/items/1?q=a").json() == 3  # another query
        assert client.get("/v1/items/1?q=b").json() == 4
        assert client.get("/v1/items/1?q=a&tag=x&tag=y").json() == 5
        assert (
            client.get("/v1/items/1?tag=x&q=a&tag=y").json() == 5
        )  # the order of names is nothing
        assert (
            client.get("/v1/items/1?q=a&tag=y&tag=x").json() == 6
        )  # the order of one name's values is
        assert client.get("/v1/other/1").json() == 7  # another route of the same resource
        assert client.get("/v1/items/1").json() == 1


def test_a_response_can_depend_on_a_header_of_the_request() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/hello")
    @kept.pages.response("hello", vary=["Accept-Language"])
    async def hello() -> int:
        return kept.called()

    with TestClient(app) as client:
        english = client.get("/hello", headers={"Accept-Language": "en"})
        assert english.json() == 1
        assert english.headers["vary"] == "Accept-Language, Authorization, Cookie"
        assert client.get("/hello", headers={"accept-language": "fr"}).json() == 2
        assert client.get("/hello", headers={"Accept-Language": "en"}).json() == 1
        assert client.get("/hello").json() == 3  # sent with none at all
        assert client.get("/hello", headers={"Accept-Language": "en"}).headers["vary"] == (
            "Accept-Language, Authorization, Cookie"
        )


def test_a_key_adds_what_it_picks_from_the_endpoints_arguments() -> None:
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/plan")
    @kept.pages.response("plan", key=user_name)
    async def plan(user: CurrentUser) -> int:
        return kept.called()

    with TestClient(app) as client:
        assert client.get("/plan", headers=ADA).json() == 1
        assert client.get("/plan", headers=GRACE).json() == 2
        assert client.get("/plan", headers=ADA).json() == 1


def test_only_get_and_head_are_kept_unless_the_route_says_more() -> None:
    kept, app = Kept(), FastAPI()

    @app.api_route("/thing", methods=["GET", "HEAD", "POST"])
    @kept.pages.response("thing")
    async def thing() -> int:
        return kept.called()

    with TestClient(app) as client:
        assert client.get("/thing").json() == 1
        assert client.get("/thing").json() == 1
        assert client.head("/thing").headers["cache-status"] == STORED  # kept apart from GET
        assert client.head("/thing").headers["cache-status"].startswith("paceapi; hit")
        posted = client.post("/thing")
        assert posted.json() == 3
        assert "cache-status" not in posted.headers  # left quite alone
        assert client.post("/thing").json() == 4


def test_another_method_is_kept_when_the_route_says_so_and_what_its_key_is() -> None:
    kept, app = Kept(), FastAPI()

    def by_what_was_asked(query: dict[str, str]) -> list[tuple[str, str]]:
        return sorted(query.items())

    @app.post("/search")
    @kept.pages.response("search", methods=["post"], key=by_what_was_asked)
    async def search(query: dict[str, str]) -> int:
        return kept.called()

    with TestClient(app) as client:
        assert client.post("/search", json={"q": "tea"}).json() == 1
        assert client.post("/search", json={"q": "coffee"}).json() == 2
        assert client.post("/search", json={"q": "tea"}).json() == 1
    with pytest.raises(TypeError, match="methods names POST, whose body is not part of the key"):
        kept.pages.response("search", methods=["GET", "POST"])


def test_an_endpoint_that_is_not_async_is_run_as_fastapi_runs_it() -> None:
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/sync/{item_id}")
    @kept.users.response("sync", entity=user_id)
    def sync(item_id: int, user: CurrentUser) -> dict[str, object]:
        return {"item": item_id, "user": user.name, "made": kept.called()}

    with TestClient(app) as client:
        assert client.get("/sync/1", headers=ADA).json() == {"item": 1, "user": "Ada", "made": 1}
        assert client.get("/sync/1", headers=ADA).json() == {"item": 1, "user": "Ada", "made": 1}
        assert client.get("/sync/x", headers=ADA).status_code == 422  # and read as it always was


def test_a_value_is_kept_as_the_type_the_endpoint_returns() -> None:
    kept, app = Kept(), FastAPI()

    class Public(Profile):
        """What a route lets out of a profile."""

    class Private(Profile):
        email: str

    @app.get("/typed", response_model=Public)
    @kept.pages.response("typed")
    async def typed() -> Private:
        kept.called()
        return Private(id=1, email="ada@example.com")

    @app.get("/user")
    @kept.pages.response("user")
    async def user() -> User:
        return User(id=kept.called(), name="Ada")

    with TestClient(app) as client:
        made, sent_again = client.get("/typed"), client.get("/typed")
        assert made.json() == sent_again.json() == {"id": 1, "bio": "first"}  # filtered both times
        assert made.headers["content-type"] == sent_again.headers["content-type"]
        assert client.get("/user").json() == client.get("/user").json() == {"id": 2, "name": "Ada"}
    assert kept.calls == 2


def test_what_was_added_to_the_endpoint_does_not_show_in_the_api() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/me")
    @kept.users.response("profile", entity=user_id)
    async def me(user: CurrentUser, q: str | None = None) -> Profile:
        return Profile(id=user.id)

    schema = app.openapi()
    operation = schema["paths"]["/me"]["get"]
    assert [each["name"] for each in operation["parameters"]] == ["q", "authorization"]
    assert "_pace" not in str(schema)
    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/Profile"
    }
    assert me.__name__ == "me"


def test_a_cache_that_is_off_keeps_no_response() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/count")
    @kept.pages.response("count", client_ttl=30)
    async def count() -> int:
        return kept.called()

    @app.get("/me")
    @kept.users.response("me", entity=user_id)
    async def me(user: CurrentUser) -> int:
        return kept.called()

    @app.get("/switched")
    @kept.pages.response("switched")
    async def switched() -> int:
        kept.cache.enabled = False  # while the response is being made
        return kept.called()

    with TestClient(app) as client:
        assert client.get("/count").json() == 1
        with kept.cache.disabled():
            off = client.get("/count")
            assert off.json() == 2
            assert off.headers["cache-status"] == BYPASSED
            assert "etag" not in off.headers
            assert client.get("/count").json() == 3
            hers = client.get("/me", headers=ADA)
            assert hers.headers["cache-status"] == BYPASSED
            assert hers.headers["cache-control"] == "private"  # still said, kept or not
            assert "etag" not in hers.headers
        assert client.get("/count").json() == 1  # what was kept before is there again
        assert kept.watching.told == ["miss", "set", "skip", "skip", "skip", "hit"]
        assert kept.watching.events[4] == CacheEvent("user", "1", "me", "skip")  # and whose
        late = client.get("/switched")
        assert late.headers["cache-status"] == "paceapi; fwd=miss"  # made, and not kept
        kept.cache.enabled = True
        assert client.get("/switched").json() == late.json() + 1
