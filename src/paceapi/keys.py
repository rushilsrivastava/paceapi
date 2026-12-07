"""Keys: the caller a request is counted against.

A key is a callable that returns a string identifying the caller, or `None`
when it cannot identify one. The limit decides how to handle `None`: by
default it fails the request loudly, so a missing key cannot disable a
limit unnoticed.

The keys in this module are `async`. FastAPI runs a plain `def` dependency
on a worker thread, which is far more overhead than reading an address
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
from paceapi._signatures import names_a_connection, takes_one_connection, unread_annotations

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
"""A callable that returns a string identifying a request's caller, or `None`.

In a FastAPI route a key is resolved as a dependency, so it can be `async`
and can declare its own dependencies, such as the current user. Everywhere
else a key is called with the connection as its only argument.
"""

type ConnectionKey = Callable[[HTTPConnection], Awaitable[str | None]]
"""A key that needs only the connection: its address or its headers.

Await it to use it inside a custom key: `await client_ip(request)`.
"""


@final
class ClientIP:
    """Identify the caller by network address.

    By default this is the peer address of the connection, which is the real
    caller only when clients connect directly. Behind a load balancer or
    reverse proxy, list the proxies in `trusted_proxies`. The caller is then
    read from `X-Forwarded-For`, taking the last address that is not one of
    the proxies. The header is ignored unless the connection itself comes
    from a trusted proxy, because any client can send it.

    A proxy that connects to the app over a Unix socket has no address to
    list. Pass `trust_unix_socket=True` for that.

    Args:
        trusted_proxies: The addresses or CIDR ranges of your own proxies,
            and of nothing else. An address listed here is skipped when the
            caller is read from the header, so a caller inside a range that
            is too wide is keyed by whatever address it sends.
        ipv6_prefix: IPv6 callers are grouped by a prefix of this many bits,
            because one subscriber controls a whole /64. Use 128 for exact
            addresses.
        trust_unix_socket: Treat a connection with no peer address, such as
            one over a Unix socket, as coming from a trusted proxy. Only a
            process on the same machine can open such a connection, and
            every such connection is trusted. Enable this only when nothing
            but your proxy can open the socket and the proxy appends the
            address it saw to `X-Forwarded-For`. If the proxy forwards the
            header as the caller wrote it, the caller chooses the address
            it is keyed by.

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
        """Return `"ip:<address>"` for the caller, or `None` if it cannot be determined.

        An IPv6 address is reported as its network, such as
        `ip:2001:db8::/64`, unless `ipv6_prefix` is 128.
        """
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
"""The caller's address as the server sees it, with no trusted proxies."""


@final
@dataclass(frozen=True, slots=True)
class RequestHeader:
    """Identify the caller by the value of a request header.

    Use this only for a header whose value the caller cannot choose, such as
    one your own gateway sets. If any value is accepted, each new value is a
    new caller with a fresh allowance. For credentials, key on the
    authenticated identity instead.

    - **Hashed values:** The key contains a digest of the value with
      surrounding whitespace removed, never the value itself, so the value
      is not written to the store or to logs. The key is `"<name>:<digest>"`, or `None` when
      the header is missing or blank.
    - **Equality:** Two instances for the same header are equal, so a test
      can override one without a reference to the instance the app created.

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
    """Identify the caller as the user set by Starlette's authentication.

    With Starlette's `AuthenticationMiddleware` in the app, this identifies
    a signed-in caller as that user. It returns `None` for any other caller,
    and when there is no authentication at all, so pair it with another key:
    `first_of(authenticated_user, client_ip)`.

    Args:
        connection: The request or WebSocket being counted.

    Returns:
        `user:` followed by the user's `identity`, or by its `display_name`
        when `identity` raises `NotImplementedError`, as Starlette's
        `BaseUser` does. `None` if no user is signed in, or the user has
        neither.
        Keying on `display_name` is only safe if it is unique and the user
        cannot change it, so give your user class an `identity`.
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
    """Resolve a key by calling it with only the connection.

    This is how a key is resolved where FastAPI does not resolve it: in the
    Starlette middleware and decorator, and inside
    [`first_of`][paceapi.keys.first_of] and [`combine`][paceapi.keys.combine]
    when they are used there.

    Args:
        key: A key that [takes the connection][paceapi.keys.takes_connection].
        connection: The request or WebSocket being counted.

    Returns:
        The key's return value, awaited if it was awaitable.
    """
    found = key(connection)
    if inspect.isawaitable(found):
        return await found
    return found


def takes_connection(key: Key) -> bool:
    """Return whether a key can be called with the connection alone.

    The keys in this module can, and so can a custom function that takes the
    request. A key that relies on FastAPI injection, with a parameter such
    as `user: User = Depends(current_user)` or `x_tenant: str = Header()`,
    cannot: called with the connection alone, it would receive the marker
    instead of the value.

    Neither can a key with a parameter whose annotation cannot be read: it
    may be what FastAPI was meant to fill in. The exception is a first
    parameter whose annotation names the connection by its text, as
    `Request` imported under `TYPE_CHECKING` does.

    Args:
        key: The key to inspect.

    Returns:
        `True` if `key(connection)` is a complete call.
    """
    if isinstance(key, _Composed):
        return all(takes_connection(part) for part in key.keys)
    return takes_one_connection(key)


def not_read(key: Key) -> str:
    """Say which annotation of a key could not be read, to end the error that refuses the key.

    Args:
        key: A key that does not [take the connection][paceapi.keys.takes_connection].

    Returns:
        A sentence that starts with a space, or nothing if every annotation
        of the key was read.
    """
    texts = [
        text
        for part in parts(key)
        for text in unread_annotations(part)
        if not names_a_connection(text)  # which is taken at its word, and is not in the way
    ]
    if not texts:
        return ""
    return (
        f" Its annotation `{texts[0]}` could not be read. If that parameter takes the "
        "connection, annotate it `Request` or `HTTPConnection`. If not, import what the "
        "annotation names where the key is defined, and not under `TYPE_CHECKING`."
    )


def address_alone(key: Key) -> bool:
    """Return whether a key can identify a caller by address alone.

    [`client_ip`][paceapi.keys.client_ip] does. So does
    `first_of(user_key, client_ip)`, for every caller that `user_key`
    returns no key for. `combine(user_key, client_ip)` does not: it returns
    no key unless `user_key` returns one.

    An address is enough to count requests by. It does not identify who a
    response belongs to, because many callers can share one address, so
    code that caches a response per caller checks its key with this.

    Args:
        key: The key to inspect.

    Returns:
        `True` if some caller could be identified by an address and nothing
        more. A custom function is assumed not to.
    """
    if isinstance(key, ClientIP):
        return True
    if isinstance(key, _Composed):
        alone = [address_alone(part) for part in key.keys]
        return any(alone) if key.verb == "first_of" else all(alone)
    return False


def parts(key: Key) -> tuple[Key, ...]:
    """Return the keys a key is made of.

    Args:
        key: The key to take apart.

    Returns:
        Every key that [`first_of`][paceapi.keys.first_of] or
        [`combine`][paceapi.keys.combine] put into `key`, at any depth and
        in order. The key itself, if neither made it.
    """
    if isinstance(key, _Composed):
        return tuple(part for each in key.keys for part in parts(each))
    return (key,)


def first_of(*keys: Key) -> Key:
    """Use the first of several keys that identifies the caller.

    `first_of(user_key, client_ip)` identifies a signed-in caller by user
    and every other caller by address.

    Every key is resolved on each request, so a key that rejects the request
    itself (such as an auth dependency that responds with 401) still rejects
    it. Pass `first_of` keys that return `None` when they cannot identify
    the caller.

    Args:
        *keys: The keys to try, in order. At least two.

    Returns:
        A key that returns the first value that is not `None`, or `None`.

    Raises:
        TypeError: If fewer than two keys are given.
    """
    return _Composed("first_of", keys, _first)


def combine(*keys: Key) -> Key:
    """Count each combination of several keys separately.

    `combine(user_key, client_ip)` uses one bucket per user per address.

    Args:
        *keys: The keys to join. At least two.

    Returns:
        A key that joins the values with `+`, or returns `None` if any of
        them is `None`. A `+` inside a value is escaped as `%2B`, so two
        different combinations never produce the same key.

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
