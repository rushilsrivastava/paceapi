"""Reading a function's signature to see how it means to be called."""

import inspect
from collections.abc import Callable
from types import UnionType
from typing import Annotated, Any, Union, cast, get_args, get_origin

from starlette.requests import HTTPConnection


def takes_one_connection(key: Callable[..., object]) -> bool:
    """Whether a callable can be called with a connection and nothing more.

    A function written for FastAPI to fill in, with a parameter such as
    `user: User = Depends(current_user)` or `x_tenant: str = Header()`,
    cannot: called with the connection alone it would see the marker, not
    the value.
    """
    # A dependency that yields is FastAPI's to run and to clean up after.
    if inspect.isasyncgenfunction(key) or inspect.isgeneratorfunction(key):
        return False
    try:
        signature = evaluated(key)
    except (TypeError, ValueError):
        return False
    parameters = list(signature.parameters.values())
    if not parameters or any(_is_injected(parameter) for parameter in parameters):
        return False
    first, *rest = parameters
    by_name_only = (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.VAR_KEYWORD)
    if first.kind in by_name_only or any(_is_required(parameter) for parameter in rest):
        return False
    return _may_be_a_connection(first.annotation)


def evaluated(function: Callable[..., object]) -> inspect.Signature:
    """A function's signature, with its annotations as objects where they can be read.

    Under `from __future__ import annotations` they are text, to be read
    against the module they were written in. One that cannot be read
    stays as text and says nothing either way, and the others are read
    all the same.

    Raises:
        TypeError: If it is not something that can be called.
        ValueError: If it has no signature to read.
    """
    try:
        return inspect.signature(function, eval_str=True)
    except Exception:  # noqa: BLE001 - an annotation is code, and can fail as any code can
        signature = inspect.signature(function)
    # One of them could not be read: most often a name that exists only for the type
    # checker. Each of the others is still read, where it was written.
    names: dict[str, object] = getattr(inspect.unwrap(function), "__globals__", {})
    return signature.replace(
        parameters=[
            each.replace(annotation=_read(each.annotation, names))
            for each in signature.parameters.values()
        ],
        return_annotation=_read(signature.return_annotation, names),
    )


def _read(annotation: object, names: dict[str, object]) -> object:
    """One annotation as an object, or as it was if it cannot be read."""
    if not isinstance(annotation, str):
        return annotation
    try:
        return cast("object", eval(annotation, names))  # noqa: S307 - the module's own text
    except Exception:  # noqa: BLE001 - as above
        return annotation


def _is_injected(parameter: inspect.Parameter) -> bool:
    """Whether FastAPI is meant to fill a parameter in: `= Depends(...)`, `Header()` and so on."""
    annotation: object = parameter.annotation
    notes = get_args(annotation)[1:] if get_origin(annotation) is Annotated else ()
    marks: tuple[object, ...] = (parameter.default, *notes)
    return any(type(mark).__module__.partition(".")[0] == "fastapi" for mark in marks)


def _is_required(parameter: inspect.Parameter) -> bool:
    variadic = (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    return parameter.default is inspect.Parameter.empty and parameter.kind not in variadic


def _may_be_a_connection(annotation: object) -> bool:
    """Whether a parameter typed like this could be handed the connection."""
    if annotation is inspect.Parameter.empty or annotation is object or annotation is Any:
        return True
    if isinstance(annotation, str):  # it could not be read
        return True
    origin: object = get_origin(annotation)
    if origin is Annotated:
        return _may_be_a_connection(get_args(annotation)[0])
    if origin is Union or origin is UnionType:
        return any(_may_be_a_connection(member) for member in get_args(annotation))
    return isinstance(annotation, type) and issubclass(annotation, HTTPConnection)
