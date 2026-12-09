"""Which request headers a FastAPI route's security schemes read.

A security scheme is a dependency that FastAPI knows to be about who a
request is from: `APIKeyHeader`, `HTTPBearer`, `OAuth2PasswordBearer` and
the rest of `fastapi.security`. The header one reads says who a request
is from, as `Authorization` does, whether or not a cache was told of it.

This module needs FastAPI. Nothing in paceapi imports it until a request
has matched a route of FastAPI's.
"""

import inspect
from collections.abc import Callable, Mapping
from functools import partial
from typing import cast

from fastapi.dependencies.utils import get_dependant
from fastapi.openapi.models import APIKey, APIKeyIn
from fastapi.security.base import SecurityBase


def headers_read(dependant: object, provider: object) -> tuple[str, ...]:
    """The request headers that the security schemes among a route's dependencies read.

    Args:
        dependant: What FastAPI made of the route's dependencies: its own,
            its routers' and the app's, and whatever those depend on.
        provider: What holds the route's `dependency_overrides`, which is
            the app, or `None`. What an app put in a dependency's place
            is what runs, with dependencies of its own: FastAPI works
            those out for each request, and so does this.

    Returns:
        The headers' names, in lower case and in order.
    """
    put: object = getattr(provider, "dependency_overrides", None)
    overrides: Mapping[object, object] = (
        cast("Mapping[object, object]", put) if isinstance(put, Mapping) else {}
    )
    found: set[str] = set()
    left: list[object] = [dependant]
    while left:
        each = left.pop()
        call: object = getattr(each, "call", None)
        if overrides and call in overrides:
            call = overrides[call]
            each = (
                None
                if isinstance(call, SecurityBase)
                else get_dependant(path="", call=cast("Callable[..., object]", call))
            )
        scheme = scheme_of(call)
        if scheme is not None:
            found.update(_read_by(scheme))
        left.extend(cast("list[object]", getattr(each, "dependencies", [])))
    return tuple(sorted(found))


def scheme_of(call: object) -> SecurityBase | None:
    """The security scheme a dependency is, or `None`.

    A scheme is one through a `functools.partial` and through what
    `functools.wraps` wrapped it in, however many times over: what wraps
    a scheme calls it, and so reads what the scheme reads.
    """
    found, under = call, None
    while under is not found:
        while isinstance(found, partial):
            found = found.func
        under, found = found, inspect.unwrap(cast("Callable[..., object]", found))
    return found if isinstance(found, SecurityBase) else None


def _read_by(scheme: SecurityBase) -> tuple[str, ...]:
    """The request header one scheme reads.

    A key in the query is in no header, and the query already tells one
    request from another. Every other scheme of FastAPI's reads
    `Authorization`: HTTP basic, bearer and digest, OAuth2 and OpenID
    Connect. A scheme of an app's own is taken to read it too.
    """
    model: object = getattr(scheme, "model", None)
    if not isinstance(model, APIKey):
        return ("authorization",)
    if model.in_ == APIKeyIn.header:
        return (model.name.lower(),)
    return ("cookie",) if model.in_ == APIKeyIn.cookie else ()
