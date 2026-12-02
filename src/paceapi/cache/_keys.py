"""Cache keys made from a function's arguments.

A value is written as its kind, the length of what follows, and then the
value. Whatever a value holds is written the same way inside it. Two values
therefore share a key only if they are of one kind and equal all the way
down: `1`, `1.0`, `True` and `"1"` are four keys. Nothing is written by its
`repr()` or `str()` unless that is all the value is, so an object such as a
database session is refused instead of being keyed by its address.
"""

import dataclasses
import datetime as dt
import enum
import inspect
import uuid
from collections.abc import Callable, Iterable, Mapping
from decimal import Decimal
from typing import Any, Final, NamedTuple, cast

_MICROSECOND: Final = dt.timedelta(microseconds=1)


def _microseconds(length: dt.timedelta) -> str:
    """A length of time as a whole number of microseconds, which is all it is made of."""
    return str(length // _MICROSECOND)


class _Plain(NamedTuple):
    """One kind of value that is written as it stands: what it is, its tag, how it is written."""

    kind: type
    tag: str
    write: Callable[[Any], str]


# The order matters where one is a kind of another: a bool is an int, and a datetime
# is a date.
_PLAIN: Final = (
    _Plain(bool, "b", int.__repr__),
    _Plain(int, "i", int.__repr__),
    _Plain(str, "s", str.__str__),
    _Plain(bytes, "y", bytes.hex),
    _Plain(uuid.UUID, "u", uuid.UUID.__str__),
    _Plain(dt.datetime, "T", dt.datetime.isoformat),
    _Plain(dt.date, "D", dt.date.isoformat),
    _Plain(dt.time, "t", dt.time.isoformat),
    _Plain(dt.timedelta, "x", _microseconds),
)

_HOW = (
    "Say what the key is made from with key=: the names of the arguments that count, "
    "or a function of them."
)


def encoded(value: object, *, what: str) -> str:
    """Write a value as part of a key.

    Args:
        value: The value.
        what: What it is, for the message if it is refused, such as
            `"the argument 'db'"`.

    Raises:
        TypeError: If the value, or something it holds, is of a kind that
            cannot be part of a key. The message names the kind and never
            shows the value.
    """
    kind, body = _plain(value, what) or _made_of(value, what)
    return f"{kind}{len(body)}-{body}"


def arguments(
    signature: inspect.Signature, args: tuple[object, ...], kwargs: Mapping[str, object]
) -> dict[str, object]:
    """Lay out a call's arguments by name, with defaults filled in.

    Raises:
        TypeError: If the function could not be called with them.
    """
    bound = signature.bind(*args, **kwargs)
    bound.apply_defaults()
    return dict(bound.arguments)


def _plain(value: object, what: str) -> tuple[str, str] | None:
    """A value that holds nothing else, as its kind and its text, or `None` if it is not one."""
    if value is None:
        return "n", ""
    if isinstance(value, enum.Enum):
        # Before anything else: a member of an IntEnum is an int as well. By its class
        # and its value, since a combination of flags can have a value and no name.
        home = encoded(f"{type(value).__module__}.{type(value).__qualname__}", what=what)
        return "e", home + encoded(value.value, what=what)
    if isinstance(value, (float, Decimal)):
        if value.is_nan() if isinstance(value, Decimal) else value != value:  # noqa: PLR0124
            msg = (
                f"{what} holds a {type(value).__name__} that is not a number, which is equal "
                f"to nothing, itself included, and so could never be found again. {_HOW}"
            )
            raise TypeError(msg)
        # Zero and minus zero are equal, and are written alike.
        return ("f", repr(value + 0.0)) if isinstance(value, float) else ("d", str(value))
    for plain in _PLAIN:
        if isinstance(value, plain.kind):
            return plain.tag, plain.write(value)
    return None


def _made_of(value: object, what: str) -> tuple[str, str]:
    """A value that holds others, as its kind and what it holds."""
    if isinstance(value, tuple):
        return "(", _each(cast("tuple[object, ...]", value), what)
    if isinstance(value, list):
        return "[", _each(cast("list[object]", value), what)
    if isinstance(value, (set, frozenset)):
        # In the order of what was written, since a set has none of its own.
        members = cast("frozenset[object]", value)
        return "{", "".join(sorted(encoded(member, what=what) for member in members))
    if isinstance(value, dict):
        pairs = cast("dict[object, object]", value).items()
        return "<", "".join(
            sorted(encoded(name, what=what) + encoded(held, what=what) for name, held in pairs)
        )
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        home = type(value)
        fields = {field.name: getattr(value, field.name) for field in dataclasses.fields(value)}
        named = encoded(f"{home.__module__}.{home.__qualname__}", what=what)
        return "@", named + encoded(fields, what=what)
    msg = f"{what} holds a {type(value).__name__}, which cannot be part of a cache key. {_HOW}"
    raise TypeError(msg)


def _each(values: Iterable[object], what: str) -> str:
    return "".join(encoded(value, what=what) for value in values)
