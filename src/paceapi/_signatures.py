"""Reading a function's signature to see how it means to be called."""

import functools
import importlib
import inspect
from collections.abc import Callable
from types import UnionType
from typing import Annotated, Any, Final, Union, cast, get_args, get_origin

from starlette.requests import HTTPConnection

_CONNECTIONS: Final = frozenset({"HTTPConnection", "Request", "WebSocket"})
"""What Starlette calls a connection and its two kinds."""


def takes_one_connection(key: Callable[..., object]) -> bool:
    """Whether a callable can be called with a connection and nothing more.

    A function written for FastAPI to fill in, with a parameter such as
    `user: User = Depends(current_user)` or `x_tenant: str = Header()`,
    cannot: called with the connection alone it would see the marker, not
    the value.

    A first parameter with no annotation is taken to be the connection, as
    a lambda's is. One whose annotation could not be read is taken to be
    it only where the annotation's text names it: any other text may be
    what FastAPI was to fill in, and a function called with the connection
    in place of that would name every caller by the connection.

    A parameter after it has a default, and an annotation that was read.
    One that was not may hold the `Depends(...)` that FastAPI was to fill
    the parameter in by, and the function would see its default instead.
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
    if first.kind in by_name_only or any(
        _is_required(parameter) or isinstance(_behind(parameter.annotation), str)
        for parameter in rest
    ):
        return False
    return _may_be_a_connection(first.annotation)


def declares_one_connection(key: Callable[..., object]) -> bool:
    """Whether a callable says that it takes a connection and nothing more.

    It has one parameter, with no default, and that parameter's annotation
    was read and is `HTTPConnection` or a class of one, as `Request` is.
    `takes_one_connection` gives the benefit of the doubt to a parameter
    with no annotation, and to one whose annotation could not be read and
    names the connection. This does not: it is for whatever chooses between calling a key with
    the connection and leaving it to FastAPI, where a wrong guess hands a
    key the connection in place of the value it was written to take.

    Raises:
        TypeError: If it is not something that can be called.
        ValueError: If it has no signature to read.
    """
    # A dependency that yields is FastAPI's to run and to clean up after.
    if inspect.isasyncgenfunction(key) or inspect.isgeneratorfunction(key):
        return False
    parameters = list(evaluated(key).parameters.values())
    if len(parameters) != 1 or parameters[0].default is not inspect.Parameter.empty:
        return False
    annotation: object = parameters[0].annotation
    positional = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    return (
        parameters[0].kind in positional
        and isinstance(annotation, type)
        and issubclass(annotation, HTTPConnection)
    )


def unread_annotations(function: Callable[..., object]) -> list[str]:
    """The annotations of a callable's parameters that could not be read, as their text."""
    try:
        parameters = evaluated(function).parameters.values()
    except (TypeError, ValueError):
        return []
    behind = (_behind(each.annotation) for each in parameters)
    return [text for text in behind if isinstance(text, str)]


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
        signature = inspect.signature(function, eval_str=True)
    except Exception:  # noqa: BLE001 - an annotation is code, and can fail as any code can
        # One of them could not be read: most often a name that exists only for the type
        # checker. Each of the others is still read, where it was written.
        signature = unread(function)
    # What is still text is read once more, as below.
    names = _names(function)
    return signature.replace(
        parameters=[
            each.replace(annotation=_read(each.annotation, names))
            for each in signature.parameters.values()
        ],
        return_annotation=_read(signature.return_annotation, names),
    )


def unread(function: Callable[..., object]) -> inspect.Signature:
    """A function's signature, with each annotation that cannot be read left as it is.

    For whatever needs a function's parameters and not what they are
    annotated with. `inspect.signature` alone is not enough for that.

    Since Python 3.14 an annotation is read when it is asked for, and not
    where its function is defined. One that names something only the type
    checker has fails then. Asked for in this way, it comes back as a
    reference to that name instead.
    """
    # Typed loosely: only the newer `inspect.signature` takes `annotation_format`.
    read = cast("Callable[..., inspect.Signature]", inspect.signature)
    try:
        # One line, so that the module that is missing before 3.14 is found missing here.
        return read(
            function, annotation_format=importlib.import_module("annotationlib").Format.FORWARDREF
        )
    except ModuleNotFoundError:  # before 3.14, where what cannot be read is text already
        return read(function)


def _names(function: Callable[..., object]) -> dict[str, object]:
    """The names a callable's annotations are read against: those of the module it is in."""
    inner: object = inspect.unwrap(function)
    while isinstance(inner, functools.partial):  # a function with arguments filled in
        inner = inspect.unwrap(cast("Callable[..., object]", inner.func))
    if not hasattr(inner, "__globals__"):  # an object that is called: its class says how
        # Where it was written, and not where a decorator around it was.
        inner = inspect.unwrap(type(inner).__call__)
    return getattr(inner, "__globals__", {})


def _read(annotation: object, names: dict[str, object]) -> object:
    """One annotation as an object, or as its text if it cannot be read."""
    # Twice: in quotes, where every annotation is text already, one is text twice over.
    for _ in range(2):
        # A reference to a name that was not there, as Python 3.14 leaves it, is that name.
        text: object = getattr(annotation, "__forward_arg__", annotation)
        if not isinstance(text, str):
            break
        try:
            annotation = cast("object", eval(text, names))  # noqa: S307 - the module's own text
        except Exception:  # noqa: BLE001 - as above
            return text
    return annotation


def _is_injected(parameter: inspect.Parameter) -> bool:
    """Whether FastAPI is meant to fill a parameter in: `= Depends(...)`, `Header()` and so on."""
    annotation = _behind(parameter.annotation)
    notes = get_args(annotation)[1:] if get_origin(annotation) is Annotated else ()
    marks: tuple[object, ...] = (parameter.default, *notes)
    # By where its class comes from, and the classes that one is made from: an app may
    # have a `Depends` of its own.
    return any(
        kind.__module__.partition(".")[0] == "fastapi"
        for mark in marks
        for kind in type(mark).__mro__
    )


def _behind(annotation: object) -> object:
    """What a `type` alias stands for, or the annotation itself if it is not one.

    FastAPI looks behind an alias, once, for what it is to fill in. The
    alias's name, as text, if what it stands for cannot be read.
    """
    # By its name: `typing_extensions` has a kind of its own, which FastAPI reads too.
    if type(annotation).__name__ != "TypeAliasType":
        return annotation
    try:
        return cast("object", getattr(annotation, "__value__", None))
    except Exception:  # noqa: BLE001 - what it stands for is code, run when asked for
        return cast("object", getattr(annotation, "__name__", ""))


def _is_required(parameter: inspect.Parameter) -> bool:
    variadic = (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    return parameter.default is inspect.Parameter.empty and parameter.kind not in variadic


def _may_be_a_connection(annotation: object) -> bool:
    """Whether a parameter typed like this could be handed the connection."""
    if annotation is inspect.Parameter.empty or annotation is object or annotation is Any:
        return True
    if isinstance(annotation, str):  # it could not be read
        return names_a_connection(annotation)
    origin: object = get_origin(annotation)
    if origin is Annotated:
        return _may_be_a_connection(get_args(annotation)[0])
    if origin is Union or origin is UnionType:
        return any(_may_be_a_connection(member) for member in get_args(annotation))
    return isinstance(annotation, type) and issubclass(annotation, HTTPConnection)


def names_a_connection(text: str) -> bool:
    """Whether an annotation that could not be read names the connection, by its text.

    `Request`, as a linter has it imported for the type checker alone, and
    `requests.Request | None`. Not a name of the app's own, which may be
    the connection or anything else, and not an expression around one.
    """
    members = [member.strip().rpartition(".")[2] for member in text.split("|")]
    return all(member in _CONNECTIONS or member == "None" for member in members)
