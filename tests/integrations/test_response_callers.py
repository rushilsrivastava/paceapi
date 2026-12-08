"""Who a signed-in request is from: a response is kept for a caller only where that is known."""

import logging
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.authentication import AuthCredentials, AuthenticationBackend, BaseUser
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from paceapi import RequestHeader
from paceapi.integrations.starlette import ResponseCacheMiddleware
from tests.integrations.responses import (
    ADA,
    BYPASSED,
    GRACE,
    MADE,
    CurrentUser,
    Kept,
    User,
    said,
)

GATEWAY = {"Authorization": "Bearer the-gateway"}
"""What a gateway signs every request with, whoever the request is from."""


class Member(BaseUser):
    """A signed-in user, as an app's own user class is."""

    def __init__(self, name: str) -> None:
        self.name = name

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def display_name(self) -> str:
        return self.name.title()

    @property
    def identity(self) -> str:
        return f"member-{self.name}"


class Unnamed(Member):
    """A user class that never said what identifies a user: Starlette's own raises."""

    @property
    def identity(self) -> str:
        raise NotImplementedError


class Blank(Member):
    """A user whose identity is there and empty."""

    @property
    def identity(self) -> str:
        return ""


class Called(Member):
    """A user class that made a method of what identifies a user."""

    def identity(self) -> str:  # type: ignore[override]  # pyright: ignore[reportIncompatibleMethodOverride]  # ty: ignore[incompatible-property-override] - what is tested
        return f"member-{self.name}"


class Described(Member):
    """A user whose identity is an object, with nothing to tell one such from another."""

    @property
    def identity(self) -> str:
        return object()  # type: ignore[return-value]  # pyright: ignore[reportReturnType]  # ty: ignore[invalid-explicit-return] - what is tested


class Flagged(Member):
    """A user whose identity is a yes or a no: the same for every user."""

    @property
    def identity(self) -> str:
        return True  # type: ignore[return-value]  # pyright: ignore[reportReturnType]  # ty: ignore[invalid-explicit-return] - what is tested


class Numbered(Member):
    """A user whose identity is a whole number, as a row's ID is."""

    @property
    def identity(self) -> str:
        return len(self.name)  # type: ignore[return-value]  # pyright: ignore[reportReturnType]  # ty: ignore[invalid-explicit-return] - what is tested


class Lettered(Member):
    """A user whose identity is a UUID."""

    @property
    def identity(self) -> str:
        return uuid.uuid5(uuid.NAMESPACE_DNS, self.name)  # type: ignore[return-value]  # pyright: ignore[reportReturnType]  # ty: ignore[invalid-explicit-return] - what is tested


class Mixed(Member):
    """A user whose identity is a number for staff and text for a client."""

    @property
    def identity(self) -> str:
        kind, _, number = self.name.partition("-")
        return int(number) if kind == "staff" else number  # type: ignore[return-value]  # pyright: ignore[reportReturnType]  # ty: ignore[invalid-explicit-return] - what is tested


class Asked(Member):
    """A user class that made a method of what Starlette has as a property."""

    def is_authenticated(self) -> bool:  # type: ignore[override]  # pyright: ignore[reportIncompatibleMethodOverride]  # ty: ignore[incompatible-property-override] - what is tested
        return True


class Unsaid(Member):
    """A user class that never said whether a user is signed in: Starlette's own raises."""

    @property
    def is_authenticated(self) -> bool:
        raise NotImplementedError


class NamedByTheGateway(AuthenticationBackend):
    """Authentication behind a gateway: the user is named in a header of the gateway's own."""

    def __init__(self, user: type[Member]) -> None:
        self._user = user

    async def authenticate(self, conn: HTTPConnection) -> tuple[AuthCredentials, BaseUser] | None:
        name = conn.headers.get("x-user")
        allowed = ["authenticated", *conn.headers.get("x-allowed", "").split()]
        return (AuthCredentials(allowed), self._user(name)) if name else None


def behind_a_gateway(kept: Kept, user: type[Member] = Member) -> FastAPI:
    app = FastAPI()
    app.add_middleware(AuthenticationMiddleware, backend=NamedByTheGateway(user))

    @app.get("/me")
    @kept.pages.response("me")
    async def me(request: Request) -> dict[str, object]:
        who: object = request.scope["user"]
        return {"secret_of": getattr(who, "name", None), "made": kept.called()}

    @app.get("/timed")
    @kept.pages.response("timed", client_ttl=30)
    async def timed(request: Request) -> int:
        return kept.called()

    @app.get("/catalog")
    @kept.pages.response("catalog", shared=True, client_ttl=30)
    async def catalog() -> int:
        return kept.called()

    return app


def test_a_signed_in_request_is_not_kept_until_the_cache_knows_what_tells_callers_apart(
    caplog: pytest.LogCaptureFixture,
) -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/me")
    @kept.pages.response("me", client_ttl=30)
    async def me(user: CurrentUser) -> dict[str, object]:
        return {"secret_of": user.name, "made": kept.called()}

    @app.get("/page")
    @kept.pages.response("page")
    async def page() -> int:
        return kept.called()

    with TestClient(app) as client, caplog.at_level(logging.WARNING, logger="paceapi"):
        made = [client.get("/me", headers=ADA).json()["made"] for _ in range(2)]
        assert made == [1, 2]
        hers = client.get("/me", headers=GRACE)
        assert hers.json() == {"secret_of": "Grace", "made": 3}
        assert hers.headers["cache-status"] == BYPASSED
        # Not kept, and still for one caller: no cache further on is to keep it for another.
        assert said(hers) == ["private"]
        assert said(hers, "vary") == ["authorization", "cookie"]
        assert kept.watching.told == ["skip", "skip", "skip"]
        # What is for anyone is kept as it was, and is not what a signed-in request is sent.
        assert [client.get("/page").json() for _ in range(2)] == [4, 4]
        assert client.get("/page", headers={"Cookie": "session=x"}).json() == 5
        assert client.get("/page").json() == 4
    warned = [record.getMessage() for record in caplog.records]
    assert len(warned) == 2  # once for each route, however many requests
    assert warned[0].startswith("me():")
    assert 'Cache(credentials=["Authorization", "Cookie"])' in warned[0]
    assert "shared=True" in warned[0]
    assert warned[1].startswith("page():")


def test_with_the_cache_off_nothing_is_said_of_who_a_request_is_from(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Nothing is kept for anyone then, and there is nothing to put right.
    kept, app = Kept(), FastAPI()

    @app.get("/me")
    @kept.pages.response("me")
    async def me(user: CurrentUser) -> int:
        return kept.called()

    with (
        TestClient(app) as client,
        caplog.at_level(logging.WARNING, logger="paceapi"),
        kept.cache.disabled(),
    ):
        assert [client.get("/me", headers=ADA).json() for _ in range(2)] == [1, 2]
    assert kept.watching.told == ["skip", "skip"]
    assert caplog.records == []


def test_a_user_starlette_has_authenticated_is_kept_a_copy_of_their_own() -> None:
    # Every request carries the gateway's token. Who it is from is what the app's own
    # authentication says, and nothing has to be told to the cache.
    kept = Kept()
    ada, grace = {**GATEWAY, "X-User": "ada"}, {**GATEWAY, "X-User": "grace"}
    with TestClient(behind_a_gateway(kept)) as client:
        assert client.get("/me", headers=ada).json() == {"secret_of": "ada", "made": 1}
        hers = client.get("/me", headers=ada)
        assert hers.json() == {"secret_of": "ada", "made": 1}
        assert "hit" in hers.headers["cache-status"]
        assert said(hers) == ["private", "max-age=60"]
        assert client.get("/me", headers=grace).json() == {"secret_of": "grace", "made": 2}
        assert client.get("/me", headers=ada).json() == {"secret_of": "ada", "made": 1}
        assert kept.watching.told == ["miss", "set", "hit", "miss", "set", "hit"]
        # The gateway's token alone says a request is from someone, and not from whom.
        unknown = [client.get("/me", headers=GATEWAY).json()["made"] for _ in range(2)]
        assert unknown == [3, 4]


def test_a_request_starlette_has_authenticated_is_signed_in_whatever_headers_it_carries() -> None:
    kept = Kept()
    with TestClient(behind_a_gateway(kept)) as client:
        assert client.get("/me").json() == {"secret_of": None, "made": 1}
        mine = client.get("/me", headers={"X-User": "ada"})
        assert mine.json() == {"secret_of": "ada", "made": 2}  # not what is kept for anyone
        assert said(mine) == ["private", "no-store"]  # no header names her to a browser
        assert said(mine, "vary") == ["authorization", "cookie"]
        assert client.get("/me", headers={"X-User": "ada"}).json()["made"] == 2
        assert client.get("/me").json() == {"secret_of": None, "made": 1}


def test_a_user_is_told_from_another_by_identity_and_by_what_they_signed_in_with() -> None:
    # One user, two tokens that may not be allowed the same: each is kept its own.
    kept = Kept()
    full = {"Authorization": "Bearer all-of-it", "X-User": "ada"}
    less = {"Authorization": "Bearer read-only", "X-User": "ada"}
    with TestClient(behind_a_gateway(kept)) as client:
        assert client.get("/me", headers=full).json()["made"] == 1
        assert client.get("/me", headers=less).json()["made"] == 2
        assert client.get("/me", headers=full).json()["made"] == 1


def test_a_response_for_a_user_known_by_identity_alone_is_not_one_a_browser_may_keep() -> None:
    # A browser's cache tells requests apart by their headers, and no header names this
    # user. Whatever it kept of the response, it could show to the next user of the
    # browser: for as long as it was told to, or for as long as it guessed.
    kept = Kept()
    with TestClient(behind_a_gateway(kept)) as client:
        for _ in range(2):  # as it is made, and as it is sent from what is kept
            alone = client.get("/timed", headers={"X-User": "ada"})
            assert said(alone) == ["private", "no-store"]
            assert said(alone, "vary") == ["authorization", "cookie"]
            carrying = client.get("/timed", headers={**GATEWAY, "X-User": "ada"})
            assert said(carrying) == ["private", "max-age=30"]
            assert said(client.get("/timed")) == ["max-age=30"]
            # What a route shares is the same for the next user: it may be kept.
            shared = client.get("/catalog", headers={"X-User": "ada"})
            assert sorted(said(shared)) == ["max-age=30", "private"]


def test_what_an_endpoint_says_of_keeping_its_response_does_not_let_a_browser_store_it() -> None:
    # An endpoint may say for how long its response is good. It cannot know that no
    # header names this user to a browser, which would show the response to the next.
    kept = Kept()
    app = behind_a_gateway(kept)

    @app.get("/own")
    @kept.pages.response("own")
    async def own(request: Request) -> PlainTextResponse:
        return PlainTextResponse("hers", headers={"Cache-Control": "public, max-age=5"})

    @app.get("/never")
    @kept.pages.response("never")
    async def never(request: Request) -> PlainTextResponse:
        return PlainTextResponse("hers", headers={"Cache-Control": "No-Store"})

    with TestClient(app) as client:
        for _ in range(2):  # as it is made, and as it is sent from what is kept
            alone = client.get("/own", headers={"X-User": "ada"})
            assert said(alone) == ["max-age=5", "private", "no-store"]
            carrying = client.get("/own", headers={**GATEWAY, "X-User": "ada"})
            assert said(carrying) == ["max-age=5", "private"]
        # Said already, and not said twice.
        assert said(client.get("/never", headers={"X-User": "ada"})) == ["no-store", "private"]


@pytest.mark.parametrize("user", [Unnamed, Blank, Called, Described, Flagged])
def test_a_user_with_no_identity_is_not_one_the_cache_can_tell_from_another(
    user: type[Member],
    caplog: pytest.LogCaptureFixture,
) -> None:
    kept = Kept()
    app = behind_a_gateway(kept, user)
    with TestClient(app) as client, caplog.at_level(logging.WARNING, logger="paceapi"):
        made = [client.get("/me", headers={"X-User": "ada"}).json()["made"] for _ in range(2)]
        theirs = client.get("/me", headers={"X-User": "grace"})
    assert made == [1, 2]
    assert theirs.json() == {"secret_of": "grace", "made": 3}
    assert said(theirs) == ["private", "no-store"]
    assert kept.watching.told == ["skip", "skip", "skip"]
    assert ["identity" in record.getMessage() for record in caplog.records] == [True]


@pytest.mark.parametrize("user", [Numbered, Lettered])
def test_an_identity_that_is_a_whole_number_or_a_uuid_tells_users_apart(
    user: type[Member],
) -> None:
    kept = Kept()
    with TestClient(behind_a_gateway(kept, user)) as client:
        assert client.get("/me", headers={"X-User": "ada"}).json()["made"] == 1
        assert client.get("/me", headers={"X-User": "grace"}).json()["made"] == 2
        assert client.get("/me", headers={"X-User": "ada"}).json()["made"] == 1


def test_users_whose_identities_read_the_same_and_are_not_of_one_type_are_told_apart() -> None:
    # The staff account numbered 5 and the client whose key is "5" are two users.
    kept = Kept()
    with TestClient(behind_a_gateway(kept, Mixed)) as client:
        staff = client.get("/me", headers={"X-User": "staff-5"})
        assert staff.json() == {"secret_of": "staff-5", "made": 1}
        other = client.get("/me", headers={"X-User": "client-5"})
        assert other.json() == {"secret_of": "client-5", "made": 2}
        assert client.get("/me", headers={"X-User": "staff-5"}).json()["made"] == 1


@pytest.mark.parametrize("its_own", [None, "private"])
def test_a_request_signed_in_while_its_endpoint_ran_has_nothing_kept_of_its_response(
    its_own: str | None,
) -> None:
    # What tells a kept response from another caller's is settled as the request is
    # looked for, and this one was from nobody then. What the endpoint made is for
    # the user it found: kept, it would be sent to everyone who is not signed in.
    kept, app = Kept(), FastAPI()

    @app.get("/me")
    @kept.pages.response("me")
    async def me(request: Request) -> PlainTextResponse:
        name = request.headers.get("x-user")
        if name:
            request.scope["user"] = Member(name)
        said_of_it = {"Cache-Control": its_own} if name and its_own else None
        return PlainTextResponse(f"for {name}, {kept.called()}", headers=said_of_it)

    with TestClient(app) as client:
        hers = client.get("/me", headers={"X-User": "ada"})
        assert hers.text == "for ada, 1"
        assert hers.headers["cache-status"] == MADE
        assert said(hers) == ["private", "no-store"]
        assert client.get("/me").text == "for None, 2"
        # What is made for nobody is kept for anyone, as it was.
        assert client.get("/me").text == "for None, 2"


def test_a_user_allowed_more_on_one_request_than_on_another_is_kept_a_copy_of_each() -> None:
    # One user, signed in to read and signed in to administer. No header of the
    # request's says which: what the app's authentication allows it does.
    kept = Kept()
    reads = {"X-User": "ada", "X-Allowed": "read"}
    runs = {"X-User": "ada", "X-Allowed": "admin read"}
    with TestClient(behind_a_gateway(kept)) as client:
        assert client.get("/me", headers=reads).json()["made"] == 1
        assert client.get("/me", headers=runs).json()["made"] == 2
        assert client.get("/me", headers=reads).json()["made"] == 1
        # Allowed the same, in whatever order it was said.
        again = client.get("/me", headers={"X-User": "ada", "X-Allowed": "read admin"})
        assert again.json()["made"] == 2


class AllowedOddly(NamedByTheGateway):
    """Authentication whose scopes are not text, as Starlette has them."""

    def __init__(self, scopes: object) -> None:
        super().__init__(Member)
        self._scopes = scopes

    async def authenticate(self, conn: HTTPConnection) -> tuple[AuthCredentials, BaseUser] | None:
        found = await super().authenticate(conn)
        if found is None:
            return None
        found[0].scopes = self._scopes  # type: ignore[assignment]  # pyright: ignore[reportAttributeAccessIssue]  # ty: ignore[invalid-assignment] - what is tested
        return found


@pytest.mark.parametrize("scopes", [[object()], "admin", ["read", 5]])
def test_a_user_whose_scopes_are_not_text_is_not_one_the_cache_can_tell_from_another(
    scopes: object,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Read as text, an object is where it is in memory: the next request's may be too.
    kept, app = Kept(), FastAPI()
    app.add_middleware(AuthenticationMiddleware, backend=AllowedOddly(scopes))

    @app.get("/me")
    @kept.pages.response("me")
    async def me(request: Request) -> int:
        return kept.called()

    with TestClient(app) as client, caplog.at_level(logging.WARNING, logger="paceapi"):
        made = [client.get("/me", headers={"X-User": "ada"}).json() for _ in range(2)]
    assert made == [1, 2]
    assert kept.watching.told == ["skip", "skip"]
    assert ["scopes" in record.getMessage() for record in caplog.records] == [True]


def test_scopes_that_are_not_text_take_nothing_from_what_tells_users_apart() -> None:
    # The cache was told which header says who a request is from, and every request
    # carries the gateway's. The users' identities still tell them apart.
    kept, app = Kept(credentials=["Authorization"]), FastAPI()
    app.add_middleware(AuthenticationMiddleware, backend=AllowedOddly([object()]))

    @app.get("/me")
    @kept.pages.response("me")
    async def me(request: Request) -> dict[str, object]:
        return {"secret_of": request.user.name, "made": kept.called()}

    ada, grace = {**GATEWAY, "X-User": "ada"}, {**GATEWAY, "X-User": "grace"}
    with TestClient(app) as client:
        assert client.get("/me", headers=ada).json() == {"secret_of": "ada", "made": 1}
        assert client.get("/me", headers=grace).json() == {"secret_of": "grace", "made": 2}
        assert client.get("/me", headers=ada).json() == {"secret_of": "ada", "made": 1}


def test_a_user_with_no_identity_is_still_told_apart_by_what_they_are_allowed() -> None:
    # Told which header says who, the cache keeps by it for a user with no identity.
    # What each request is allowed is known all the same, and is not left out.
    kept = Kept(credentials=["Authorization"])
    reads = {**GATEWAY, "X-User": "ada", "X-Allowed": "read"}
    runs = {**GATEWAY, "X-User": "ada", "X-Allowed": "admin"}
    with TestClient(behind_a_gateway(kept, Unnamed)) as client:
        assert client.get("/me", headers=reads).json()["made"] == 1
        assert client.get("/me", headers=runs).json()["made"] == 2
        assert client.get("/me", headers=reads).json()["made"] == 1


def test_a_user_with_no_scopes_at_all_is_told_from_another_by_identity() -> None:
    kept, app = Kept(), FastAPI()
    app.add_middleware(AuthenticationMiddleware, backend=AllowedOddly(None))

    @app.get("/me")
    @kept.pages.response("me")
    async def me(request: Request) -> int:
        return kept.called()

    with TestClient(app) as client:
        assert client.get("/me", headers={"X-User": "ada"}).json() == 1
        assert client.get("/me", headers={"X-User": "grace"}).json() == 2
        assert client.get("/me", headers={"X-User": "ada"}).json() == 1


class PutsAUser:
    """Authentication of an app's own: what it puts in the scope is not Starlette's user."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        name = dict(scope.get("headers", [])).get(b"x-user")
        scope["user"] = {"name": name.decode()} if name else None
        await self._app(scope, receive, send)


def test_a_user_that_does_not_say_whether_it_is_signed_in_is_taken_to_be() -> None:
    # Read as not signed in, such a user would be sent what is kept for anyone, and
    # what is made for them would be kept for everyone.
    kept, app = Kept(), FastAPI()
    app.add_middleware(PutsAUser)

    @app.get("/me")
    @kept.pages.response("me")
    async def me(request: Request) -> dict[str, object]:
        return {"user": request.scope["user"], "made": kept.called()}

    with TestClient(app) as client:
        assert client.get("/me").json() == {"user": None, "made": 1}
        hers = client.get("/me", headers={"X-User": "ada"})
        assert hers.json() == {"user": {"name": "ada"}, "made": 2}
        assert said(hers) == ["private", "no-store"]
        assert client.get("/me", headers={"X-User": "grace"}).json()["made"] == 3
        assert client.get("/me").json() == {"user": None, "made": 1}


def test_a_cache_turned_on_while_a_request_is_looked_for_keeps_nothing_for_an_unknown_caller() -> (
    None
):
    # Whether the cache is on is read as a request is looked for, and may be changed
    # from another thread meanwhile. A caller the cache cannot tell from another is
    # not kept for, whichever way it reads.
    kept, app = Kept(), FastAPI()

    def tenant(user: User) -> str:
        kept.cache.enabled = True  # as another thread might, between one read and the next
        return "acme"

    @app.get("/me")
    @kept.users.response("me", entity=tenant)
    async def me(user: CurrentUser) -> dict[str, object]:
        return {"secret_of": user.name, "made": kept.called()}

    with TestClient(app) as client:
        kept.cache.enabled = False
        assert client.get("/me", headers=ADA).json() == {"secret_of": "Ada", "made": 1}
        kept.cache.enabled = False
        assert client.get("/me", headers=GRACE).json() == {"secret_of": "Grace", "made": 2}


def test_a_cache_told_which_headers_say_who_keeps_by_them_for_a_user_with_no_identity() -> None:
    kept = Kept(credentials=["Authorization"])
    ada = {"Authorization": "Bearer ada", "X-User": "ada"}
    grace = {"Authorization": "Bearer grace", "X-User": "grace"}
    with TestClient(behind_a_gateway(kept, Unnamed)) as client:
        assert client.get("/me", headers=ada).json()["made"] == 1
        assert client.get("/me", headers=grace).json()["made"] == 2
        assert client.get("/me", headers=ada).json()["made"] == 1
        # Signed in, and carrying none of the headers the cache was told of.
        nameless = [client.get("/me", headers={"X-User": "ada"}).json()["made"] for _ in range(2)]
        assert nameless == [3, 4]


def test_a_user_class_that_made_a_method_of_being_signed_in_is_taken_to_be() -> None:
    # Read as not signed in, its users would be sent what is kept for anyone.
    kept = Kept()
    with TestClient(behind_a_gateway(kept, Asked)) as client:
        assert client.get("/me").json()["made"] == 1
        assert client.get("/me", headers={"X-User": "ada"}).json()["made"] == 2
        assert client.get("/me", headers={"X-User": "grace"}).json()["made"] == 3
        assert client.get("/me", headers={"X-User": "ada"}).json()["made"] == 2


def test_a_user_class_that_does_not_say_whether_it_is_signed_in_is_taken_to_be() -> None:
    # Starlette's own base class raises where it is asked, and Starlette never asks.
    kept = Kept()
    with TestClient(behind_a_gateway(kept, Unsaid)) as client:
        assert client.get("/me").json() == {"secret_of": None, "made": 1}
        ada, grace = {"X-User": "ada"}, {"X-User": "grace"}
        assert client.get("/me", headers=ada).json() == {"secret_of": "ada", "made": 2}
        assert client.get("/me", headers=grace).json() == {"secret_of": "grace", "made": 3}
        assert client.get("/me", headers=ada).json() == {"secret_of": "ada", "made": 2}


def test_a_shared_response_sent_to_a_user_starlette_has_authenticated_is_private() -> None:
    kept = Kept()
    with TestClient(behind_a_gateway(kept)) as client:
        assert said(client.get("/catalog")) == ["max-age=30"]
        for name in ("ada", "grace"):
            theirs = client.get("/catalog", headers={"X-User": name})
            assert theirs.json() == 1  # one for everyone the route lets in
            assert sorted(said(theirs)) == ["max-age=30", "private"]


async def page(request: Request) -> PlainTextResponse:
    who: object = request.scope.get("user")
    name: object = getattr(who, "name", "nobody")
    return PlainTextResponse(f"for {name}", headers={"Cache-Control": "public, max-age=60"})


def in_front(kept: Kept, *, of_authentication: bool = False, **options: object) -> Starlette:
    """An app with responses kept in front of it: inside its authentication, or outside it."""
    signs_in = Middleware(AuthenticationMiddleware, backend=NamedByTheGateway(Member))
    keeps = Middleware(
        ResponseCacheMiddleware,
        namespace=kept.pages,
        resource="page",
        **options,  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - passed through as given
    )
    order = [keeps, signs_in] if of_authentication else [signs_in, keeps]
    return Starlette(routes=[Route("/page", page)], middleware=order)


def test_in_front_of_an_app_a_request_starlette_has_authenticated_is_passed_on() -> None:
    # What is kept there is for anyone. A request the app's own authentication has a
    # user for is from someone, whatever headers it carries.
    kept = Kept()
    with TestClient(in_front(kept)) as client:
        assert client.get("/page").text == "for nobody"
        hers = client.get("/page", headers={"X-User": "ada"})
        assert hers.text == "for ada"
        assert hers.headers["cache-status"] == BYPASSED
        assert client.get("/page", headers={"X-User": "grace"}).text == "for grace"
        assert "hit" in client.get("/page").headers["cache-status"]


def test_in_front_of_authentication_what_is_made_for_a_user_is_not_kept() -> None:
    # The app's authentication runs inside, after a request was looked for. By the time
    # the response starts it has a user for the request, and the response is theirs.
    kept = Kept()
    with TestClient(in_front(kept, of_authentication=True)) as client:
        hers = client.get("/page", headers={"X-User": "ada"})
        assert hers.text == "for ada"
        assert hers.headers["cache-status"] == MADE
        assert client.get("/page").text == "for nobody"
        assert "hit" in client.get("/page").headers["cache-status"]


def test_in_front_of_an_app_with_a_key_who_a_request_is_from_is_the_keys_to_say() -> None:
    # The key names whose each response is. Whether Starlette has a user for the
    # request changes nothing of what is kept or of what is said of it.
    kept = Kept()
    with TestClient(in_front(kept, entity=RequestHeader("X-Tenant"))) as client:
        ada = {"X-Tenant": "acme", "X-User": "ada"}
        made, again = client.get("/page", headers=ada), client.get("/page", headers=ada)
        other = client.get("/page", headers={"X-Tenant": "acme", "X-User": "grace"})
    assert [made.text, again.text, other.text] == ["for ada"] * 3
    assert "hit" in other.headers["cache-status"]
    assert [each.headers["cache-control"] for each in (made, again, other)] == [
        "public, max-age=60, private"
    ] * 3
