"""What a decorator is told about a function: its entity, its key, and the type it returns.

A call's arguments are laid out by name, and the entity and the key are
worked out from them and from nothing else. Shared by the decorators for
functions and the one for endpoints.
"""

import inspect
import types
import typing
import uuid
from collections.abc import Callable, Mapping, Sequence
from typing import Final, cast

from paceapi._signatures import evaluated, unread
from paceapi.cache._handle import Handle
from paceapi.cache._keys import encoded
from paceapi.cache._values import Codec

type Entity = str | Callable[..., str | int | uuid.UUID | None]
"""Which entity a call is about: the name of an argument, or a function of some."""

type Key = str | Sequence[str] | Callable[..., object]
"""What a call's key is made from: names of arguments, or a function of some."""

_IDS: Final = (str, int, uuid.UUID)
"""What an entity can be."""

_SAY_NOTHING: Final = (inspect.Parameter.empty, object, typing.Any, type(None))
"""Annotations that leave open what an argument is, or say there may be none."""

type Chosen = Callable[[Mapping[str, object]], object]
"""What picks an entity, or a key, out of a call's arguments laid out by name."""


def codec_for(
    handle: Handle, function: Callable[..., object], owner: str, kind: type[object] | None
) -> Codec:
    """What writes and reads a function's values: as the type it returns, or the one given."""
    if kind is not None:
        return handle.how.codec(typed(kind))
    try:
        return handle.how.codec(returned(function, owner))
    except ImportError as error:
        msg = (
            f"{error} {owner}() says what it returns, and its values are kept as that type. "
            "Pass type=object to keep them as plain JSON instead."
        )
        raise ImportError(msg) from None


def one_entity(handle: Handle, entity: object) -> None:
    if handle.entity is not None and entity is not None:
        msg = (
            "This handle already has an entity, so there is nothing for entity= to say. "
            "Decorate with the namespace itself to work the entity out from the arguments."
        )
        raise TypeError(msg)


def async_function(what: str, function: object) -> str:
    """Refuse what is not an async function, and give the function's name for messages."""
    if isinstance(function, (staticmethod, classmethod)):
        kind = type(cast("object", function)).__name__
        msg = (
            f"{what}() goes under @{kind}, on the function itself. Written above it, what "
            f"it is given is the {kind}, which is not a function to call."
        )
        raise TypeError(msg)
    owner = getattr(function, "__qualname__", type(function).__name__).rpartition(".")[2]
    if not inspect.iscoroutinefunction(function):
        msg = f"{what}() is for async functions, and {owner} is not one."
        raise TypeError(msg)
    return owner


def chosen(what: str, given: object, signature: inspect.Signature, owner: str) -> Chosen:
    """Make what picks an entity, or a key, out of a call's arguments.

    Raises:
        TypeError: If it names something that is not an argument of the
            function, or names as the entity an argument that could not be one.
    """
    if isinstance(given, str):
        an_argument(what, "names", given, signature, owner)
        if what == "entity":
            _an_id(given, signature.parameters[given].annotation)
        return lambda arguments: arguments[given]
    expected = {
        "entity": "the name of an argument or a function of arguments",
        "key": "names of arguments or a function of arguments",
    }
    if callable(given):
        return _calling(what, given, signature, owner, expected[what])
    msg = f"{what} must be {expected[what]} of {owner}(); got a {type(given).__name__}."
    raise TypeError(msg)


def read_by(entity: Entity | None) -> tuple[str, ...]:
    """The arguments an entity is worked out from, by name: none where there is no entity.

    For an entity that [`chosen`][paceapi.cache._declared.chosen] has taken.
    """
    if entity is None:
        return ()
    return (entity,) if isinstance(entity, str) else tuple(unread(entity).parameters)


def _an_id(name: str, annotation: object) -> None:
    """Refuse an argument named as the entity whose type could not be an entity's.

    An entity is text, a whole number or a UUID. An argument annotated as
    something else, a user's whole record for one, was taken when
    decorating and failed on the first call instead. One that says
    nothing of its type, or says it in a way that cannot be read here, is
    taken at its word, and so is a type pydantic validates into another.

    Raises:
        TypeError: If it is annotated as a class that is none of these.
    """
    for kind in _classes(annotation):
        if not issubclass(kind, _IDS):
            msg = (
                f"entity names {name!r}, which is a {kind.__name__}: an entity is text, a whole "
                "number or a UUID. Say which part of it that is with a function, such as "
                f"entity=lambda {name}: {name}.id."
            )
            raise TypeError(msg)


def _validated_into_another(kind: object) -> bool:
    """Whether a class is one pydantic validates into a value of some other type.

    `EmailStr` is one: what an endpoint is given for it is plain text.
    Such a class says how it is validated and is not a model, whose
    values are its own. What it is validated into cannot be told from
    here, and is checked when the entity is used.
    """
    return hasattr(kind, "__get_pydantic_core_schema__") and not hasattr(kind, "model_fields")


def _classes(annotation: object) -> list[type]:
    """The classes an annotation says a value may be, as far as it says."""
    origin: object = typing.get_origin(annotation)
    if origin is typing.Annotated:
        return _classes(typing.get_args(annotation)[0])
    if isinstance(annotation, types.UnionType) or origin is typing.Union:
        return [kind for member in typing.get_args(annotation) for kind in _classes(member)]
    kind = origin or annotation
    if _validated_into_another(kind):
        return []
    return [kind] if isinstance(kind, type) and kind not in _SAY_NOTHING else []


def _calling(
    what: str,
    given: Callable[..., object],
    signature: inspect.Signature,
    owner: str,
    expected: str,
) -> Chosen:
    """Make what calls a function of a call's arguments, having checked that it can.

    Each of these was taken when decorating and failed on the first call
    instead, which is a 500 for whoever made it. A class is a function of
    arguments like any other: a dataclass makes a key of its fields.
    """
    name: str = getattr(given, "__name__", type(given).__name__)
    call: object = getattr(given, "__call__", None)  # noqa: B004 - the method itself is wanted
    if inspect.iscoroutinefunction(given) or inspect.iscoroutinefunction(call):
        msg = (
            f"{what} cannot be an async function: {name}() would have to be waited for while "
            "a key is being worked out. Give one that is not async."
        )
        raise TypeError(msg)
    try:
        parameters = unread(given).parameters
    except ValueError:
        # A class that is not written in Python, `str` for one, has no signature to read.
        msg = (
            f"{what} must be {expected} of {owner}(); {name} does not say which arguments "
            "it takes. Give a function that takes the arguments it needs by name."
        )
        raise TypeError(msg) from None
    for parameter in parameters.values():
        if parameter.kind is inspect.Parameter.POSITIONAL_ONLY:
            msg = (
                f"{what} is called with arguments by name, and {name}() takes "
                f"{parameter.name!r} by position only."
            )
            raise TypeError(msg)
        an_argument(what, "takes", parameter.name, signature, owner)
    wanted = tuple(parameters)
    return lambda arguments: given(**{each: arguments[each] for each in wanted})


def an_argument(what: str, how: str, name: str, signature: inspect.Signature, owner: str) -> None:
    if name not in signature.parameters:
        msg = f"{what} {how} {name!r}, which is not an argument of {owner}()."
        raise TypeError(msg)


def keyed(
    key: Key | None, signature: inspect.Signature, owner: str
) -> Callable[[Mapping[str, object]], str]:
    """Make what writes a call's key from its arguments.

    Every argument counts unless `key` chooses. Each is written under its
    name, so a refusal can say which one it was.
    """
    if key is None or isinstance(key, str) or not callable(key):
        names = None if key is None else (key,) if isinstance(key, str) else names_of(key, owner)
        for name in names or ():
            an_argument("key", "names", name, signature, owner)

        def by_name(given: Mapping[str, object]) -> str:
            chosen = given if names is None else {name: given[name] for name in names}
            return "".join(
                encoded(name, what="a name")
                + encoded(value, what=f"the argument {name!r} of {owner}()")
                for name, value in sorted(chosen.items())
            )

        return by_name
    made = chosen("key", key, signature, owner)

    def by_function(given: Mapping[str, object]) -> str:
        return encoded(made(given), what=f"what key= made for {owner}()")

    return by_function


def names_of(key: object, owner: str) -> tuple[str, ...]:
    """The names a key was given as, if that is what it was given as."""
    what = type(key).__name__
    if isinstance(key, Sequence):
        names = cast("Sequence[object]", key)
        if all(isinstance(name, str) for name in names):
            return tuple(cast("Sequence[str]", names))
    msg = f"key must be names of arguments or a function of arguments of {owner}(); got a {what}."
    raise TypeError(msg)


def returned(function: Callable[..., object], owner: str) -> type[object] | None:
    """The type a function says it returns, or `None` if it does not say.

    Raises:
        TypeError: If it says so in a way that cannot be worked out here.
    """
    said: object = evaluated(function).return_annotation
    if isinstance(said, str):
        # An annotation is code, and can fail in any way code can: most often a name
        # that exists only for a type checker.
        msg = f"what {owner}() returns cannot be worked out ({said!r}). Say it with type=."
        raise TypeError(msg)
    if said is inspect.Signature.empty:
        return None
    return typed(type(None) if said is None else said)


def typed(kind: object) -> type[object] | None:
    """A declared type, or `None` for one that says nothing: none at all, `object` or `Any`."""
    return None if kind is None or kind is object or kind is typing.Any else cast("type", kind)
