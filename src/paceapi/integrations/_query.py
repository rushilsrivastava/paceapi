"""Which of a request's query parameters a FastAPI route reads.

FastAPI hands an endpoint and its dependencies the query parameters they
declare, and nothing else of the query. A parameter that none of them
declares cannot change what the endpoint makes, so a response is not kept
again for each value of it: `?utm_source=mail` on a route that declares no
such parameter asks for the response that is kept already.

That holds while nothing takes the request itself. An endpoint or a
dependency that does may read any of the query, and then the whole query
tells one response from another, as it does for a route that is not
FastAPI's. So it does wherever a route is not recorded as this module
expects: leaving a parameter out of the key that the endpoint reads would
send one caller what was made for another's query.

This module needs FastAPI. Nothing in paceapi imports it until a request
has matched a route of FastAPI's.
"""

from collections.abc import Callable, Mapping
from typing import cast, get_args

from fastapi.dependencies.utils import get_dependant
from fastapi.openapi.models import APIKey, APIKeyIn
from fastapi.security.base import SecurityBase
from pydantic import BaseModel

# What FastAPI records of an endpoint or a dependency, under the names it records it.
_RECORDED = (
    "call",
    "name",
    "request_param_name",
    "http_connection_param_name",
    "query_params",
    "dependencies",
)


def query_read(dependant: object, provider: object, added: frozenset[str]) -> frozenset[str] | None:
    """The query parameters that a route's endpoint and its dependencies read.

    Args:
        dependant: What FastAPI made of the route's dependencies: its own,
            its routers' and the app's, and whatever those depend on.
        provider: What holds the route's `dependency_overrides`, which is
            the app, or `None`. What an app put in a dependency's place
            is what runs, and what is read. The endpoint is not a
            dependency: FastAPI calls it whatever was put in its place.
        added: The names of the parameters that the wrapper of the
            endpoint added to what the endpoint takes: the request, where
            the endpoint asks for none, and the caller key its cache was
            given. What those read is not the endpoint's to read. A
            parameter of the app's own under one of these names is none
            of them: the wrapper added no parameter of that name.

    Returns:
        The parameters' names, as a request gives them. `None` where any
        of the query may be read: the endpoint or a dependency takes the
        request or the connection, a security scheme is of a class that
        is not FastAPI's, a parameter is a model or is read under names
        that cannot be told here, or the route is not recorded as the
        FastAPI and the Pydantic this was written for record it.
    """
    put: object = getattr(provider, "dependency_overrides", None)
    overrides: Mapping[object, object] = (
        cast("Mapping[object, object]", put) if isinstance(put, Mapping) else {}
    )
    names: set[str] = set()
    # Each with the names the wrapper may have added it under: the endpoint's own
    # parameters and dependencies have them, and nothing further down has.
    left: list[tuple[object, frozenset[str]]] = [(dependant, added)]
    while left:
        each, mine = left.pop()
        if not all(hasattr(each, name) for name in _RECORDED):
            return None
        call: object = getattr(each, "call", None)
        if each is not dependant:
            if _own(each, call, mine):
                continue
            if overrides and call in overrides:
                call = overrides[call]
                if not isinstance(call, SecurityBase):
                    # With the route's path, a parameter that is in it is not taken for the query's.
                    path: object = getattr(each, "path", None)
                    each = get_dependant(
                        path=path if isinstance(path, str) else "",
                        call=cast("Callable[..., object]", call),
                    )
        if isinstance(call, SecurityBase):
            if not str(type(call).__module__).startswith("fastapi."):
                return None
            names.update(_in_query(call))
            continue
        read = _read_by(each, mine if each is dependant else frozenset())
        if read is None:
            return None
        names.update(read)
        below = mine if each is dependant else frozenset[str]()
        left.extend(
            (under, below) for under in cast("list[object]", getattr(each, "dependencies", []))
        )
    return frozenset(names)


def _own(each: object, call: object, added: frozenset[str]) -> bool:
    """Whether a dependency is one the wrapper asked for, or a limit that hands nothing on.

    The caller key a cache was given is a parameter the wrapper added,
    with a check before it where it takes a request, and a limit is an
    object of paceapi's. Each may take the request, and what it reads is
    not what the endpoint makes: who a caller is tells responses apart by
    itself, and a check or a limit refuses or lets through.

    That is so of an object of paceapi's only while nothing is handed what
    it returns, as nothing is of one listed in `dependencies=[...]`. A key
    that an endpoint or a dependency takes as a parameter reaches what the
    endpoint makes, and is read as any dependency of the app's own is.
    """
    name: object = getattr(each, "name", None)
    if name in added:
        return True
    return name is None and str(type(call).__module__).startswith("paceapi.")


def _in_query(scheme: SecurityBase) -> tuple[str, ...]:
    """The query parameter one of FastAPI's schemes reads: only a key that is in the query."""
    model: object = getattr(scheme, "model", None)
    return (model.name,) if isinstance(model, APIKey) and model.in_ == APIKeyIn.query else ()


def _read_by(each: object, added: frozenset[str]) -> set[str] | None:
    """The query parameters one endpoint or dependency declares, or `None` for any of them."""
    taken = (
        getattr(each, "request_param_name", None),
        getattr(each, "http_connection_param_name", None),
    )
    # The request the wrapper of an endpoint asks for is not the endpoint's to read.
    if any(name is not None and name not in added for name in taken):
        return None
    names: set[str] = set()
    for field in cast("list[object]", getattr(each, "query_params", [])):
        info: object = getattr(field, "field_info", None)
        name: object = getattr(field, "alias", None)
        if not (isinstance(name, str) and hasattr(info, "annotation")):
            # Not as it is recorded with Pydantic 2: Pydantic 1 records no type here.
            return None
        if _holds_model(getattr(info, "annotation", None)):
            # A model may allow parameters it does not name, or read them before it checks.
            return None
        also: object = getattr(info, "validation_alias", None)
        if also is not None and not isinstance(also, str):
            return None
        names.add(name)
        if also is not None:
            names.add(also)
    return names


def _holds_model(annotation: object) -> bool:
    """Whether a parameter's type is a model, or has one in it, as `Filters | None` has."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return True
    return any(_holds_model(each) for each in get_args(annotation))
