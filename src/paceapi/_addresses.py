"""Reading network addresses as they turn up in configuration and in headers."""

import ipaddress
from functools import lru_cache
from typing import Final

type Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def read_network(entry: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
    """Read one trusted proxy: an address or a CIDR range, IPv4-mapped ranges as IPv4."""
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


_LONGEST: Final = 64
"""No address is written longer than this, with its brackets and its port."""


def read_address(text: str) -> Address | None:
    """Read an address, with or without a port or brackets. `None` if it is not one."""
    # Remembered, because the same few peers send most of an app's requests. What is
    # too long to be an address is read afresh, so that nothing long is kept.
    return _read(text) if len(text) > _LONGEST else _remembered(text)


def _read(text: str) -> Address | None:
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


_remembered: Final = lru_cache(maxsize=1024)(_read)
