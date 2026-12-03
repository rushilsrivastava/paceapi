"""Which request headers a FastAPI route's security schemes read.

A security scheme is a dependency that FastAPI knows to be about who a
request is from: `APIKeyHeader`, `HTTPBearer`, `OAuth2PasswordBearer` and
the rest of `fastapi.security`. The header one reads says who a request
is from, as `Authorization` does, whether or not a cache was told of it.

This module needs FastAPI. Nothing in paceapi imports it until a request
has matched a route of FastAPI's.
"""

from typing import cast

from fastapi.openapi.models import APIKey, APIKeyIn
from fastapi.security.base import SecurityBase


def headers_read(dependant: object) -> tuple[str, ...]:
    """The request headers that the security schemes among a route's dependencies read.

    Args:
        dependant: What FastAPI made of the route's dependencies: its own,
            its routers' and the app's, and whatever those depend on.

    Returns:
        The headers' names, in lower case and in order.
    """
    found: set[str] = set()
    left: list[object] = [dependant]
    while left:
        each = left.pop()
        call: object = getattr(each, "call", None)
        if isinstance(call, SecurityBase):
            found.update(_read_by(call))
        left.extend(cast("list[object]", getattr(each, "dependencies", [])))
    return tuple(sorted(found))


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
