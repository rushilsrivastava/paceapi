"""Keys: who a request is counted against."""

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import TYPE_CHECKING, Annotated, cast

import pytest
from fastapi import Cookie, Depends, Header, Query
from fastapi.params import Depends as Marker
from starlette.authentication import BaseUser, SimpleUser, UnauthenticatedUser
from starlette.requests import HTTPConnection, Request
from starlette.websockets import WebSocket
from typing_extensions import TypeAliasType as OlderAlias  # noqa: UP035 - not typing's own kind

from paceapi.keys import (
    ClientIP,
    Key,
    RequestHeader,
    address_alone,
    authenticated_user,
    client_ip,
    combine,
    first_of,
    not_read,
    resolve,
    takes_connection,
)
from tests.integrations import postponed_keys

if TYPE_CHECKING:
    # Names that exist for the type checker and not when the code runs, as an import
    # kept out of the runtime does.
    from starlette import requests as checked
    from starlette import websockets as sockets
    from starlette.requests import HTTPConnection as OnlyForTheChecker


def connection(peer: str | None, **headers: str) -> HTTPConnection:
    raw = [(name.replace("_", "-").encode(), value.encode()) for name, value in headers.items()]
    client = None if peer is None else (peer, 50000)
    return HTTPConnection({"type": "http", "client": client, "headers": raw})


PROXIED = ClientIP(trusted_proxies=["10.0.0.0/8"])


@pytest.mark.parametrize(
    ("key", "peer", "forwarded", "expected"),
    [
        (client_ip, "203.0.113.7", None, "ip:203.0.113.7"),
        (client_ip, "203.0.113.7", "6.6.6.6", "ip:203.0.113.7"),  # forged header, untrusted peer
        (PROXIED, "203.0.113.7", "6.6.6.6", "ip:203.0.113.7"),  # the peer is not a trusted proxy
        (PROXIED, "10.0.0.5", "198.51.100.9", "ip:198.51.100.9"),
        (PROXIED, "10.0.0.5", "198.51.100.9, 10.0.0.7", "ip:198.51.100.9"),  # second proxy skipped
        (
            PROXIED,
            "10.0.0.5",
            "6.6.6.6, 198.51.100.9",
            "ip:198.51.100.9",
        ),  # caller prepended a fake
        (PROXIED, "10.0.0.5", "10.0.0.9, 10.0.0.7", "ip:10.0.0.5"),  # every hop is trusted
        (PROXIED, "10.0.0.5", None, "ip:10.0.0.5"),
        (PROXIED, "10.0.0.5", "not-an-address", "ip:10.0.0.5"),
        (
            PROXIED,
            "10.0.0.5",
            "198.51.100.9,",
            "ip:10.0.0.5",
        ),  # a blank entry where the caller should be
        (PROXIED, "10.0.0.5", "198.51.100.9:4711", "ip:198.51.100.9"),
        (PROXIED, "10.0.0.5", "[2001:db8:1:2:3:4:5:6]:443", "ip:2001:db8:1:2::/64"),
        (client_ip, "2001:db8:1:2:3:4:5:6", None, "ip:2001:db8:1:2::/64"),
        (client_ip, "::ffff:203.0.113.7", None, "ip:203.0.113.7"),
        (ClientIP(ipv6_prefix=128), "2001:db8:1:2:3:4:5:6", None, "ip:2001:db8:1:2:3:4:5:6"),
        (
            ClientIP(trusted_proxies=["::ffff:10.0.0.5"]),
            "10.0.0.5",
            "198.51.100.9",
            "ip:198.51.100.9",
        ),
        (client_ip, "testclient", None, "ip:testclient"),  # a peer that is a name, not an address
        # A whole range of proxies written in the IPv4-mapped form.
        (
            ClientIP(trusted_proxies=["::ffff:10.0.0.0/104"]),
            "10.0.0.5",
            "198.51.100.9",
            "ip:198.51.100.9",
        ),
        (
            ClientIP(trusted_proxies=["::ffff:10.0.0.0/104"]),
            "11.0.0.5",
            "198.51.100.9",
            "ip:11.0.0.5",
        ),
        # Proxies that speak IPv6.
        (
            ClientIP(trusted_proxies=["fd00::/8"]),
            "fd12:3456::1",
            "2001:db8:1:2:3:4:5:6, fd12:3456::2",
            "ip:2001:db8:1:2::/64",
        ),
        (ClientIP(trusted_proxies=["fd00::/8"]), "2001:db8::1", "6.6.6.6", "ip:2001:db8::/64"),
        # Longer than any address is written: read all the same, and not taken for one.
        (PROXIED, "10.0.0.5", "203.0.113.9," + " " * 70 + "198.51.100.9", "ip:198.51.100.9"),
        (PROXIED, "10.0.0.5", "9" * 80, "ip:10.0.0.5"),
    ],
)
@pytest.mark.anyio
async def test_client_ip(key: ClientIP, peer: str, forwarded: str | None, expected: str) -> None:
    headers = {} if forwarded is None else {"x_forwarded_for": forwarded}
    assert await key(connection(peer, **headers)) == expected


@pytest.mark.anyio
async def test_client_ip_is_none_without_a_peer() -> None:
    assert await client_ip(connection(None)) is None
    assert await client_ip(connection(None, x_forwarded_for="6.6.6.6")) is None
    assert await PROXIED(connection(None, x_forwarded_for="6.6.6.6")) is None


OVER_A_SOCKET = ClientIP(trust_unix_socket=True)


@pytest.mark.parametrize(
    ("key", "forwarded", "expected"),
    [
        (OVER_A_SOCKET, "198.51.100.9", "ip:198.51.100.9"),
        (OVER_A_SOCKET, "6.6.6.6, 198.51.100.9", "ip:198.51.100.9"),  # caller prepended a fake
        (OVER_A_SOCKET, "2001:db8:1:2:3:4:5:6", "ip:2001:db8:1:2::/64"),
        (
            # A second proxy between the caller and the one on the socket.
            ClientIP(trusted_proxies=["10.0.0.0/8"], trust_unix_socket=True),
            "6.6.6.6, 198.51.100.9, 10.0.0.7",
            "ip:198.51.100.9",
        ),
        (OVER_A_SOCKET, None, None),  # something local, not the proxy: nobody to name
        (OVER_A_SOCKET, "not-an-address", None),
    ],
)
@pytest.mark.anyio
async def test_a_trusted_unix_socket_is_read_as_a_trusted_proxy(
    key: ClientIP, forwarded: str | None, expected: str | None
) -> None:
    headers = {} if forwarded is None else {"x_forwarded_for": forwarded}
    assert await key(connection(None, **headers)) == expected


@pytest.mark.anyio
async def test_trusting_a_unix_socket_changes_nothing_for_a_peer_with_an_address() -> None:
    # The option is about connections with no address. This one has an address, and it is
    # not a trusted proxy's, so what it forwards is ignored as always.
    assert await OVER_A_SOCKET(connection("203.0.113.7", x_forwarded_for="6.6.6.6")) == (
        "ip:203.0.113.7"
    )


@pytest.mark.anyio
async def test_several_forwarding_headers_are_read_in_order() -> None:
    scope = {
        "type": "http",
        "client": ("10.0.0.5", 1),
        "headers": [
            (b"x-forwarded-for", b"6.6.6.6"),
            (b"x-forwarded-for", b"198.51.100.9, 10.0.0.7"),
        ],
    }
    assert await PROXIED(HTTPConnection(scope)) == "ip:198.51.100.9"


def test_client_ip_rejects_a_proxy_it_cannot_read() -> None:
    with pytest.raises(ValueError, match="trusted_proxies"):
        ClientIP(trusted_proxies=["ten"])


@pytest.mark.parametrize("prefix", [0, 129])
def test_client_ip_rejects_an_impossible_prefix(prefix: int) -> None:
    with pytest.raises(ValueError, match="ipv6_prefix"):
        ClientIP(ipv6_prefix=prefix)


@pytest.mark.anyio
async def test_header_key_identifies_the_value_without_storing_it() -> None:
    key = RequestHeader("X-API-Key")
    first = await key(connection("203.0.113.7", x_api_key="secret-one"))
    assert first is not None
    assert first.startswith("x-api-key:")
    assert "secret-one" not in first
    assert len(first) == len("x-api-key:") + 32
    assert await key(connection("203.0.113.7", x_api_key="secret-one")) == first
    assert await key(connection("203.0.113.7", x_api_key="secret-two")) != first


@pytest.mark.anyio
@pytest.mark.parametrize("headers", [{}, {"x_api_key": "   "}])
async def test_header_key_is_none_when_the_header_is_missing_or_blank(
    headers: dict[str, str],
) -> None:
    assert await RequestHeader("x-api-key")(connection("203.0.113.7", **headers)) is None


def test_header_needs_a_name() -> None:
    with pytest.raises(ValueError, match="name of a header"):
        RequestHeader(" ")


async def someone() -> str | None:
    raise NotImplementedError


def composed(key: object) -> Callable[..., Awaitable[str | None]]:
    """A composed key as FastAPI calls it: with what each of its keys resolved to."""
    return cast("Callable[..., Awaitable[str | None]]", key)


@pytest.mark.anyio
async def test_combined_keys_cannot_be_mistaken_for_one_another() -> None:
    # Joined naively, ("x+y", "z") and ("x", "y+z") would be the same bucket.
    both = composed(combine(someone, someone))
    assert await both(key0="user:1", key1="ip:203.0.113.7") == "user:1+ip:203.0.113.7"
    assert await both(key0="x+y", key1="z") != await both(key0="x", key1="y+z")
    assert await both(key0="x%2By", key1="z") != await both(key0="x+y", key1="z")
    assert await both(key0="user:1", key1=None) is None


@pytest.mark.anyio
async def test_the_first_key_with_an_answer_is_used_as_it_is() -> None:
    either = composed(first_of(someone, someone))
    assert await either(key0=None, key1="a+b") == "a+b"
    assert await either(key0=None, key1=None) is None


def test_header_keys_for_the_same_header_are_the_same_key() -> None:
    assert RequestHeader("X-Tenant") == RequestHeader("x-tenant ")
    assert RequestHeader("X-Tenant") != RequestHeader("X-Team")
    assert len({RequestHeader("X-Tenant"), RequestHeader("x-tenant")}) == 1
    assert RequestHeader("X-Tenant").name == "x-tenant"
    assert repr(RequestHeader("X-Tenant")) == "RequestHeader(name='x-tenant')"


# Keys outside FastAPI


@pytest.mark.anyio
async def test_a_composed_key_resolves_from_the_connection_alone() -> None:
    tenant = RequestHeader("X-Tenant")
    named = connection("203.0.113.7", x_tenant="acme")
    anonymous = connection("203.0.113.7")
    either = first_of(tenant, client_ip)
    assert await resolve(either, named) == await tenant(named)
    assert await resolve(either, anonymous) == "ip:203.0.113.7"
    both = combine(tenant, client_ip)
    assert await resolve(both, named) == f"{await tenant(named)}+ip:203.0.113.7"
    assert await resolve(both, anonymous) is None


@pytest.mark.anyio
async def test_keys_nested_inside_one_another_resolve_too() -> None:
    key = first_of(RequestHeader("X-Api-Key"), combine(RequestHeader("X-Tenant"), client_ip))
    assert await resolve(key, connection("203.0.113.7")) is None
    found = await resolve(key, connection("203.0.113.7", x_tenant="acme"))
    assert found is not None
    assert found.endswith("+ip:203.0.113.7")


@pytest.mark.anyio
async def test_a_plain_function_and_an_async_one_both_resolve() -> None:
    def by_path(conn: HTTPConnection) -> str:
        return f"path:{conn.scope.get('path', '/')}"

    async def nobody(conn: HTTPConnection) -> str | None:
        return None

    assert await resolve(by_path, connection("203.0.113.7")) == "path:/"
    assert await resolve(nobody, connection("203.0.113.7")) is None
    assert await resolve(first_of(nobody, by_path), connection("203.0.113.7")) == "path:/"


def needs_a_user(conn: HTTPConnection, user: str) -> str:
    return user


def has_a_default(conn: HTTPConnection, shard: int = 0) -> str:
    return str(shard)


def typed_as_a_request(request: Request) -> str:
    return "r"


def typed_as_a_socket(socket: WebSocket) -> str:
    return "w"


def typed_as_something_else(user_id: int) -> str:
    return str(user_id)


def has_a_default_of_its_own(conn: HTTPConnection | None = None) -> str:
    return "d"


def typed_as_either(conn: Request | WebSocket) -> str:
    return "e"


def typed_as_a_request_or_nothing(conn: Request | None) -> str:
    return "o"


def typed_with_a_note(conn: Annotated[Request, "the request"]) -> str:
    return "a"


def typed_as_anything(conn: object) -> str:
    return "x"


def takes_whatever_comes(*args: object) -> str:
    return "v"


class Unreadable:
    """A callable that says nothing sensible about how to call it."""

    __signature__ = "ask someone else"

    def __call__(self, conn: HTTPConnection) -> str:
        return "?"


# Keys written for FastAPI, which fills these parameters in. Called with the connection
# alone they would see the marker itself, and put every caller in one bucket.


async def current_user() -> str:
    return "ada"


def from_a_dependency(user: str = Depends(current_user)) -> str:
    return user


def from_a_header(request: Request, x_tenant: str = Header("public")) -> str:
    return x_tenant


def from_the_query(request: Request, tenant: str = Query("public")) -> str:
    return tenant


def from_a_cookie(request: Request, tenant: str = Cookie("")) -> str:
    return tenant


def from_an_annotated_header(
    request: Request, x_tenant: Annotated[str, Header()] = "public"
) -> str:
    return x_tenant


async def from_a_dependency_that_cleans_up(request: Request) -> AsyncIterator[str]:
    yield "ada"


def takes_nothing() -> str:
    return "n"


def by_keyword_only(*, conn: HTTPConnection) -> str:
    return "k"


def typed_as_a_name_only_the_type_checker_sees(conn: "OnlyForTheChecker") -> str:
    return "?"


def typed_as_a_request_only_the_type_checker_sees(conn: "checked.Request") -> str:
    return "?"


def typed_as_a_request_or_nothing_only_the_type_checker_sees(conn: "checked.Request | None") -> str:
    return "?"


def typed_as_a_connection_only_the_type_checker_sees(conn: "checked.HTTPConnection") -> str:
    return "?"


def typed_as_a_socket_only_the_type_checker_sees(conn: "sockets.WebSocket") -> str:
    return "?"


def typed_as_a_request_or_what_only_the_type_checker_sees(
    conn: "checked.Request | OnlyForTheChecker",
) -> str:
    return "?"


def from_a_dependency_only_the_type_checker_can_read(
    user: "Annotated[OnlyForTheChecker, Depends(current_user)]",
) -> str:
    return str(user)


def from_a_dependency_only_the_type_checker_can_read_after_the_request(
    request: Request, user: "Annotated[OnlyForTheChecker | None, Depends(current_user)]" = None
) -> str:
    return str(user)


def typed_as_two_names_only_the_type_checker_sees(
    conn: "OnlyForTheChecker", other: "checked.Request | OnlyForTheChecker | None" = None
) -> str:
    return "?"


# FastAPI looks behind a `type` alias for what it is to fill in.
type FromAHeader = Annotated[str | None, Header()]
type OnlyTheCheckerCanRead = Annotated[OnlyForTheChecker | None, Depends(current_user)]
FromAHeaderTheOlderWay = OlderAlias(  # noqa: UP040 - as above
    "FromAHeaderTheOlderWay", Annotated[str | None, Header()]
)


def from_a_header_behind_an_alias(request: Request, x_tenant: FromAHeader = None) -> str:
    return str(x_tenant)


def from_a_header_behind_an_older_alias(
    request: Request, x_tenant: FromAHeaderTheOlderWay = None
) -> str:
    return str(x_tenant)


def from_an_alias_only_the_type_checker_can_read(
    request: Request, user: OnlyTheCheckerCanRead = None
) -> str:
    return str(user)


class OurOwn(Marker):
    """An app's own kind of `Depends`."""


def from_a_dependency_of_the_apps_own_kind(
    request: Request, user: object = OurOwn(current_user)
) -> str:
    return str(user)


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        (client_ip, True),
        (ClientIP(trusted_proxies=["10.0.0.0/8"]), True),
        (RequestHeader("X-Api-Key"), True),
        (first_of(RequestHeader("X-Api-Key"), client_ip), True),
        (combine(client_ip, first_of(RequestHeader("X-Tenant"), client_ip)), True),
        (has_a_default, True),
        (typed_as_a_request, True),
        (typed_as_a_socket, True),
        (has_a_default_of_its_own, True),
        (typed_as_either, True),
        (typed_as_a_request_or_nothing, True),
        (typed_with_a_note, True),
        (typed_as_anything, True),
        (takes_whatever_comes, True),
        # An import kept for the type checker is how a linter likes `Request` imported. An
        # annotation that cannot be read is gone by its text, and that text names the request.
        (typed_as_a_request_only_the_type_checker_sees, True),
        (typed_as_a_request_or_nothing_only_the_type_checker_sees, True),
        (typed_as_a_connection_only_the_type_checker_sees, True),
        (typed_as_a_socket_only_the_type_checker_sees, True),
        (postponed_keys.unread_request, True),
        # Quoted where annotations are text already, it is text twice over, and still read.
        (postponed_keys.quoted, True),
        (postponed_keys.quoted_beside_what_cannot_be_read, True),
        # An object that is called, and a function with an argument filled in, are read
        # against the module they were written in as well.
        (postponed_keys.by_header, True),
        (postponed_keys.by_header_watched, True),
        (postponed_keys.by_a_header_given_before, True),
        # Any other text says nothing of what it names: the connection under another name,
        # or what FastAPI was meant to fill in. Called with the connection, the second
        # would name every caller by the connection itself.
        (typed_as_a_name_only_the_type_checker_sees, False),
        (typed_as_a_request_or_what_only_the_type_checker_sees, False),
        (from_a_dependency_only_the_type_checker_can_read, False),
        (postponed_keys.unread, False),
        (first_of(RequestHeader("X-Api-Key"), postponed_keys.unread), False),
        # After the connection, too: called with it alone, such a key would see its default.
        (from_a_dependency_only_the_type_checker_can_read_after_the_request, False),
        (postponed_keys.unread_after_the_request, False),
        (from_a_header_behind_an_alias, False),
        (from_a_header_behind_an_older_alias, False),
        (from_an_alias_only_the_type_checker_can_read, False),
        (from_a_dependency_of_the_apps_own_kind, False),
        (needs_a_user, False),
        (typed_as_something_else, False),
        (takes_nothing, False),
        (by_keyword_only, False),
        (from_a_dependency, False),
        (from_a_header, False),
        (from_the_query, False),
        (from_a_cookie, False),
        (from_an_annotated_header, False),
        (from_a_dependency_that_cleans_up, False),
        (first_of(from_a_header, client_ip), False),
        (Unreadable(), False),
        (first_of(needs_a_user, client_ip), False),
    ],
)
def test_whether_a_key_can_be_called_with_the_connection_alone(
    key: object, *, expected: bool
) -> None:
    assert takes_connection(cast("Key", key)) is expected


def test_a_key_that_is_refused_is_told_which_annotation_could_not_be_read() -> None:
    told = not_read(typed_as_a_name_only_the_type_checker_sees)
    assert told.startswith(" Its annotation `OnlyForTheChecker` could not be read.")
    assert "not under `TYPE_CHECKING`" in told
    # Inside a key made of others, too.
    within = not_read(first_of(RequestHeader("X-Api-Key"), postponed_keys.unread))
    assert "`Annotated[User | int | None, Depends(user_id)]` could not be read" in within
    # The one that is in the way is named: not `Request`, which is taken at its word.
    after = not_read(postponed_keys.unread_after_the_request)
    assert "`Annotated[User | int | None, Depends(user_id)]` could not be read" in after
    # The first of them, where there are several, and an alias by its name.
    assert "`OnlyForTheChecker` could not" in not_read(
        typed_as_two_names_only_the_type_checker_sees
    )
    behind = not_read(from_an_alias_only_the_type_checker_can_read)
    assert "`OnlyTheCheckerCanRead` could not be read" in behind
    assert not_read(postponed_keys.unread_request) == ""
    made_of_both = first_of(postponed_keys.unread_request, postponed_keys.unread)
    assert "`Annotated[User | int | None, Depends(user_id)]` could not" in not_read(made_of_both)
    # Nothing is added where every annotation was read, or there is no signature to read.
    assert not_read(needs_a_user) == ""
    assert not_read(cast("Key", Unreadable())) == ""


# Starlette's own authentication


def signed_in(user: object) -> HTTPConnection:
    return HTTPConnection(
        {"type": "http", "client": ("203.0.113.7", 1), "headers": [], "user": user}
    )


class Named(BaseUser):
    """A user class that says who it is only through `display_name`, as older Starlette's do."""

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def display_name(self) -> str:
        return "Ada"


@pytest.mark.anyio
async def test_a_signed_in_user_is_counted_as_that_user() -> None:
    assert await authenticated_user(signed_in(SimpleUser("ada"))) == "user:ada"


@pytest.mark.anyio
async def test_a_user_without_an_identity_is_counted_by_display_name() -> None:
    assert await authenticated_user(signed_in(Named())) == "user:Ada"


class Nameless(Named):
    """A signed-in user with nothing to tell users apart by."""

    @property
    def display_name(self) -> str:
        return ""


@pytest.mark.anyio
async def test_a_user_with_no_name_at_all_is_nobody() -> None:
    # Counting them would put every such user in one bucket.
    assert await authenticated_user(signed_in(Nameless())) is None


class Numbered(Named):
    """A user with an identity that is not its display name, and not a string either."""

    @property
    def identity(self) -> str:
        return cast("str", 42)


class Guest(Numbered):
    """Somebody the app knows of, who has not signed in."""

    @property
    def is_authenticated(self) -> bool:
        return False


class Unfinished(Numbered):
    """A user object whose identity has not been filled in."""

    @property
    def identity(self) -> str:
        return cast("str", None)


class OldFashioned:
    """A user class that wrote `is_authenticated` as a method, which is always true to `if`."""

    identity = "guest"

    def is_authenticated(self) -> bool:
        return False


@pytest.mark.anyio
async def test_the_identity_is_what_counts_where_there_is_one() -> None:
    assert await authenticated_user(signed_in(Numbered())) == "user:42"


@pytest.mark.anyio
async def test_somebody_who_has_not_signed_in_is_nobody_whatever_they_are_called() -> None:
    assert await authenticated_user(signed_in(Guest())) is None
    assert await authenticated_user(signed_in(OldFashioned())) is None


@pytest.mark.anyio
async def test_an_identity_of_none_is_no_name() -> None:
    assert await authenticated_user(signed_in(Unfinished())) is None


def test_a_composed_key_says_what_it_is_made_of() -> None:
    key = first_of(from_a_header, combine(RequestHeader("X-Tenant"), client_ip))
    assert repr(key) == "first_of(from_a_header, combine(RequestHeader, ClientIP))"


@pytest.mark.anyio
async def test_nobody_signed_in_is_nobody() -> None:
    assert await authenticated_user(signed_in(UnauthenticatedUser())) is None
    assert await authenticated_user(connection("203.0.113.7")) is None  # no authentication at all


@pytest.mark.anyio
async def test_signed_in_users_and_everyone_else_by_address() -> None:
    key = first_of(authenticated_user, client_ip)
    assert await resolve(key, signed_in(SimpleUser("ada"))) == "user:ada"
    assert await resolve(key, signed_in(UnauthenticatedUser())) == "ip:203.0.113.7"


async def by_session(request: Request) -> str | None:
    return request.cookies.get("session")


API_KEY = RequestHeader("X-API-Key")


@pytest.mark.parametrize(
    ("key", "alone"),
    [
        (client_ip, True),
        (ClientIP(trusted_proxies=["10.0.0.1"]), True),
        (API_KEY, False),
        (by_session, False),  # a function of your own is taken at its word
        # Whoever the first names nobody for is named by their address.
        (first_of(API_KEY, client_ip), True),
        (first_of(client_ip, API_KEY), True),
        (first_of(API_KEY, by_session), False),
        (first_of(API_KEY, first_of(by_session, client_ip)), True),
        # Joined to something that names the caller, an address is never alone.
        (combine(API_KEY, client_ip), False),
        (combine(client_ip, ClientIP(trusted_proxies=["10.0.0.1"])), True),
        (combine(first_of(API_KEY, client_ip), by_session), False),
        (first_of(combine(API_KEY, client_ip), by_session), False),
        (first_of(combine(client_ip, client_ip), by_session), True),
    ],
)
def test_whether_a_key_can_name_a_caller_by_an_address_alone(key: Key, *, alone: bool) -> None:
    assert address_alone(key) is alone
