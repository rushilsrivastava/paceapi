"""What the Starlette decorator has to work out about the endpoint it wraps."""

import functools
import inspect
from collections.abc import Mapping, Sequence
from typing import cast

from starlette.requests import HTTPConnection


def named(endpoint: object, scope: str | None) -> tuple[str, str]:
    """What to call an endpoint in an error, and the bucket it counts in."""
    name: object = getattr(endpoint, "__qualname__", None)
    if inspect.isclass(endpoint):
        msg = (
            f"@limited goes on a method of {endpoint.__name__}, such as get, not on the class. "
            "Each method then keeps a limit of its own."
        )
        raise TypeError(msg)
    if scope is not None:
        return str(name or "The endpoint"), scope
    if name is None:
        msg = (
            f"{endpoint!r} has no name of its own to keep a bucket under, as a "
            "functools.partial has not. Give the limit a scope=."
        )
        raise TypeError(msg)
    return str(name), f"{getattr(endpoint, '__module__', '')}.{name}"


def is_async_endpoint(endpoint: object) -> bool:
    """Whether calling an endpoint gives something to await, as Starlette works it out."""
    while isinstance(endpoint, functools.partial):
        endpoint = cast("object", endpoint.func)
    call: object = getattr(endpoint, "__call__", None)  # noqa: B004 - the method itself is wanted
    return inspect.iscoroutinefunction(endpoint) or inspect.iscoroutinefunction(call)


def connection_among(
    name: str, args: Sequence[object], kwargs: Mapping[str, object]
) -> HTTPConnection:
    """Find the request an endpoint was called with."""
    for value in (*args, *kwargs.values()):
        if isinstance(value, HTTPConnection):
            return cast("HTTPConnection", value)
    msg = (
        f"{name} was called without a request, so there is nobody to count. "
        "@limited is for Starlette endpoints, which are called with the request."
    )
    raise TypeError(msg)
