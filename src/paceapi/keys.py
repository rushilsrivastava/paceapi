"""Keys: who a request is counted against.

A key is a callable that returns a string naming the caller, or `None` when
it cannot tell who that is. What a limit does with `None` is the limit's
decision: by default it fails the request loudly, so that a key which names
nobody cannot switch a limit off unnoticed.

The keys in this module are `async`. FastAPI runs a dependency written with a
plain `def` on a worker thread, which is far more than reading an address
needs, so write your own keys with `async def` too unless they block.
"""

import hashlib
import inspect
import ipaddress
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Final, final

from starlette.requests import HTTPConnection

from paceapi._addresses import Address, read_address, read_network
from paceapi._signatures import takes_one_connection

__all__ = [
    "ClientIP",
    "ConnectionKey",
    "Key",
    "RequestHeader",
    "authenticated_user",
    "client_ip",
    "combine",
    "first_of",
]

type Key = Callable[..., str | None] | Callable[..., Awaitable[str | None]]
"""Something that names the caller of a request, or returns `None`.

In a FastAPI route a key is resolved as a dependency, so it may be `async`
and may declare dependencies of its own, such as the current user. Anywhere
else a key is called with the connection and nothing more.
"""

type ConnectionKey = Callable[[HTTPConnection], Awaitable[str | None]]
"""A key that needs nothing but the connection: its address or its headers.

Await it to use it in a key of your own: `await client_ip(request)`.
"""


@final
class ClientIP:
    """Name the caller by network address.

    By default this is the address of whoever connected. That is only the real
    caller when nothing sits in between. Behind a load balancer or reverse
    proxy, name the proxies in `trusted_proxies`; the caller is then read from
    `X-Forwarded-For`, taking the last address that is not one of the proxies.
    The header is ignored unless the connection itself comes from a trusted
    proxy, because anyone can send it.

    A proxy that reaches the app through a Unix socket has no address to
    name. Say `trust_unix_socket=True` for that.

    Args:
        trusted_proxies: The addresses or CIDR ranges of your own proxies,
            and of nothing else. An address named here is skipped when the
            caller is read from the header, so a caller inside a range that
            is too wide is counted as whoever it says it is.
        ipv6_prefix: IPv6 callers are grouped by a prefix of this many bits,
            since one subscriber controls a whole /64. Use 128 for exact
            addresses.
        trust_unix_socket: Treat a connection that has no address for the
            other end, as one over a Unix socket has not, as coming from a
            trusted proxy. Only a process on the same machine can open such
            a connection, and every one that can is believed: say this only
            where nothing but your proxy can open the socket, and the proxy
            adds the address it saw to `X-Forwarded-For`. Passed on as the
            caller wrote it, the header lets the caller choose who it is
            counted as.

    Raises:
        ValueError: If a trusted proxy is not an address or range, or the
            prefix is not between 1 and 128.
    """

    def __init__(
        self,
        *,
        trusted_proxies: Iterable[str] = (),
        ipv6_prefix: int = 64,
        trust_unix_socket: bool = False,
    ) -> None:
        if not 1 <= ipv6_prefix <= 128:  # noqa: PLR2004 - the number of bits in an IPv6 address
            msg = f"ipv6_prefix must be between 1 and 128, not {ipv6_prefix!r}."
            raise ValueError(msg)
        networks = [read_network(entry) for entry in trusted_proxies]
        self._trusted = tuple(networks)
        self._ipv6_prefix = ipv6_prefix
        self._trust_unix_socket = trust_unix_socket

    async def __call__(self, connection: HTTPConnection) -> str | None:
        """Return `"ip:<address>"` for the caller, or `None` if it cannot be told."""
        client = connection.client
        if client is None:
            # No address for the other end: in practice, a Unix socket. It can
            # only be believed about who the caller is if it was said to be
            # a proxy.
            forwarded = self._forwarded(connection) if self._trust_unix_socket else None
            return None if forwarded is None else f"ip:{self._label(forwarded)}"
        peer = read_address(client.host)
        if peer is None:  # a name, as a test client or a Unix socket may give
            return f"ip:{client.host}"
        if self._is_trusted(peer):
            peer = self._forwarded(connection) or peer
        return f"ip:{self._label(peer)}"

    def _forwarded(self, connection: HTTPConnection) -> Address | None:
        """The last forwarded address that is not one of the trusted proxies."""
        values = connection.headers.getlist("x-forwarded-for")
        entries = [entry for value in values for entry in value.split(",")]
        for entry in reversed(entries):
            address = read_address(entry)
            if address is None:
                return None
            if not self._is_trusted(address):
                return address
        return None

    def _is_trusted(self, address: Address) -> bool:
        return any(address in network for network in self._trusted)

    def _label(self, address: Address) -> str:
        if isinstance(address, ipaddress.IPv6Address) and self._ipv6_prefix < address.max_prefixlen:
            return str(ipaddress.ip_network((address, self._ipv6_prefix), strict=False))
        return str(address)


client_ip: Final = ClientIP()
"""The caller's address as seen by the server, trusting no proxy."""


@final
@dataclass(frozen=True, slots=True)
class RequestHeader:
    """Name the caller by the value of a request header.

    Use this only for a header whose value the caller cannot choose, such as
    one your own gateway sets. If any value is accepted, each new one is a new
    caller with a fresh allowance. For credentials, key on what your
    authentication found instead.

    The key holds a digest of the value exactly as it was sent, never the
    value itself, so it does not end up in the store or in logs. It gives
    `"<name>:<digest>"`, or `None` when the header is missing or blank.

    Two of these for the same header are equal, so a test can override one
    without holding the object the app made.

    Attributes:
        name: The header's name, in lower case.

    Raises:
        ValueError: If `name` is empty.
    """

    name: str

    def __post_init__(self) -> None:
        cleaned = self.name.strip().lower()
        if not cleaned:
            msg = "RequestHeader needs the name of a header, such as 'X-Tenant'."
            raise ValueError(msg)
        object.__setattr__(self, "name", cleaned)

    async def __call__(self, connection: HTTPConnection) -> str | None:
        """Return `"<name>:<digest>"`, or `None` if the header is missing or blank."""
        value = connection.headers.get(self.name, "").strip()
        if not value:
            return None
        return f"{self.name}:{hashlib.sha256(value.encode()).hexdigest()[:32]}"


async def authenticated_user(connection: HTTPConnection) -> str | None:
    """Name the caller as the user Starlette's authentication found.

    With Starlette's `AuthenticationMiddleware` in the app, this counts a
    signed-in caller as that user. It returns `None` for anyone else, and
    when there is no authentication at all, so pair it with another key:
    `first_of(authenticated_user, client_ip)`.

    Args:
        connection: The request or WebSocket being counted.

    Returns:
        `user:` followed by the user's `identity`, or by its `display_name`
        where the user class has no identity. `None` if nobody is signed in.
        Counting by `display_name` is only sound if it is unique and the
        user cannot change it, so give your user class an `identity`.
    """
    user: object = connection.scope.get("user")
    # Compared with True, because a user class that made this a method would
    # otherwise count as signed in whatever the method says.
    if getattr(user, "is_authenticated", False) is not True:
        return None
    try:
        name: object = getattr(user, "identity", None)
    except NotImplementedError:  # what Starlette's own base class does
        name = getattr(user, "display_name", None)
    return f"user:{name}" if name is not None and str(name) else None


async def resolve(key: Key, connection: HTTPConnection) -> str | None:
    """Ask a key who is calling, with only the connection to go on.

    This is how a key is resolved where FastAPI is not doing it: in the
    Starlette middleware and decorator, and inside
    [`first_of`][paceapi.keys.first_of] and [`combine`][paceapi.keys.combine]
    there.

    Args:
        key: A key that [takes the connection][paceapi.keys.takes_connection].
        connection: The request or WebSocket being counted.

    Returns:
        What the key returned, awaited if it was awaitable.
    """
    found = key(connection)
    if inspect.isawaitable(found):
        return await found
    return found


def takes_connection(key: Key) -> bool:
    """Whether a key can be called with the connection and nothing more.

    The keys in this module can, and so can a function of your own that takes
    the request. A key written for FastAPI to fill in, with a parameter such
    as `user: User = Depends(current_user)` or `x_tenant: str = Header()`,
    cannot: called with the connection alone it would see the marker, not
    the value.

    Args:
        key: The key to look at.

    Returns:
        `True` if `key(connection)` is a complete call.
    """
    if isinstance(key, _Composed):
        return all(takes_connection(part) for part in key.keys)
    return takes_one_connection(key)


def address_alone(key: Key) -> bool:
    """Whether a key can name a caller by nothing but an address.

    [`client_ip`][paceapi.keys.client_ip] does. So does
    `first_of(user_key, client_ip)`, for every caller that `user_key`
    names nobody for. `combine(user_key, client_ip)` does not: it names
    nobody unless `user_key` does.

    An address is enough to count requests by. It does not say whose a
    response is, since many callers can share one, and what keeps a
    response for each caller asks this of its key.

    Args:
        key: The key to look at.

    Returns:
        `True` if some caller could be named by an address and nothing
        more. A function of your own is taken not to.
    """
    if isinstance(key, ClientIP):
        return True
    if isinstance(key, _Composed):
        alone = [address_alone(part) for part in key.keys]
        return any(alone) if key.verb == "first_of" else all(alone)
    return False


def first_of(*keys: Key) -> Key:
    """Use the first of several keys that names the caller.

    `first_of(user_key, client_ip)` counts a signed-in caller as that user
    and everyone else by address.

    Every key is resolved on each request, so one that refuses the request
    outright (an auth dependency that answers 401, say) still does. Give
    `first_of` keys that return `None` when they have nothing to say.

    Args:
        *keys: The keys to try, in order. At least two.

    Returns:
        A key that gives the first value that is not `None`, or `None`.

    Raises:
        TypeError: If fewer than two keys are given.
    """
    return _Composed("first_of", keys, _first)


def combine(*keys: Key) -> Key:
    """Count each combination of several keys separately.

    `combine(user_key, client_ip)` keeps one bucket per user per address.

    Args:
        *keys: The keys to join. At least two.

    Returns:
        A key that joins the values with `+`, or gives `None` if any of
        them is `None`. A `+` inside a value is written `%2B`, so two
        different combinations never make the same key.

    Raises:
        TypeError: If fewer than two keys are given.
    """
    return _Composed("combine", keys, _joined)


def _first(found: Sequence[str | None]) -> str | None:
    return next((value for value in found if value is not None), None)


def _joined(found: Sequence[str | None]) -> str | None:
    values = [value for value in found if value is not None]
    if len(values) != len(found):
        return None
    # Escaping the separator keeps ("a+b", "c") and ("a", "b+c") apart.
    return "+".join(value.replace("%", "%25").replace("+", "%2B") for value in values)


@final
class _Composed:
    """Several keys behind one.

    FastAPI resolves each of them as a dependency and passes the results by
    name. Called with a connection instead, it resolves them itself.
    """

    def __init__(
        self,
        verb: str,
        keys: tuple[Key, ...],
        choose: Callable[[Sequence[str | None]], str | None],
    ) -> None:
        if len(keys) < 2:  # noqa: PLR2004 - composing one key is a mistake
            msg = "Composing keys needs at least two keys."
            raise TypeError(msg)
        self.keys = keys
        self.verb = verb
        self._choose = choose

    def __repr__(self) -> str:
        # Short enough to read in an error message about one of the keys.
        names = [
            repr(key)
            if isinstance(key, _Composed)
            else getattr(key, "__name__", type(key).__name__)
            for key in self.keys
        ]
        return f"{self.verb}({', '.join(names)})"

    @property
    def __signature__(self) -> inspect.Signature:
        # FastAPI reads this to learn what to resolve. Building it needs
        # FastAPI, so it is put off until something asks.
        from paceapi.integrations.fastapi import keys_signature  # noqa: PLC0415

        return keys_signature(self.keys)

    async def __call__(
        self, connection: HTTPConnection | None = None, /, **found: str | None
    ) -> str | None:
        if connection is not None:
            return self._choose([await resolve(key, connection) for key in self.keys])
        return self._choose([found[f"key{index}"] for index in range(len(self.keys))])
