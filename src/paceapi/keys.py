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
from typing import Final, cast, final

from starlette.requests import HTTPConnection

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

type _Address = ipaddress.IPv4Address | ipaddress.IPv6Address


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
        trusted_proxies: The addresses or CIDR ranges of your own proxies.
        ipv6_prefix: IPv6 callers are grouped by a prefix of this many bits,
            since one subscriber controls a whole /64. Use 128 for exact
            addresses.
        trust_unix_socket: Treat a connection that has no address for the
            other end, as one over a Unix socket has not, as coming from a
            trusted proxy. Only a process on the same machine can open such
            a connection.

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
        networks = [_network(entry) for entry in trusted_proxies]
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
        peer = _address(client.host)
        if peer is None:  # a name, as a test client or a Unix socket may give
            return f"ip:{client.host}"
        if self._is_trusted(peer):
            peer = self._forwarded(connection) or peer
        return f"ip:{self._label(peer)}"

    def _forwarded(self, connection: HTTPConnection) -> _Address | None:
        """The last forwarded address that is not one of the trusted proxies."""
        values = connection.headers.getlist("x-forwarded-for")
        entries = [entry for value in values for entry in value.split(",")]
        for entry in reversed(entries):
            address = _address(entry)
            if address is None:
                return None
            if not self._is_trusted(address):
                return address
        return None

    def _is_trusted(self, address: _Address) -> bool:
        return any(address in network for network in self._trusted)

    def _label(self, address: _Address) -> str:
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
    """
    user: object = connection.scope.get("user")
    if not getattr(user, "is_authenticated", False):
        return None
    try:
        name = str(cast("object", getattr(user, "identity", "")))
    except NotImplementedError:  # what Starlette's own base class does
        name = str(cast("object", getattr(user, "display_name", "")))
    return f"user:{name}" if name else None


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

    The keys in this module can, and so can a function of your own with one
    parameter. A key that asks for anything else, such as the current user
    from a FastAPI dependency, needs FastAPI to resolve it.

    Args:
        key: The key to look at.

    Returns:
        `True` if `key(connection)` is a complete call.
    """
    if isinstance(key, _Composed):
        return all(takes_connection(part) for part in key.keys)
    try:
        parameters = list(inspect.signature(key, eval_str=True).parameters.values())
    except (TypeError, ValueError, NameError):
        return False
    if not parameters:
        return False
    first, *rest = parameters
    positional = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    if first.kind not in positional or first.default is not inspect.Parameter.empty:
        return False
    if any(_is_required(parameter) for parameter in rest):
        return False
    annotation: object = first.annotation
    return annotation is inspect.Parameter.empty or (
        isinstance(annotation, type) and issubclass(annotation, HTTPConnection)
    )


def _is_required(parameter: inspect.Parameter) -> bool:
    variadic = (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    return parameter.default is inspect.Parameter.empty and parameter.kind not in variadic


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
    return _Composed(keys, _first)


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
    return _Composed(keys, _joined)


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
        self, keys: tuple[Key, ...], choose: Callable[[Sequence[str | None]], str | None]
    ) -> None:
        if len(keys) < 2:  # noqa: PLR2004 - composing one key is a mistake
            msg = "Composing keys needs at least two keys."
            raise TypeError(msg)
        self.keys = keys
        self._choose = choose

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


def _network(entry: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
    try:
        network = ipaddress.ip_network(entry, strict=False)
    except ValueError:
        msg = f"trusted_proxies must hold addresses or CIDR ranges; could not read {entry!r}."
        raise ValueError(msg) from None
    if not isinstance(network, ipaddress.IPv6Network):
        return network
    mapped = network.network_address.ipv4_mapped
    if mapped is None:
        return network
    # Peers are compared as IPv4, so an IPv4-mapped range is kept as the IPv4
    # range it stands for. The mapping takes up the first 96 bits.
    return ipaddress.ip_network((mapped, network.prefixlen - 96), strict=False)


def _address(text: str) -> _Address | None:
    """Read an address, with or without a port or brackets. `None` if it is not one."""
    candidate = text.strip()
    if candidate.startswith("["):
        candidate = candidate[1:].partition("]")[0]
    elif candidate.count(":") == 1:
        candidate = candidate.partition(":")[0]
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address
