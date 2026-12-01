"""Keys: who a request is counted against."""

import pytest
from starlette.requests import HTTPConnection

from paceapi.keys import ClientIP, client_ip, header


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
    ],
)
def test_client_ip(key: ClientIP, peer: str, forwarded: str | None, expected: str) -> None:
    headers = {} if forwarded is None else {"x_forwarded_for": forwarded}
    assert key(connection(peer, **headers)) == expected


def test_client_ip_is_none_without_a_peer() -> None:
    assert client_ip(connection(None)) is None


def test_several_forwarding_headers_are_read_in_order() -> None:
    scope = {
        "type": "http",
        "client": ("10.0.0.5", 1),
        "headers": [
            (b"x-forwarded-for", b"6.6.6.6"),
            (b"x-forwarded-for", b"198.51.100.9, 10.0.0.7"),
        ],
    }
    assert PROXIED(HTTPConnection(scope)) == "ip:198.51.100.9"


def test_client_ip_rejects_a_proxy_it_cannot_read() -> None:
    with pytest.raises(ValueError, match="trusted_proxies"):
        ClientIP(trusted_proxies=["ten"])


@pytest.mark.parametrize("prefix", [0, 129])
def test_client_ip_rejects_an_impossible_prefix(prefix: int) -> None:
    with pytest.raises(ValueError, match="ipv6_prefix"):
        ClientIP(ipv6_prefix=prefix)


def test_header_key_identifies_the_value_without_storing_it() -> None:
    key = header("X-API-Key")
    first = key(connection("203.0.113.7", x_api_key="secret-one"))
    assert first is not None
    assert first.startswith("x-api-key:")
    assert "secret-one" not in first
    assert len(first) == len("x-api-key:") + 32
    assert key(connection("203.0.113.7", x_api_key="secret-one")) == first
    assert key(connection("203.0.113.7", x_api_key="secret-two")) != first


@pytest.mark.parametrize("headers", [{}, {"x_api_key": "   "}])
def test_header_key_is_none_when_the_header_is_missing_or_blank(headers: dict[str, str]) -> None:
    assert header("x-api-key")(connection("203.0.113.7", **headers)) is None


def test_header_needs_a_name() -> None:
    with pytest.raises(ValueError, match="name of a header"):
        header(" ")
