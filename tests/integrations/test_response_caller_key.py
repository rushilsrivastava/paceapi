"""Who a request is from, as the app's own key says: `Cache(caller=...)`."""

import json
import logging
from collections.abc import Iterator
from typing import Annotated

import pytest
from fastapi import Cookie, Depends, FastAPI, Header, HTTPException
from fastapi.security import APIKeyHeader
from fastapi.testclient import TestClient
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.authentication import (
    AuthCredentials,
    AuthenticationBackend,
    BaseUser,
    SimpleUser,
    UnauthenticatedUser,
)
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from paceapi import Cache, RequestHeader, authenticated_user, client_ip, combine, first_of
from paceapi.integrations.starlette import ResponseCacheMiddleware
from paceapi.keys import Key
from tests.integrations import postponed_keys
from tests.integrations.responses import BY_HEADER, BYPASSED, MADE, STORED, Kept, User, said


class Session(BaseModel):
    """One sign-in: whose it is, and what a request that carries it may do."""

    user: User
    may: str = "everything"


SESSIONS = {
    "Bearer ada-laptop": Session(user=User(id=1, name="Ada")),
    "Bearer ada-phone": Session(user=User(id=1, name="Ada")),
    "Bearer ada-helper": Session(user=User(id=1, name="Ada"), may="read"),
    "Bearer grace": Session(user=User(id=2, name="Grace")),
}
LAPTOP, PHONE, HELPER, GRACE = ({"Authorization": token} for token in SESSIONS)
STRANGER = {"Authorization": "Bearer unknown"}
"""A credential the app has no session for."""


def session(authorization: Annotated[str | None, Header()] = None) -> Session | None:
    """The app's own sign-in, as a dependency: the session a request carries, if it is one."""
    return SESSIONS.get(authorization or "")


Signed = Annotated[Session | None, Depends(session)]


def the_user(session: Signed) -> str | None:
    """A key: the user, whichever of their sessions a request is from."""
    return None if session is None else str(session.user.id)


def the_user_and_what_they_may(session: Signed) -> str | None:
    """A key: the user, and what this session of theirs may do."""
    return None if session is None else f"{session.user.id}:{session.may}"


def the_user_of_a_request(request: Request, session: Signed) -> str | None:
    """A key that asks FastAPI for the request as well as for a dependency."""
    return None if session is None else f"{request.url.hostname}:{session.user.id}"


def signed_in(session: Signed) -> Session:
    if session is None:
        raise HTTPException(401, "Not signed in")
    return session


SignedIn = Annotated[Session, Depends(signed_in)]


def a_site(kept: Kept) -> FastAPI:
    app = FastAPI()

    @app.get("/me")
    @kept.users.response("me", client_ttl=30)
    async def me(session: SignedIn) -> dict[str, object]:
        return {"name": session.user.name, "may": session.may, "made": kept.called()}

    @app.get("/users/{user_id}")
    @kept.users.response("profile", entity="user_id")
    async def profile(user_id: int, session: SignedIn) -> dict[str, object]:
        if session.user.id != user_id:
            raise HTTPException(403, "Not yours")
        return {"id": user_id, "made": kept.called()}

    @app.get("/page")
    @kept.pages.response("page")
    async def page(session: Signed) -> dict[str, object]:
        return {"for": None if session is None else session.user.name, "made": kept.called()}

    return app


def test_a_user_is_kept_one_copy_whichever_of_their_sessions_asks() -> None:
    # The cache was not told which headers callers sign in with: the key says who each is.
    kept = Kept(caller=the_user)
    with TestClient(a_site(kept)) as client:
        made = client.get("/me", headers=LAPTOP)
        assert made.json() == {"name": "Ada", "may": "everything", "made": 1}
        assert made.headers["cache-status"] == STORED
        again = client.get("/me", headers=PHONE)
        assert again.json()["made"] == 1
        assert "hit" in again.headers["cache-status"]
        hers = client.get("/me", headers=GRACE)
        assert hers.json() == {"name": "Grace", "may": "everything", "made": 2}
        assert client.get("/me").status_code == 401
        assert client.get("/me", headers=LAPTOP).json()["made"] == 1


def test_what_is_kept_for_one_caller_is_not_sent_to_another_who_asks_for_it() -> None:
    # The entity is in the URL, and anyone can ask for it. Whether they may have it is
    # the endpoint's to say, and it is asked for every caller it has not answered yet.
    kept = Kept(caller=the_user)
    with TestClient(a_site(kept)) as client:
        assert client.get("/users/1", headers=LAPTOP).json() == {"id": 1, "made": 1}
        assert client.get("/users/1", headers=GRACE).status_code == 403
        assert client.get("/users/1").status_code == 401
        assert client.get("/users/1", headers=PHONE).json() == {"id": 1, "made": 1}
        assert client.get("/users/1", headers=GRACE).status_code == 403
    assert kept.calls == 1


def test_sessions_the_key_names_apart_are_kept_a_copy_each() -> None:
    # One user, and a session of theirs that may do less. The key says so.
    kept = Kept(caller=the_user_and_what_they_may)
    with TestClient(a_site(kept)) as client:
        assert client.get("/me", headers=LAPTOP).json()["may"] == "everything"
        assert client.get("/me", headers=HELPER).json() == {"name": "Ada", "may": "read", "made": 2}
        assert client.get("/me", headers=PHONE).json()["made"] == 1
        assert client.get("/me", headers=HELPER).json()["made"] == 2


def test_sessions_the_key_names_alike_share_a_copy() -> None:
    # Who is the same caller is the key's to say: nothing else of a request is asked.
    kept = Kept(caller=the_user)
    with TestClient(a_site(kept)) as client:
        assert client.get("/me", headers=LAPTOP).json()["may"] == "everything"
        shared = client.get("/me", headers=HELPER).json()
    assert shared == {"name": "Ada", "may": "everything", "made": 1}


def test_a_request_the_key_names_nobody_for_is_kept_as_it_is_without_a_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    kept = Kept(caller=the_user)
    with TestClient(a_site(kept)) as client, caplog.at_level(logging.WARNING, logger="paceapi"):
        assert [client.get("/page").json()["made"] for _ in range(2)] == [1, 1]
        # It carries a credential, and the cache was not told what tells such callers
        # apart: it is not kept, and it is not sent what is kept for anyone.
        theirs = client.get("/page", headers=STRANGER)
        assert theirs.json() == {"for": None, "made": 2}
        assert theirs.headers["cache-status"] == BYPASSED
        assert said(theirs) == ["private"]
        assert client.get("/page", headers=STRANGER).json()["made"] == 3
        assert client.get("/page").json()["made"] == 1
    assert ["Cache(credentials=" in record.getMessage() for record in caplog.records] == [True]


def test_a_request_the_key_names_nobody_for_is_told_apart_by_the_headers_the_cache_knows() -> None:
    kept = Kept(BY_HEADER, caller=the_user)
    another = {"Authorization": "Bearer another"}
    with TestClient(a_site(kept)) as client:
        assert client.get("/page").json()["made"] == 1
        assert [client.get("/page", headers=STRANGER).json()["made"] for _ in range(2)] == [2, 2]
        assert client.get("/page", headers=another).json()["made"] == 3
        # One the key names is kept by the name, whatever it carries.
        named = [client.get("/page", headers=each).json()["made"] for each in (LAPTOP, PHONE)]
        assert named == [4, 4]
        assert client.get("/page").json()["made"] == 1


def nobody_in_particular(request: Request) -> str | None:
    return "   "


def test_a_blank_name_names_nobody() -> None:
    kept = Kept(caller=nobody_in_particular)
    with TestClient(a_site(kept)) as client:
        made = [client.get("/page") for _ in range(2)]
        assert [each.json()["made"] for each in made] == [1, 1]
        assert said(made[0]) == ["max-age=60"]  # for anyone: nobody was named
        assert client.get("/page", headers=STRANGER).headers["cache-status"] == BYPASSED


def refusing(session: Signed) -> str | None:
    """A key that turns away a request that is not signed in."""
    return str(signed_in(session).user.id)


def test_a_key_that_refuses_a_request_answers_for_the_route() -> None:
    kept, app = Kept(caller=refusing), FastAPI()

    @app.get("/mine")
    @kept.pages.response("mine")
    async def mine() -> int:
        return kept.called()

    @app.get("/catalog")
    @kept.pages.response("catalog", shared=True)
    async def catalog() -> int:
        return kept.called()

    with TestClient(app) as client:
        assert client.get("/mine").status_code == 401
        assert [client.get("/mine", headers=LAPTOP).json() for _ in range(2)] == [1, 1]
        # One response for everyone: who a request is from is not asked there.
        assert [client.get("/catalog").json() for _ in range(2)] == [2, 2]


def named_in_a_header(request: Request) -> str | None:
    return request.headers.get("x-user")


async def named_in_a_header_in_time(request: Request) -> str | None:
    return request.headers.get("x-user")


TAKING_THE_REQUEST: list[Key] = [
    RequestHeader("X-User"),
    named_in_a_header,
    named_in_a_header_in_time,
    first_of(RequestHeader("X-User"), named_in_a_header),
]
ADA, EVE = {"X-User": "ada"}, {"X-User": "eve"}


@pytest.mark.parametrize("key", TAKING_THE_REQUEST)
def test_a_key_that_takes_the_request_is_asked_on_a_plain_starlette_endpoint(key: Key) -> None:
    kept = Kept(caller=key)

    @kept.pages.response("me")
    async def me(request: Request) -> Response:
        return PlainTextResponse(f"{request.headers.get('x-user')} {kept.called()}")

    with TestClient(Starlette(routes=[Route("/me", me)])) as client:
        assert client.get("/me", headers=ADA).text == "ada 1"
        # Signed in again since: another token, and the same caller.
        assert client.get("/me", headers={**ADA, "Authorization": "Bearer new"}).text == "ada 1"
        assert client.get("/me", headers=EVE).text == "eve 2"
        assert client.get("/me").text == "None 3"
        assert client.get("/me", headers=ADA).text == "ada 1"


@pytest.mark.parametrize("key", TAKING_THE_REQUEST)
def test_a_key_that_takes_the_request_is_asked_on_a_fastapi_route(key: Key) -> None:
    kept, app = Kept(caller=key), FastAPI()

    @app.get("/me")
    @kept.pages.response("me")
    async def me(x_user: Annotated[str | None, Header()] = None) -> str:
        return f"{x_user} {kept.called()}"

    with TestClient(app) as client:
        assert client.get("/me", headers=ADA).json() == "ada 1"
        assert client.get("/me", headers={**ADA, "Cookie": "session=new"}).json() == "ada 1"
        assert client.get("/me", headers=EVE).json() == "eve 2"
        assert client.get("/me").json() == "None 3"


def test_a_response_for_a_caller_known_by_the_key_alone_is_not_one_a_browser_may_keep() -> None:
    # No header of the request's that a cache knows of says who it is from: a browser that
    # stored the response could show it to whoever signs in next.
    kept, app = Kept(caller=RequestHeader("X-User")), FastAPI()

    @app.get("/me")
    @kept.pages.response("me", client_ttl=30)
    async def me() -> int:
        return kept.called()

    with TestClient(app) as client:
        by_key = [client.get("/me", headers=ADA) for _ in range(2)]
        assert [each.json() for each in by_key] == [1, 1]
        assert [said(each) for each in by_key] == [["private", "no-store"]] * 2
        carrying = client.get("/me", headers={**ADA, "Cookie": "session=1"})
        assert carrying.json() == 1
        assert said(carrying) == ["private", "max-age=30"]
        assert said(carrying, "vary") == ["authorization", "cookie"]
        assert said(client.get("/me")) == ["max-age=30"]


def test_the_apps_sign_in_runs_once_for_a_request_the_key_and_the_endpoint_both_ask() -> None:
    asked: list[str | None] = []

    def counted(authorization: Annotated[str | None, Header()] = None) -> Session | None:
        asked.append(authorization)
        return SESSIONS.get(authorization or "")

    def the_counted_user(session: Annotated[Session | None, Depends(counted)]) -> str | None:
        return None if session is None else str(session.user.id)

    kept, app = Kept(caller=the_counted_user), FastAPI()

    @app.get("/me")
    @kept.users.response("me")
    async def me(session: Annotated[Session | None, Depends(counted)]) -> int:
        return kept.called()

    with TestClient(app) as client:
        assert [client.get("/me", headers=LAPTOP).json() for _ in range(2)] == [1, 1]
    assert len(asked) == 2


def test_what_the_key_was_resolved_as_never_reaches_the_endpoint() -> None:
    kept, app = Kept(caller=the_user_of_a_request), FastAPI()

    @app.post("/me")
    @app.get("/me")
    @kept.users.response("me")
    async def me(session: SignedIn) -> int:
        return kept.called()

    with TestClient(app) as client:
        assert [client.get("/me", headers=each).json() for each in (LAPTOP, PHONE)] == [1, 1]
        # A method the route keeps nothing for is the endpoint's, called as it was written.
        assert [client.post("/me", headers=LAPTOP).json() for _ in range(2)] == [2, 3]
    assert "_pace" not in json.dumps(app.openapi())


API_KEY = APIKeyHeader(name="X-API-Key")
OWNERS = {"key-1": "ada", "key-2": "ada", "key-3": "grace"}


def the_owner(key: Annotated[str, Depends(API_KEY)]) -> str | None:
    return OWNERS.get(key)


def test_a_caller_the_key_names_is_kept_for_whatever_a_security_scheme_reads() -> None:
    # A header that a security scheme reads says a request is from someone, and does not
    # say who by itself: one owner may hold two keys. The cache's key says who.
    kept, app = Kept(caller=the_owner), FastAPI()

    @app.get("/me")
    @kept.pages.response("me", client_ttl=30)
    async def me(key: Annotated[str, Depends(API_KEY)]) -> str:
        return f"{OWNERS.get(key)} {kept.called()}"

    with TestClient(app) as client:
        made = [client.get("/me", headers={"X-API-Key": key}) for key in OWNERS]
        assert [each.json() for each in made] == ["ada 1", "ada 1", "grace 2"]
        assert said(made[0]) == ["private", "max-age=30"]
        assert said(made[0], "vary") == ["authorization", "cookie", "x-api-key"]
        unknown = client.get("/me", headers={"X-API-Key": "key-9"})
        assert unknown.json() == "None 3"
        assert unknown.headers["cache-status"] == BYPASSED


def test_a_response_that_depends_on_a_cookie_is_not_kept_by_the_callers_name_alone() -> None:
    # Without a key, a caller's copies are told apart by what the credential headers
    # carry, so a response that varies by one of them is kept. Named by the key, a caller
    # is the same whatever those headers carry, and the response is not theirs every time.
    kept, app = Kept(BY_HEADER, caller=the_user), FastAPI()

    @app.get("/greeting")
    @kept.pages.response("greeting")
    async def greeting(session: SignedIn, lang: Annotated[str, Cookie()] = "en") -> Response:
        return PlainTextResponse(f"{lang} {kept.called()}", headers={"Vary": "Cookie"})

    @app.get("/declared")
    @kept.pages.response("declared", vary=["Cookie"])
    async def declared(session: SignedIn, lang: Annotated[str, Cookie()] = "en") -> Response:
        return PlainTextResponse(f"{lang} {kept.called()}", headers={"Vary": "Cookie"})

    with TestClient(app) as client:
        english, french = ({**LAPTOP, "Cookie": f"lang={lang}"} for lang in ("en", "fr"))
        assert client.get("/greeting", headers=english).text == "en 1"
        assert client.get("/greeting", headers=french).text == "fr 2"
        assert client.get("/greeting", headers=english).headers["cache-status"] == MADE
        told = [client.get("/declared", headers=each).text for each in (english, french, english)]
        assert told == ["en 4", "fr 5", "en 4"]


class ByTheGateway(AuthenticationBackend):
    """Authentication behind a gateway, which says in a header what a request may do."""

    def __init__(self, scopes: object = None) -> None:
        self._scopes = scopes

    async def authenticate(self, conn: HTTPConnection) -> tuple[AuthCredentials, BaseUser] | None:
        name = conn.headers.get("x-user")
        if not name:
            return None
        allowed = AuthCredentials(conn.headers.get("x-allowed", "").split())
        if self._scopes is not None:
            allowed.scopes = self._scopes  # type: ignore[assignment]  # pyright: ignore[reportAttributeAccessIssue]  # ty: ignore[invalid-assignment] - what is tested
        return allowed, SimpleUser(name)


def behind_the_gateway(kept: Kept, scopes: object = None) -> FastAPI:
    app = FastAPI()
    app.add_middleware(AuthenticationMiddleware, backend=ByTheGateway(scopes))

    @app.get("/me")
    @kept.pages.response("me")
    async def me() -> int:
        return kept.called()

    return app


def test_what_starlette_allows_a_request_still_tells_a_named_callers_copies_apart() -> None:
    # One user, signed in to read and signed in to administer. The key names the user,
    # and what the app's authentication allows the request goes with the name.
    kept = Kept(caller=RequestHeader("X-User"))
    reads, runs = {**ADA, "X-Allowed": "read"}, {**ADA, "X-Allowed": "admin read"}
    with TestClient(behind_the_gateway(kept)) as client:
        made = [client.get("/me", headers=each).json() for each in (reads, runs, reads, runs)]
    assert made == [1, 2, 1, 2]


def test_a_named_caller_whose_scopes_are_not_text_is_not_kept_for(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # What the request is allowed cannot be read, so it cannot be told from one of the
    # same caller's that is allowed more.
    kept = Kept(caller=RequestHeader("X-User"))
    app = behind_the_gateway(kept, scopes=[object()])
    with TestClient(app) as client, caplog.at_level(logging.WARNING, logger="paceapi"):
        made = [client.get("/me", headers=ADA) for _ in range(2)]
    assert [each.json() for each in made] == [1, 2]
    assert [each.headers["cache-status"] for each in made] == [BYPASSED] * 2
    assert kept.watching.told == ["skip", "skip"]
    warned = [record.getMessage() for record in caplog.records]
    assert len(warned) == 1
    assert "caller=" in warned[0]
    assert "scopes" in warned[0]


def test_a_named_caller_signed_out_while_the_endpoint_ran_is_not_kept_for() -> None:
    kept, app = Kept(caller=RequestHeader("X-User")), FastAPI()
    app.add_middleware(AuthenticationMiddleware, backend=ByTheGateway())

    @app.get("/leave")
    @kept.pages.response("leave")
    async def leave(request: Request) -> int:
        request.scope["user"] = UnauthenticatedUser()
        return kept.called()

    with TestClient(app) as client:
        made = [client.get("/leave", headers=ADA).json() for _ in range(2)]
    # The key names who asked, as before. Who the app's authentication has for the
    # request is not who it had when the response was looked for.
    assert made == [1, 2]


class Member(SimpleUser):
    """A user whose class says what identifies it."""

    @property
    def identity(self) -> str:
        return self.username


class OfMembers(ByTheGateway):
    """The same gateway, in front of an app whose users say what identifies them."""

    async def authenticate(self, conn: HTTPConnection) -> tuple[AuthCredentials, BaseUser] | None:
        found = await super().authenticate(conn)
        return None if found is None else (found[0], Member(found[1].display_name))


def test_a_named_caller_made_another_user_while_the_endpoint_ran_is_not_kept_for() -> None:
    kept, app = Kept(caller=RequestHeader("X-User")), FastAPI()
    app.add_middleware(AuthenticationMiddleware, backend=OfMembers())

    @app.get("/as")
    @kept.pages.response("as")
    async def as_another(request: Request) -> int:
        # The same user object, which now says it is someone else.
        request.user.username = "eve"
        return kept.called()

    with TestClient(app) as client:
        made = [client.get("/as", headers=ADA).json() for _ in range(2)]
    assert made == [1, 2]


def test_a_route_that_calls_another_caches_route_keeps_its_own_callers_name() -> None:
    whole, part = Kept(caller=named_in_a_header), Kept(caller=nobody_in_particular)
    app = FastAPI()

    @part.pages.response("part")
    async def a_part(request: Request) -> int:
        return part.called()

    @app.get("/whole")
    @whole.pages.response("whole")
    async def the_whole(request: Request) -> int:
        await a_part(request=request)
        return whole.called()

    with TestClient(app) as client:
        made = [client.get("/whole", headers=ADA) for _ in range(2)]
    # The other cache's key named nobody for the request. This one's named Ada.
    assert [each.json() for each in made] == [1, 1]
    assert ["private" in each.headers["cache-control"] for each in made] == [True, True]


def test_a_cache_refuses_a_caller_that_is_not_a_key() -> None:
    with pytest.raises(TypeError, match="caller must be a key"):
        Cache(caller="X-User")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - what is tested


@pytest.mark.parametrize("key", [client_ip, first_of(RequestHeader("X-User"), client_ip)])
def test_a_cache_refuses_a_caller_that_goes_by_address(key: Key) -> None:
    with pytest.raises(TypeError, match="an address does not say who"):
        Cache(caller=key)


@pytest.mark.parametrize(
    "key",
    [
        authenticated_user,
        combine(RequestHeader("X-Tenant"), authenticated_user),
        first_of(combine(RequestHeader("X-Tenant"), authenticated_user), RequestHeader("X-User")),
    ],
)
def test_a_cache_refuses_a_caller_that_may_go_by_a_display_name(key: Key) -> None:
    # Two users may share a display name, and that key falls back to it.
    with pytest.raises(TypeError, match="caller cannot be authenticated_user"):
        Cache(caller=key)


def of_anything(request: object) -> str | None:
    return str(request)


def with_more_to_fill(request: Request, prefix: str = "user") -> str | None:
    return f"{prefix}:{request.headers.get('x-user')}"


def of_a_request_or_nothing(request: Request | None) -> str | None:
    return None if request is None else request.headers.get("x-user")


def with_a_default(request: Request = None) -> str | None:  # type: ignore[assignment]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-parameter-default] - what is tested
    # A default may be a marker for FastAPI to fill, one this library does not know.
    return request.headers.get("x-user")


@pytest.mark.parametrize(
    "key",
    [
        postponed_keys.unread,
        postponed_keys.unread_request,
        of_anything,
        with_more_to_fill,
        of_a_request_or_nothing,
        with_a_default,
        first_of(RequestHeader("X-User"), postponed_keys.unread),
        combine(the_user, of_anything),
    ],
)
def test_a_key_that_does_not_say_how_it_is_called_is_refused_where_a_route_is_decorated(
    key: Key,
) -> None:
    # Called with the request, a key written for FastAPI reads the request as its own
    # argument: `str(user_id)` is then where the request is in memory, which the next
    # caller's request may be too. The cache does not guess.
    kept = Kept(caller=key)
    with pytest.raises(TypeError, match="does not say how it is called"):

        @kept.pages.response("me")
        async def me(request: Request) -> Response:
            return PlainTextResponse("never")

    # One response for everyone asks nobody's name, and is decorated all the same.
    @kept.pages.response("catalog", shared=True)
    async def catalog(request: Request) -> Response:
        return PlainTextResponse("for anyone")


@pytest.mark.parametrize("key", [postponed_keys.read, postponed_keys.quoted_for_fastapi])
def test_a_key_under_postponed_annotations_that_can_be_read_is_fastapis_to_resolve(
    key: Key,
) -> None:
    kept, app = Kept(caller=key), FastAPI()

    @app.get("/me")
    @kept.users.response("me")
    async def me(authorization: Annotated[str, Header()]) -> str:
        return f"{authorization} {kept.called()}"

    with TestClient(app) as client:
        for _ in range(3):
            assert client.get("/me", headers=LAPTOP).json() == "Bearer ada-laptop 1"
            assert client.get("/me", headers=PHONE).json() == "Bearer ada-laptop 1"
            assert client.get("/me", headers=GRACE).json() == "Bearer grace 2"


def named_while_open(request: Request) -> Iterator[str | None]:
    """A key that yields, as a dependency that cleans up after itself does."""
    yield request.headers.get("x-user")


def test_a_key_that_yields_is_fastapis_to_run_though_it_takes_the_request() -> None:
    kept = Kept(caller=named_while_open)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - a dependency with `yield`
    app = FastAPI()

    @app.get("/me")
    @kept.pages.response("me")
    async def me(x_user: Annotated[str | None, Header()] = None) -> str:
        return f"{x_user} {kept.called()}"

    with TestClient(app) as client:
        made = [client.get("/me", headers=each).json() for each in (ADA, EVE, ADA, {})]
    assert made == ["ada 1", "eve 2", "ada 1", "None 3"]


def test_keys_put_together_are_fastapis_to_resolve_where_one_of_them_is() -> None:
    kept = Kept(caller=first_of(the_user, RequestHeader("X-User")))
    with TestClient(a_site(kept)) as client:
        assert [client.get("/page", headers=each).json()["made"] for each in (LAPTOP, PHONE)] == [
            1,
            1,
        ]
        assert client.get("/page", headers=ADA).json()["made"] == 2
        assert client.get("/page", headers=GRACE).json()["made"] == 3
        assert client.get("/page").json()["made"] == 4


def test_a_key_fastapi_resolves_says_so_on_an_endpoint_fastapi_does_not_call() -> None:
    kept = Kept(caller=the_user)

    @kept.pages.response("me")
    async def me(request: Request) -> Response:
        return PlainTextResponse("never")

    with (
        TestClient(Starlette(routes=[Route("/me", me)])) as client,
        pytest.raises(TypeError, match=r"the_user.*FastAPI"),
    ):
        client.get("/me")


def numbered(request: Request) -> str | None:
    return 5  # type: ignore[return-value]  # pyright: ignore[reportReturnType]  # ty: ignore[invalid-explicit-return] - what is tested


def numbered_for_fastapi(session: Signed) -> str | None:
    return 5  # type: ignore[return-value]  # pyright: ignore[reportReturnType]  # ty: ignore[invalid-explicit-return] - what is tested


@pytest.mark.parametrize("key", [numbered, numbered_for_fastapi])
def test_a_key_that_returns_what_is_not_text_is_refused(key: Key) -> None:
    kept = Kept(caller=key)
    with (
        TestClient(a_site(kept)) as client,
        pytest.raises(TypeError, match=r"numbered.* returned int"),
    ):
        client.get("/page")


def never_asked(request: Request) -> str | None:
    raise AssertionError(request.url)


async def anyones(request: Request) -> PlainTextResponse:
    return PlainTextResponse("for anyone", headers={"Cache-Control": "public, max-age=60"})


def test_in_front_of_an_app_the_caches_key_is_not_asked() -> None:
    # What is kept there is the middleware's to tell apart, by its own `entity=`.
    kept = Kept(caller=never_asked)
    keeps = Middleware(ResponseCacheMiddleware, namespace=kept.pages, resource="page")
    app = Starlette(routes=[Route("/page", anyones)], middleware=[keeps])
    with TestClient(app) as client:
        made = [client.get("/page") for _ in range(2)]
    assert [each.text for each in made] == ["for anyone"] * 2
    assert "hit" in made[1].headers["cache-status"]
