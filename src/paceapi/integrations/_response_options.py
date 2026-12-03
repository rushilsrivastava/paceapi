"""Checking what a route says about how its responses are kept, and for whom."""

import inspect
import re
from collections.abc import Callable, Sequence
from typing import Final, cast

from starlette.websockets import WebSocket

from paceapi.cache._checks import yes_or_no

SAFE: Final = frozenset({"GET", "HEAD"})
"""The methods whose response depends on nothing in a body."""

SAYS_WHO: Final = ("authorization", "cookie")
"""The request headers that say who a request is from."""

_A_NAME: Final = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
"""What a header's name is made of."""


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
    names = names_of_headers("vary", given)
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


def not_for_anyone(
    *, private: object, shared: object, told_apart: bool, varying: Sequence[str]
) -> tuple[str, ...]:
    """Work out which request headers put a request outside what a route keeps.

    What a route keeps with nothing to say whose it is, is for anyone. A
    request that says who it is from is not anyone: answered from what is
    kept, or kept itself, it would hand one caller's response to another.
    Unless the route tells callers apart, or says that one response is
    shared by everyone who is let in.

    Args:
        private: The route's `private=`.
        shared: The route's `shared=`.
        told_apart: Whether an entity or a key says whose a response is.
        varying: The request headers the route says its responses depend on.

    Returns:
        The names of the headers, in lower case. None if every request
        may be answered from what is kept.

    Raises:
        TypeError: If either switch is not `True` or `False`, or the route
            says its responses are private and nothing tells one user's
            from another's.
    """
    is_private, is_shared = yes_or_no("private", private), yes_or_no("shared", shared)
    declared = {name.lower() for name in varying}
    if is_private and not (told_apart or declared.intersection(SAYS_WHO)):
        msg = (
            "private=True says a response is for one user, and nothing here tells one user's "
            "response from another's: the next user would be sent it. Say whose it is with "
            'entity=, or what tells them apart with key= or vary=["Authorization"].'
        )
        raise TypeError(msg)
    if is_shared or told_apart:
        return ()
    return tuple(name for name in SAYS_WHO if name not in declared)


def an_endpoint(endpoint: object, signature: inspect.Signature, owner: str) -> None:
    """Refuse an endpoint whose response cannot be kept whole.

    Raises:
        TypeError: If it yields its response, or is a WebSocket endpoint.
    """
    called: object = getattr(endpoint, "__call__", None)  # noqa: B004 - the method itself is wanted
    for function in (endpoint, called):
        if inspect.isasyncgenfunction(function) or inspect.isgeneratorfunction(function):
            msg = (
                f"{owner}() yields its response a piece at a time, and a response is kept "
                "whole. Leave the decorator off, or return the whole of it."
            )
            raise TypeError(msg)
    for parameter in signature.parameters.values():
        annotation: object = parameter.annotation
        if isinstance(annotation, type) and issubclass(annotation, WebSocket):
            msg = f"{owner}() is a WebSocket endpoint: it has no response to keep."
            raise TypeError(msg)


def a_function(endpoint: object) -> Callable[..., object]:
    """Refuse what is not a function to decorate, such as a class."""
    if inspect.isclass(endpoint) or not callable(endpoint):
        msg = f"response() goes on a function, the endpoint itself; got {endpoint!r}."
        raise TypeError(msg)
    return endpoint


def _texts(what: str, each: str, given: object) -> tuple[str, ...]:
    if isinstance(given, str) or not isinstance(given, Sequence):
        msg = f"{what} must be a list of {each} names; got {given!r}."
        raise TypeError(msg)
    names = cast("Sequence[object]", given)
    if not all(isinstance(name, str) for name in names):
        msg = f"{what} must be a list of {each} names; got {given!r}."
        raise TypeError(msg)
    return tuple(cast("Sequence[str]", names))


def names_of_headers(what: str, given: object) -> tuple[str, ...]:
    """Check a list of header names: each has to be something a header can be called.

    Two names in one piece of text, or a name with a space or a colon in
    it, would match no header, and callers the list was to tell apart
    would be taken for one.

    Raises:
        TypeError: If it is not a list of text.
        ValueError: If one of them could never be a header's name.
    """
    names = _texts(what, "header", given)
    if not all(_A_NAME.fullmatch(name) for name in names):
        msg = f"{what} must be a list of header names; got {given!r}."
        raise ValueError(msg)
    return names


def whole_bytes(given: object) -> int:
    """Check the longest body that is kept or copied: a whole number of bytes, at least one."""
    if isinstance(given, bool) or not isinstance(given, int):
        msg = f"max_body must be a whole number of bytes; got {given!r}."
        raise TypeError(msg)
    if given < 1:
        msg = f"max_body must be at least 1; got {given!r}."
        raise ValueError(msg)
    return given
