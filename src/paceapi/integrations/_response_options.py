"""Checking what a route says about how its responses are kept, and for whom."""

import inspect
from collections.abc import Callable
from typing import Final

from starlette.websockets import WebSocket

from paceapi._headers import names_of_headers, texts
from paceapi.cache._checks import named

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
    names = frozenset(name.upper() for name in texts("methods", "method", given))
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


def a_resource(resource: object) -> str:
    """Check the resource a route was given to keep its responses under.

    Raises:
        TypeError: If it is not text. The endpoint itself is what the
            decorator comes to when it is written without its parentheses.
            A class is told only that it is not text: with the
            parentheses it would be refused again, as no function.
        ValueError: If it is empty or blank.
    """
    if callable(resource) and not inspect.isclass(resource):
        name: str = getattr(resource, "__name__", type(resource).__name__)
        msg = (
            f"response() was given the endpoint {name}() itself, where a resource goes. "
            "Write the decorator with its parentheses: @namespace.response()."
        )
        raise TypeError(msg)
    return named("resource", resource)


def named_after(endpoint: object) -> str:
    """The resource of a route that was given none: the name of its endpoint.

    Raises:
        TypeError: If the endpoint has no name of its own, or is a method,
            whose name every other view of its kind has as well.
    """
    name: object = getattr(endpoint, "__name__", None)
    if not isinstance(name, str) or name == "<lambda>":
        msg = (
            f"{endpoint!r} has no name of its own to keep its responses under, as a lambda "
            "and a functools.partial have not. Give response() a resource."
        )
        raise TypeError(msg)
    qualified: str = getattr(endpoint, "__qualname__", name)
    inside = qualified.rpartition(".")[0]
    if inside and not inside.endswith("<locals>"):
        msg = (
            f"{qualified} is a method, and every view of its kind has one of that name: "
            "their responses would all be kept as one resource. Give response() a resource."
        )
        raise TypeError(msg)
    return named("resource", name)


def a_function(endpoint: object) -> Callable[..., object]:
    """Refuse what is not a function to decorate, such as a class."""
    if inspect.isclass(endpoint) or not callable(endpoint):
        msg = f"response() goes on a function, the endpoint itself; got {endpoint!r}."
        raise TypeError(msg)
    return endpoint


def whole_bytes(given: object) -> int:
    """Check the longest body that is kept or copied: a whole number of bytes, at least one."""
    if isinstance(given, bool) or not isinstance(given, int):
        msg = f"max_body must be a whole number of bytes; got {given!r}."
        raise TypeError(msg)
    if given < 1:
        msg = f"max_body must be at least 1; got {given!r}."
        raise ValueError(msg)
    return given
