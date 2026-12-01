"""Keys: who a request is counted against."""

from collections.abc import Awaitable, Callable
from typing import cast

import pytest
from starlette.requests import HTTPConnection

from paceapi.keys import ClientIP, RequestHeader, client_ip, combine, first_of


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
