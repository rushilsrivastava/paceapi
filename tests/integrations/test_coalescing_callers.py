"""Who a coalesced request is from: a signed-in user is sent only what was made for that user."""

import asyncio
from collections.abc import Mapping

import httpx
import pytest
from starlette.applications import Starlette
from starlette.authentication import (
    AuthCredentials,
    AuthenticationBackend,
    BaseUser,
    UnauthenticatedUser,
)
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from paceapi.integrations.starlette import CoalescingMiddleware
from tests.integrations.test_held_places import Door, asking, until
from tests.integrations.test_response_callers import (
    GATEWAY,
    AllowedOddly,
    Blank,
    Called,
    Described,
    Flagged,
    Member,
    Mixed,
    NamedByTheGateway,
    Unnamed,
    Unsaid,
)

pytestmark = pytest.mark.anyio

ME = "/me"


def a_site(
    door: Door,
    *,
    first: str,
    backend: AuthenticationBackend | None = None,
    signs_out: bool = False,
    said: Mapping[str, str] | None = None,
) -> Starlette:
    """An app behind a gateway that names the user in `X-User`.

    Args:
        door: What keeps a request in the endpoint until it is opened.
        first: Which of the two middleware a request reaches first:
            `"authentication"` or `"coalescing"`.
        backend: What authenticates, where it is not the gateway's.
        signs_out: Whether the endpoint signs the request out before it answers.
        said: Headers on every response.
    """

    async def me(request: Request) -> Response:
        await door.through()
        who: object = request.scope["user"]
        allowed = " ".join(request.scope["auth"].scopes)
        if signs_out:
            request.scope["user"] = UnauthenticatedUser()
        return PlainTextResponse(f"{getattr(who, 'name', 'nobody')}: {allowed}", headers=said)

    authentication = Middleware(
        AuthenticationMiddleware, backend=backend or NamedByTheGateway(Member)
    )
    coalescing = Middleware(CoalescingMiddleware)
    order = [coalescing, authentication]
    if first == "authentication":
        order.reverse()
    return Starlette(routes=[Route(ME, me)], middleware=order)


class Fickle(Member):
    """A user whose identity is not there to be read the second time, as one loaded late may be."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.asked = 0

    @property
    def identity(self) -> str:
        self.asked += 1
        if self.asked == 2:
            msg = "the session it was loaded in is closed"
            raise RuntimeError(msg)
        return f"member-{self.name}"


class Staff(Member):
    """A member of staff, known by the number staff are given."""

    @property
    def identity(self) -> str:
        return self.name.partition("-")[2]


class Client(Staff):
    """A client, known by the number clients are given: the same numbers, over again."""


class StaffAndClients(AuthenticationBackend):
    """Authentication with a user class for staff and another for clients."""

    async def authenticate(self, conn: HTTPConnection) -> tuple[AuthCredentials, BaseUser]:
        name = conn.headers["x-user"]
        user = Staff if name.startswith("staff") else Client
        return AuthCredentials(["authenticated"]), user(name)


class AllowedAsNobody(AuthenticationBackend):
    """Authentication that says what a request may do and not who it is from, as a key's may."""

    async def authenticate(self, conn: HTTPConnection) -> tuple[AuthCredentials, BaseUser]:
        return AuthCredentials(conn.headers.get("x-allowed", "").split()), UnauthenticatedUser()


def from_(name: str, **more: str) -> dict[str, str]:
    """The headers of a request the gateway passes on for a user."""
    return {**GATEWAY, "X-User": name, **more}


def told(answers: list[httpx.Response]) -> list[str]:
    return [answer.text for answer in answers]


@pytest.mark.parametrize("user", [Member, Unsaid])
async def test_two_users_behind_one_gateway_token_are_not_sent_one_response(
    user: type[Member],
) -> None:
    door = Door()
    app = a_site(door, first="coalescing", backend=NamedByTheGateway(user))
    ada = asyncio.create_task(asking(app, ME, **from_("ada")))
    await until(lambda: door.inside == 1)
    grace = asyncio.create_task(asking(app, ME, **from_("grace")))
    await asyncio.sleep(0.01)
    assert door.inside == 1  # nothing the middleware has seen tells them apart: grace waits
    door.open.set()
    # What was made for ada is ada's. Grace is answered by the app, as herself.
    assert told([*await ada, *await grace]) == ["ada: authenticated", "grace: authenticated"]
    assert door.inside == 2


@pytest.mark.parametrize("user", [Member, Unsaid])
async def test_where_authentication_runs_first_two_users_are_two_callers(
    user: type[Member],
) -> None:
    door = Door()
    app = a_site(door, first="authentication", backend=NamedByTheGateway(user))
    ada = asyncio.create_task(asking(app, ME, **from_("ada")))
    grace = asyncio.create_task(asking(app, ME, **from_("grace")))
    await until(lambda: door.inside == 2)  # neither waited for the other
    door.open.set()
    assert told([*await ada, *await grace]) == ["ada: authenticated", "grace: authenticated"]


async def test_where_authentication_runs_first_a_users_own_requests_are_answered_by_one() -> None:
    door = Door()
    app = a_site(door, first="authentication")
    mine = asyncio.create_task(asking(app, ME, ME, **from_("ada")))
    await until(lambda: door.inside == 1)
    await asyncio.sleep(0.01)
    assert door.inside == 1
    door.open.set()
    assert told(await mine) == ["ada: authenticated", "ada: authenticated"]
    assert door.inside == 1


async def test_one_user_allowed_two_things_is_two_callers() -> None:
    door = Door()
    app = a_site(door, first="authentication")
    reading = asyncio.create_task(asking(app, ME, **from_("ada")))
    running = asyncio.create_task(asking(app, ME, **from_("ada", **{"X-Allowed": "admin"})))
    await until(lambda: door.inside == 2)  # what one may see is not what the other may
    door.open.set()
    assert told([*await reading, *await running]) == [
        "ada: authenticated",
        "ada: authenticated admin",
    ]


async def test_the_account_numbered_5_is_not_the_one_whose_key_is_5() -> None:
    door = Door()
    app = a_site(door, first="authentication", backend=NamedByTheGateway(Mixed))
    staff = asyncio.create_task(asking(app, ME, **from_("staff-5")))
    client = asyncio.create_task(asking(app, ME, **from_("client-5")))
    await until(lambda: door.inside == 2)
    door.open.set()
    assert told([*await staff, *await client]) == [
        "staff-5: authenticated",
        "client-5: authenticated",
    ]


async def test_staff_numbered_5_is_not_the_client_numbered_5() -> None:
    door = Door()
    app = a_site(door, first="authentication", backend=StaffAndClients())
    staff = asyncio.create_task(asking(app, ME, **from_("staff-5")))
    client = asyncio.create_task(asking(app, ME, **from_("client-5")))
    await until(lambda: door.inside == 2)  # one identity, and two classes of user
    door.open.set()
    assert told([*await staff, *await client]) == [
        "staff-5: authenticated",
        "client-5: authenticated",
    ]


@pytest.mark.parametrize("user", [Unnamed, Blank, Called, Described, Flagged])
async def test_a_user_who_cannot_be_told_from_another_always_reaches_the_app(
    user: type[Member],
) -> None:
    door = Door()
    app = a_site(door, first="authentication", backend=NamedByTheGateway(user))
    # The same name twice: nothing here could tell that, were it two users.
    both = asyncio.create_task(asking(app, ME, ME, **from_("ada")))
    await until(lambda: door.inside == 2)
    door.open.set()
    assert told(await both) == ["ada: authenticated", "ada: authenticated"]


async def test_a_user_whose_scopes_cannot_be_told_always_reaches_the_app() -> None:
    door = Door()

    async def me(request: Request) -> Response:
        return PlainTextResponse(str(await door.through()))

    app = Starlette(
        routes=[Route(ME, me)],
        middleware=[
            Middleware(AuthenticationMiddleware, backend=AllowedOddly([object()])),
            Middleware(CoalescingMiddleware),
        ],
    )
    both = asyncio.create_task(asking(app, ME, ME, **from_("ada")))
    await until(lambda: door.inside == 2)
    door.open.set()
    assert told(await both) == ["2", "2"]


@pytest.mark.parametrize("first", ["authentication", "coalescing"])
async def test_requests_from_nobody_are_answered_by_one_whichever_runs_first(first: str) -> None:
    door = Door()
    app = a_site(door, first=first)
    both = asyncio.create_task(asking(app, ME, ME, **GATEWAY))
    await until(lambda: door.inside == 1)
    await asyncio.sleep(0.01)
    assert door.inside == 1
    door.open.set()
    assert told(await both) == ["nobody: ", "nobody: "]
    assert door.inside == 1


async def test_a_response_from_an_endpoint_that_signs_the_request_out_is_not_shared() -> None:
    door = Door()
    app = a_site(door, first="authentication", signs_out=True)
    both = asyncio.create_task(asking(app, ME, ME, **from_("ada")))
    await until(lambda: door.inside == 1)
    await asyncio.sleep(0.01)
    assert door.inside == 1  # one user's two requests: the second waits
    door.open.set()
    assert told(await both) == ["ada: authenticated", "ada: authenticated"]
    # By the time it answered, the first was no longer from the user it was matched as.
    assert door.inside == 2


async def test_what_is_private_to_a_user_is_shared_with_that_users_own_requests() -> None:
    door = Door()
    app = a_site(door, first="authentication", said={"Cache-Control": "private"})
    # No credential header at all: the gateway names the user and signs nothing.
    mine = asyncio.create_task(asking(app, ME, ME, **{"X-User": "ada"}))
    await until(lambda: door.inside == 1)
    await asyncio.sleep(0.01)
    door.open.set()
    assert told(await mine) == ["ada: authenticated", "ada: authenticated"]
    assert door.inside == 1


async def test_what_is_private_is_not_shared_among_requests_from_nobody() -> None:
    door = Door()
    app = a_site(door, first="authentication", said={"Cache-Control": "private"})
    both = asyncio.create_task(asking(app, ME, ME))
    await until(lambda: door.inside == 1)
    await asyncio.sleep(0.01)
    door.open.set()
    assert told(await both) == ["nobody: ", "nobody: "]
    assert door.inside == 2


async def test_requests_from_nobody_allowed_different_things_are_two_callers() -> None:
    door = Door()
    app = a_site(door, first="authentication", backend=AllowedAsNobody())
    allowed = asyncio.create_task(asking(app, ME, **GATEWAY, **{"X-Allowed": "reports"}))
    other = asyncio.create_task(asking(app, ME, **GATEWAY))
    await until(lambda: door.inside == 2)  # what one may see is not what the other may
    door.open.set()
    assert told([*await allowed, *await other]) == ["nobody: reports", "nobody: "]


async def test_what_a_request_from_nobody_is_allowed_is_not_who_it_is_from() -> None:
    door = Door()
    app = a_site(
        door, first="authentication", backend=AllowedAsNobody(), said={"Cache-Control": "private"}
    )
    # Allowed the same, and by two keys for all that is known: what is private is one's.
    both = asyncio.create_task(asking(app, ME, ME, **{"X-Allowed": "reports"}))
    await until(lambda: door.inside == 1)
    await asyncio.sleep(0.01)
    door.open.set()
    assert told(await both) == ["nobody: reports", "nobody: reports"]
    assert door.inside == 2


async def test_where_coalescing_runs_first_what_was_made_under_a_scope_is_not_shared() -> None:
    door = Door()
    app = a_site(door, first="coalescing", backend=AllowedAsNobody())
    allowed = asyncio.create_task(asking(app, ME, **GATEWAY, **{"X-Allowed": "reports"}))
    await until(lambda: door.inside == 1)
    other = asyncio.create_task(asking(app, ME, **GATEWAY))
    await asyncio.sleep(0.01)
    assert door.inside == 1  # nothing the middleware has seen tells them apart: it waits
    door.open.set()
    assert told([*await allowed, *await other]) == ["nobody: reports", "nobody: "]
    assert door.inside == 2


async def test_who_a_request_is_from_is_read_once_to_match_it() -> None:
    # Read again once the request was taken as the first, and failing there, it left
    # every later request for the same thing waiting on one that had gone.
    door = Door()
    door.open.set()
    app = a_site(door, first="authentication", backend=NamedByTheGateway(Fickle))
    for _ in range(2):
        (answer,) = await asyncio.wait_for(asking(app, ME, **from_("ada")), 1)
        assert answer.text == "ada: authenticated"


async def test_a_user_that_cannot_be_read_when_the_response_starts_still_gets_its_response() -> (
    None
):
    # Read again when the response starts, to see that the request is still from whoever
    # it was matched as. Failing there, it took the response from the caller it was for.
    door = Door()
    app = a_site(door, first="authentication", backend=NamedByTheGateway(Fickle))
    one = asyncio.create_task(asking(app, ME, **from_("ada")))
    await until(lambda: door.inside == 1)
    other = asyncio.create_task(asking(app, ME, **from_("ada")))
    await asyncio.sleep(0.01)
    assert door.inside == 1  # the second waits on the first
    door.open.set()
    answers = [*await asyncio.wait_for(one, 1), *await asyncio.wait_for(other, 1)]
    assert told(answers) == ["ada: authenticated", "ada: authenticated"]
    assert door.inside == 2  # nothing says the two are one user's: each is answered itself


class Unreadable(Member):
    """A user whose identity cannot be read at all, as one whose row has gone cannot."""

    @property
    def identity(self) -> str:
        msg = "the user's row has gone"
        raise RuntimeError(msg)


async def test_a_request_whose_user_cannot_be_read_reaches_the_app() -> None:
    door = Door()
    door.open.set()
    app = a_site(door, first="authentication", backend=NamedByTheGateway(Unreadable))
    (answer,) = await asyncio.wait_for(asking(app, ME, **from_("ada")), 1)
    assert answer.text == "ada: authenticated"
