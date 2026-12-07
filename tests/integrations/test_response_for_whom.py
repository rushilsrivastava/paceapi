"""Who a kept response is for: nobody is sent what was made for somebody else."""

import logging
import uuid
from typing import Annotated, Any

import pytest
from fastapi import Depends, FastAPI, Response
from fastapi.testclient import TestClient
from pydantic import EmailStr, GetCoreSchemaHandler, SecretStr
from pydantic_core import CoreSchema, core_schema

from paceapi import Cache
from tests.integrations.responses import (
    ADA,
    BY_HEADER,
    FOR_A_CDN,
    GRACE,
    MADE,
    STORED,
    CurrentUser,
    Kept,
    User,
    said,
    user_id,
)


def acme() -> str:
    return "acme"


ByHeader = Annotated[str, Depends(acme)]


def test_a_request_that_says_who_it_is_from_is_kept_a_copy_of_its_own() -> None:
    # The route is behind a login and says nothing of whose each response is. Each
    # caller is kept their own, told apart by what they signed in with.
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/me")
    @kept.pages.response("me")
    async def me(user: CurrentUser) -> dict[str, object]:
        return {"secret_of": user.name, "made": kept.called()}

    with TestClient(app) as client:
        assert client.get("/me", headers=ADA).json() == {"secret_of": "Ada", "made": 1}
        hers = client.get("/me", headers=ADA)
        assert hers.json() == {"secret_of": "Ada", "made": 1}
        assert "hit" in hers.headers["cache-status"]
        assert client.get("/me", headers=GRACE).json() == {"secret_of": "Grace", "made": 2}
        assert client.get("/me", headers=ADA).json() == {"secret_of": "Ada", "made": 1}
    assert kept.watching.told == ["miss", "set", "hit", "miss", "set", "hit"]


@pytest.mark.parametrize("says_who", [{"Authorization": "Bearer x"}, {"Cookie": "session=x"}])
def test_what_is_kept_for_anyone_is_not_sent_to_whoever_says_who_they_are(
    says_who: dict[str, str],
) -> None:
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/page")
    @kept.pages.response("page")
    async def page() -> int:
        return kept.called()

    with TestClient(app) as client:
        assert client.get("/page").json() == 1
        assert client.get("/page", headers=says_who).json() == 2  # a copy of their own
        assert client.get("/page").json() == 1  # which did not take the place of the first
        assert client.get("/page", headers=says_who).json() == 2


def test_a_route_can_say_its_response_is_shared_by_everyone_who_is_let_in() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/catalog")
    @kept.pages.response("catalog", shared=True)
    async def catalog(user: CurrentUser) -> int:
        return kept.called()

    with TestClient(app) as client:
        assert client.get("/catalog", headers=ADA).json() == 1
        assert client.get("/catalog", headers=GRACE).json() == 1
        assert client.get("/catalog").status_code == 401  # the route's dependencies still run
    assert kept.calls == 1


def test_an_entity_or_a_key_does_not_say_who_may_be_sent_a_response() -> None:
    # A product's page with a caller's own price on it. The entity is there so that one
    # product can be invalidated, and says nothing of who is asking.
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/products/{product_id}")
    @kept.pages.response("product", entity="product_id")
    async def product(product_id: int, user: CurrentUser) -> str:
        kept.called()
        return f"{product_id} for {user.name}"

    @app.get("/orders")
    @kept.pages.response("orders", key="page")
    async def orders(user: CurrentUser, page: int = 1) -> str:
        kept.called()
        return f"page {page} of {user.name}'s"

    with TestClient(app) as client:
        assert client.get("/products/7", headers=ADA).json() == "7 for Ada"
        assert client.get("/products/7", headers=GRACE).json() == "7 for Grace"
        assert client.get("/products/7", headers=ADA).json() == "7 for Ada"
        assert client.get("/orders", headers=ADA).json() == "page 1 of Ada's"
        assert client.get("/orders", headers=GRACE).json() == "page 1 of Grace's"
    assert kept.calls == 4


def test_what_is_sent_to_someone_signed_in_is_private_whatever_the_route_keeps() -> None:
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/mine")
    @kept.pages.response("mine", client_ttl=30)
    async def mine() -> int:
        return kept.called()

    @app.get("/ours")
    @kept.pages.response("ours", client_ttl=30, shared=True)
    async def ours() -> int:
        return kept.called()

    with TestClient(app) as client:
        for path in ("/mine", "/ours"):
            assert said(client.get(path)) == ["max-age=30"]
            made, again = client.get(path, headers=ADA), client.get(path, headers=ADA)
            assert sorted(said(made)) == sorted(said(again)) == ["max-age=30", "private"]
        # A copy a browser keeps is told what it was answered by, where callers differ.
        assert said(client.get("/mine"), "vary") == ["authorization", "cookie"]
        assert said(client.get("/mine", headers=ADA), "vary") == ["authorization", "cookie"]
        # Shared here, but a browser that keeps what one caller was sent does not hand it
        # to a request with nothing to say who it is from.
        assert said(client.get("/ours", headers=ADA), "vary") == ["authorization", "cookie"]
        assert said(client.get("/ours"), "vary") == []


def test_an_endpoint_cannot_call_public_what_is_sent_to_someone_signed_in(
    caplog: pytest.LogCaptureFixture,
) -> None:
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/returned")
    @kept.pages.response("returned")
    async def returned(response: Response) -> int:
        response.headers["Cache-Control"] = "public, max-age=60"
        return kept.called()

    @app.get("/built")
    @kept.pages.response("built", shared=True)
    async def built() -> Response:
        return Response(str(kept.called()), headers={"Cache-Control": "Public, max-age=60"})

    with TestClient(app) as client, caplog.at_level(logging.WARNING, logger="paceapi"):
        assert said(client.get("/returned")) == ["public", "max-age=60"]
        assert said(client.get("/built")) == ["public", "max-age=60"]
        for path in ("/returned", "/built"):
            for _ in range(2):  # made, and then sent from what is kept
                assert sorted(said(client.get(path, headers=ADA))) == ["max-age=60", "private"]
    warned = [record.getMessage() for record in caplog.records]
    assert len(warned) == 2  # once for each route, however many requests
    assert "returned() says its response is public" in warned[0]
    assert "built() says its response is public" in warned[1]


def test_an_endpoint_cannot_have_a_cdn_keep_what_is_sent_to_someone_signed_in(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A CDN that is sent `CDN-Cache-Control` goes by it and does not read `Cache-Control`,
    # nor the `private` in it.
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/returned")
    @kept.pages.response("returned")
    async def returned(response: Response) -> int:
        response.headers.update(FOR_A_CDN)
        return kept.called()

    @app.get("/built")
    @kept.pages.response("built", shared=True)
    async def built() -> Response:
        return Response(str(kept.called()), headers=FOR_A_CDN)

    with TestClient(app) as client, caplog.at_level(logging.WARNING, logger="paceapi"):
        for path in ("/returned", "/built"):
            for _ in range(2):  # made, and then sent from what is kept
                # Sent to anyone, they stand, and nothing is said of them.
                told = len(caplog.records)
                anyones = client.get(path)
                assert {name: anyones.headers.get(name) for name in FOR_A_CDN} == FOR_A_CDN
                assert len(caplog.records) == told
                hers = client.get(path, headers=ADA)
                assert [name for name in FOR_A_CDN if name in hers.headers] == []
                assert said(hers) == ["private"]
    warned = [record.getMessage() for record in caplog.records]
    assert len(warned) == 2  # once for each route, however many requests
    assert "returned() sends cdn-cache-control, cloudflare-cdn-cache-control, " in warned[0]
    assert "surrogate-control, x-accel-expires, which a CDN or a proxy goes by" in warned[0]
    assert "built() sends cdn-cache-control" in warned[1]


def test_what_an_endpoint_calls_private_is_kept_only_as_a_callers_own() -> None:
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/mine")
    @kept.pages.response("mine")
    async def mine(response: Response) -> int:
        response.headers["Cache-Control"] = "private"
        return kept.called()

    @app.get("/ours")
    @kept.users.response("ours", shared=True, entity=user_id)
    async def ours(user: CurrentUser) -> Response:
        return Response(str(kept.called()), headers={"Cache-Control": "private, max-age=5"})

    with TestClient(app) as client:
        assert [client.get("/mine", headers=ADA).json() for _ in range(2)] == [1, 1]
        assert client.get("/mine", headers=GRACE).headers["cache-status"] == STORED
        assert [client.get("/mine").json() for _ in range(2)] == [3, 4]  # for anyone: not kept
        assert [client.get("/ours", headers=ADA).text for _ in range(2)] == ["5", "6"]
        assert client.get("/ours", headers=ADA).headers["cache-status"] == MADE


def test_a_response_that_varies_by_who_asked_is_kept_only_where_callers_are_kept_apart() -> None:
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/mine")
    @kept.pages.response("mine")
    async def mine(response: Response) -> int:
        response.headers["Vary"] = "Authorization"
        return kept.called()

    @app.get("/ours")
    @kept.pages.response("ours", shared=True)
    async def ours(response: Response) -> int:
        response.headers["Vary"] = "Authorization"
        return kept.called()

    with TestClient(app) as client:
        assert [client.get("/mine", headers=ADA).json() for _ in range(2)] == [1, 1]
        # Shared, it would be sent to callers it says it was not made for: so not kept.
        assert [client.get("/ours", headers=ADA).json() for _ in range(2)] == [2, 3]


def test_a_cache_told_that_no_header_says_who_keeps_one_response_for_everyone() -> None:
    cache = Cache(ttl=60, credentials=[])
    pages, app, calls = cache.namespace("page"), FastAPI(), [0]

    @app.get("/page")
    @pages.response("page", client_ttl=30)
    async def page() -> int:
        calls[0] += 1
        return calls[0]

    with TestClient(app) as client:
        assert client.get("/page").json() == 1
        signed = client.get("/page", headers=ADA)
        assert signed.json() == 1
        assert said(signed) == ["max-age=30"]
        assert "vary" not in signed.headers


def test_a_cache_is_told_once_which_headers_say_who_a_request_is_from() -> None:
    cache = Cache(ttl=60, credentials=["X-API-Key"])
    pages, app, calls = cache.namespace("page"), FastAPI(), [0]

    @app.get("/page")
    @pages.response("page")
    async def page() -> int:
        calls[0] += 1
        return calls[0]

    with TestClient(app) as client:
        assert client.get("/page", headers={"X-API-Key": "one"}).json() == 1
        assert client.get("/page", headers={"X-API-Key": "two"}).json() == 2
        assert client.get("/page", headers={"X-API-Key": "one"}).json() == 1
        # What is given takes the place of the two that are looked at otherwise.
        assert client.get("/page").json() == 3
        assert client.get("/page", headers=ADA).json() == 3
        assert said(client.get("/page"), "vary") == ["x-api-key"]


@pytest.mark.parametrize(
    ("given", "error", "message"),
    [
        ("Authorization", TypeError, "credentials must be a list of header names"),
        ([1], TypeError, "credentials must be a list of header names"),
        (["two names"], ValueError, "credentials must be a list of header names"),
    ],
)
def test_headers_that_could_never_say_who_are_refused(
    given: object, error: type[Exception], message: str
) -> None:
    with pytest.raises(error, match=message):
        Cache(credentials=given)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def test_an_entity_named_by_an_argument_has_to_be_one_that_can_name_an_entity() -> None:
    kept = Kept()

    with pytest.raises(TypeError, match="entity names 'user', which is a User") as refused:

        @kept.users.response("me", entity="user")
        async def me(user: CurrentUser) -> str:
            return user.name

    assert "entity=lambda user:" in str(refused.value)

    with pytest.raises(TypeError, match="entity names 'user', which is a User"):

        @kept.users.cached("profile", entity="user")
        async def profile(user: User) -> str:
            return user.name

    with pytest.raises(TypeError, match="entity names 'user', which is a User"):

        @kept.users.invalidates("profile", entity="user")
        async def rename(user: User) -> None: ...

    # Written as text, as every annotation is under `from __future__ import annotations`.
    with pytest.raises(TypeError, match="entity names 'user', which is a User"):

        @kept.users.cached("quoted", entity="user")
        async def quoted(user: "User") -> str:
            return user.name

    with pytest.raises(TypeError, match="entity names 'ids', which is a list"):

        @kept.users.cached("several", entity="ids")
        async def several(ids: list[int]) -> int:
            return len(ids)


class Slug:
    """Text in lower case, as pydantic validates it: a type of the app's own, and not a model."""

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: object, handler: GetCoreSchemaHandler
    ) -> CoreSchema:
        return core_schema.no_info_after_validator_function(str.lower, core_schema.str_schema())


def test_a_type_pydantic_makes_an_id_of_may_name_an_entity() -> None:
    # `EmailStr` is a class of its own, and what pydantic gives for it is plain text. What
    # such a class is validated into cannot be told from here, so it is taken at its word.
    kept, app = Kept(), FastAPI()

    @kept.users.cached("mail", entity="email")
    async def by_email(email: EmailStr) -> str:
        return email

    @app.get("/posts/{slug}")
    @kept.pages.response("post", entity="slug")
    async def post(slug: Slug) -> str:
        return f"{slug} {kept.called()}"

    with TestClient(app) as client:
        assert client.get("/posts/Hello").json() == "hello 1"
        assert client.get("/posts/Hello").json() == "hello 1"
    assert kept.watching.events[0].entity == "hello"
    assert callable(by_email)


@pytest.mark.anyio
async def test_what_such_a_type_turns_out_to_be_is_still_checked_on_each_call() -> None:
    kept = Kept()

    @kept.users.cached("token", entity="token")
    async def by_token(token: SecretStr) -> str:
        return token.get_secret_value()

    with pytest.raises(TypeError, match="entity must be text, a whole number or a UUID"):
        await by_token(SecretStr("hunter2"))


def test_an_argument_that_is_an_id_or_says_nothing_of_its_type_may_name_an_entity() -> None:
    kept = Kept()

    @kept.users.cached("a", entity="user_id")
    async def by_number(user_id: int) -> int:
        return user_id

    @kept.users.cached("b", entity="user_id")
    async def by_uuid(user_id: uuid.UUID | None) -> str:
        return str(user_id)

    @kept.users.cached("c", entity="tenant")
    async def by_text(tenant: ByHeader) -> str:
        return tenant

    @kept.users.cached("d", entity="whoever")
    async def untyped(whoever) -> str:  # type: ignore[no-untyped-def]  # noqa: ANN001  # pyright: ignore[reportUnknownParameterType, reportMissingParameterType]
        return str(whoever)  # pyright: ignore[reportUnknownArgumentType]

    @kept.users.cached("e", entity="whoever")
    async def anything(whoever: object, more: Any) -> str:  # noqa: ANN401 - what is tested
        return f"{whoever} {more}"

    @kept.users.cached("f", entity="more")
    async def whatever(whoever: object, more: Any) -> str:  # noqa: ANN401 - what is tested
        return f"{whoever} {more}"

    # An id with something said of it, where there may be none: `Annotated` inside a union.
    @kept.users.cached("g", entity="user_id")
    async def maybe(user_id: Annotated[int, "at least 1"] | None = None) -> str:
        return str(user_id)

    assert callable(maybe)
    assert callable(by_number)
    assert callable(by_uuid)
    assert callable(by_text)
    assert callable(untyped)  # pyright: ignore[reportUnknownArgumentType]
    assert callable(anything)
    assert callable(whatever)


def test_a_cache_with_no_time_to_live_is_told_so_when_a_route_is_decorated() -> None:
    with pytest.raises(TypeError, match="ttl"):
        Cache().namespace("page").response("count")
