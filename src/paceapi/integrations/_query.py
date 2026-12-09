"""Which of a request's query parameters a FastAPI route declares.

FastAPI hands an endpoint and its dependencies the query parameters they
declare, one by one or as the fields of a model. Those tell one response
of a route from another, and a parameter that none of them declares does
not, so a response is not kept again for each value of it:
`?utm_source=mail` on a route that declares no such parameter asks for
the response that is kept already.

An endpoint or a dependency may take the request as well, to reach what
an app keeps or to read a header. That changes nothing here: what the
route declares is still what tells its responses apart, and a parameter
that is read off the request and declared nowhere is in no key.

Where what a route declares cannot be told, because it is not recorded as
this module expects, the whole query tells one response from another, as
it does for a route that is not FastAPI's.

This module needs FastAPI. Nothing in paceapi imports it until a request
has matched a route of FastAPI's.
"""

from collections.abc import Callable, Mapping
from typing import cast, get_args

from fastapi.dependencies.utils import get_dependant
from fastapi.openapi.models import APIKey, APIKeyIn
from pydantic import BaseModel

from paceapi.integrations._security import scheme_of

# What FastAPI records of an endpoint or a dependency, under the names it records it.
_RECORDED = ("call", "name", "query_params", "dependencies")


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
            endpoint added to what the endpoint takes, the caller key its
            cache was given among them. What that key declares is not
            the endpoint's to read. A parameter of the app's own under
            one of these names is none of them: the wrapper added no
            parameter of that name.

    Returns:
        The parameters' names, as a request gives them. `None` where
        they cannot be told: a parameter is a model that may read more
        than its fields name, or is read under names that cannot be
        told here, or the route is not recorded as the FastAPI and the
        Pydantic this was written for record it.
    """
    put: object = getattr(provider, "dependency_overrides", None)
    overrides: Mapping[object, object] = (
        cast("Mapping[object, object]", put) if isinstance(put, Mapping) else {}
    )
    names: set[str] = set()
    nothing = frozenset[str]()
    # Each with the names the wrapper may have added it under: the endpoint's own
    # dependencies have them, and nothing further down has.
    left: list[tuple[object, frozenset[str]]] = [(dependant, nothing)]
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
                # With the route's path, a parameter that is in it is not taken for the query's.
                path: object = getattr(each, "path", None)
                each = get_dependant(
                    path=path if isinstance(path, str) else "",
                    call=cast("Callable[..., object]", call),
                )
        names.update(_in_query(call))
        read = _read_by(each)
        if read is None:
            return None
        names.update(read)
        below = added if each is dependant else nothing
        left.extend(
            (under, below) for under in cast("list[object]", getattr(each, "dependencies", []))
        )
    return frozenset(names)


def _own(each: object, call: object, added: frozenset[str]) -> bool:
    """Whether a dependency is one the wrapper asked for, or a limit that hands nothing on.

    The caller key a cache was given is a parameter the wrapper added,
    with a check before it where it takes a request, and a limit is an
    object of paceapi's. Each may declare a query parameter, as a key in
    the query is one, and what it reads is not what the endpoint makes:
    who a caller is tells responses apart by itself, and a check or a
    limit refuses or lets through.

    That is so of an object of paceapi's only while nothing is handed what
    it returns, as nothing is of one listed in `dependencies=[...]`. A key
    that an endpoint or a dependency takes as a parameter reaches what the
    endpoint makes, and is read as any dependency of the app's own is.
    """
    name: object = getattr(each, "name", None)
    if name in added:
        return True
    return name is None and str(type(call).__module__).startswith("paceapi.")


def _in_query(call: object) -> tuple[str, ...]:
    """The query parameter a dependency reads as a security scheme: a key that is in the query.

    FastAPI's `APIKeyQuery` declares no parameter. It reads the one its
    model names off the request, and so does a class made from it,
    wrapped or not.
    """
    model: object = getattr(scheme_of(call), "model", None)
    return (model.name,) if isinstance(model, APIKey) and model.in_ == APIKeyIn.query else ()


def _read_by(each: object) -> set[str] | None:
    """The query parameters one endpoint or dependency declares, or `None` for unknown."""
    names: set[str] = set()
    for field in cast("list[object]", getattr(each, "query_params", [])):
        info: object = getattr(field, "field_info", None)
        name: object = getattr(field, "alias", None)
        if not (isinstance(name, str) and hasattr(info, "annotation")):
            # Not as it is recorded with Pydantic 2: Pydantic 1 records no type here.
            return None
        annotation: object = getattr(info, "annotation", None)
        model = _model(annotation)
        if model is None and _holds_model(annotation):
            # A model among other types, as `Filters | None` is: whether it is read as a
            # model is for the FastAPI that reads it.
            return None
        if model is not None and getattr(info, "metadata", None):
            # A validator beside `Query()` is handed the whole query before the model is.
            return None
        named = set[str]() if model is None else _named_by(model)
        also: object = getattr(info, "validation_alias", None)
        if named is None or (also is not None and not isinstance(also, str)):
            return None
        names.update(named, {name}, () if also is None else {also})
    return names


def _named_by(model: type[BaseModel]) -> set[str] | None:
    """The query parameters a model's fields name, or `None` where it may read others.

    FastAPI hands a model every parameter of the query, and the model
    takes the ones its fields name: under a field's name, its alias or
    the alias it is checked under, whichever the model's settings and the
    FastAPI in use make it. A model that allows or forbids what it does
    not name is changed by any parameter, and so may one that is not
    plain, as `_plain` has it.
    """
    if model.model_config.get("extra") not in (None, "ignore") or not _plain(model):
        return None
    names: set[str] = set()
    for name, info in model.model_fields.items():
        also = info.validation_alias
        if also is not None and not isinstance(also, str):
            return None
        names.update({name}, () if info.alias is None else {info.alias})
        names.update(() if also is None else {also})
    return names


# What Pydantic puts around a model that is still handed its fields and nothing else: the
# types its fields refer to more than once, and a validator that runs once it is made.
_AROUND = ("definitions", "function-after")


def _plain(model: type[BaseModel]) -> bool:
    """Whether a model is made of its fields' values and no code of its own sees the rest.

    Told by the core schema Pydantic built for the model, which is where
    everything that runs before or around the check of its fields shows:
    a model validator in either mode, one of Pydantic 1's, an `__init__`
    or a core schema of its own, and a `RootModel`, which is not made of
    fields. Only the plain shape counts, so a way to see the rest that
    this does not know of is not taken for plain.

    A model that is not built yet, as one that names a type from further
    down its module is not, records neither its schema nor its aliases,
    and is not plain until it is.
    """
    if not model.__pydantic_complete__:
        return False
    made = cast("Mapping[str, object]", model.__pydantic_core_schema__)
    while made.get("type") in _AROUND:
        made = cast("Mapping[str, object]", made["schema"])
    of_fields: object = made.get("schema")
    return (
        made.get("type") == "model"
        and not made.get("custom_init")
        and isinstance(of_fields, Mapping)
        and cast("Mapping[str, object]", of_fields).get("type") == "model-fields"
    )


def _model(annotation: object) -> type[BaseModel] | None:
    """The model a parameter's type is, if it is one and nothing else."""
    return (
        annotation if isinstance(annotation, type) and issubclass(annotation, BaseModel) else None
    )


def _holds_model(annotation: object) -> bool:
    """Whether a parameter's type is a model, or has one in it, as `Filters | None` has."""
    return _model(annotation) is not None or any(
        _holds_model(each) for each in get_args(annotation)
    )
