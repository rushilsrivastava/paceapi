"""Checking what a route says about how its responses are kept."""

from collections.abc import Sequence
from typing import Final, cast

SAFE: Final = frozenset({"GET", "HEAD"})
"""The methods whose response depends on nothing in a body."""


def whole(client_ttl: object) -> float | None:
    """Check how long a client may keep a response: `None`, or seconds from zero up."""
    if client_ttl is None:
        return None
    if isinstance(client_ttl, bool) or not isinstance(client_ttl, (int, float)):
        msg = f"client_ttl must be a number of seconds; got {client_ttl!r}."
        raise TypeError(msg)
    if not 0 <= client_ttl < float("inf"):
        msg = f"client_ttl must be zero or more, and finite; got {client_ttl!r}."
        raise ValueError(msg)
    return float(client_ttl)


def header_names(given: object) -> tuple[str, ...]:
    """Check the headers a response is said to depend on."""
    names = _texts("vary", "header", given)
    if "*" in names:
        msg = (
            'vary cannot be "*": a response that depends on everything about a request '
            "cannot be kept for another."
        )
        raise ValueError(msg)
    return names


def methods_kept(given: object, key: object) -> frozenset[str]:
    """Check the methods whose responses are kept."""
    names = frozenset(name.upper() for name in _texts("methods", "method", given))
    if not names:
        msg = "methods must name at least one method."
        raise ValueError(msg)
    with_body = sorted(names - SAFE)
    if with_body and key is None:
        msg = (
            f"methods names {' and '.join(with_body)}, whose body is not part of the key: two "
            "requests with different bodies would be sent one response. Say what tells them "
            "apart with key=."
        )
        raise TypeError(msg)
    return names


def _texts(what: str, each: str, given: object) -> tuple[str, ...]:
    if isinstance(given, str) or not isinstance(given, Sequence):
        msg = f"{what} must be a list of {each} names; got {given!r}."
        raise TypeError(msg)
    names = cast("Sequence[object]", given)
    if not all(isinstance(name, str) for name in names):
        msg = f"{what} must be a list of {each} names; got {given!r}."
        raise TypeError(msg)
    return tuple(cast("Sequence[str]", names))
