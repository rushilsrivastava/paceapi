"""How a cache keeps a value: for how long, written by what, and under what stamp."""

import json
import math
import random
from dataclasses import dataclass
from typing import final

from paceapi.cache.serializers import Serializer


@final
class Codec:
    """One serializer, writing values of one declared type under one schema number.

    What it writes begins with a stamp: a line that names the serializer,
    the type's fingerprint and the schema number. It reads nothing that
    begins with another, so a value kept by other code, for another shape
    or with another meaning is never taken for one of its own.

    Attributes:
        stamp: The line that everything it writes begins with.
    """

    def __init__(self, serializer: Serializer, kind: type[object] | None, schema: int) -> None:
        self._serializer = serializer
        self._kind = kind
        stamp = [serializer.name, serializer.fingerprint(kind), schema]
        self.stamp: bytes = json.dumps(stamp, separators=(",", ":")).encode() + b"\n"

    def pack(self, value: object) -> bytes:
        """Write a value as it will be kept.

        Raises:
            TypeError: If the serializer cannot write it.
        """
        return self.stamp + self._serializer.dumps(value, self._kind)

    def unpack(self, data: bytes) -> object:
        """Read a value back.

        Raises:
            ValueError: If it was kept under another stamp, or the
                serializer cannot read it.
        """
        if not data.startswith(self.stamp):
            msg = "kept under another stamp"
            raise ValueError(msg)
        return self._serializer.loads(data[len(self.stamp) :], self._kind)


@final
@dataclass(frozen=True, slots=True)
class Unwritten:
    """A value a function made, which the serializer would not write.

    What its load comes to, in place of the value as it is kept. Everyone
    who waited for the load is handed this, and so knows that the failure
    is the serializer's and not the function's.

    Attributes:
        error: What the serializer raised.
    """

    error: Exception


@final
@dataclass(frozen=True, slots=True)
class Keeping:
    """How a namespace keeps its values.

    Attributes:
        ttl: How many seconds, when a call does not say, or `None` if a
            call has to.
        serializer: What writes them.
        schema: The namespace's schema number.
        jitter: The fraction of its time to live that a value which had to
            be made may be kept the less for.
        release: The release of the app that the values are kept for, or
            `None` if they are kept for every release.
        client_ttl: How many seconds a client may keep a response, when a
            route does not say, or `None` for as long as it is kept here.
    """

    ttl: float | None
    serializer: Serializer
    schema: int
    jitter: float
    release: str | None
    client_ttl: float | None = None

    def codec(self, kind: type[object] | None) -> Codec:
        """Get what writes and reads values declared with a type, or with none."""
        return Codec(self.serializer, kind, self.schema)

    def spread(self, ttl: float) -> float:
        """A time to live, less a random part of the jitter, so that values made together
        do not all run out together."""  # noqa: D205, D209 - one sentence, and too long for a line
        return ttl * (1 - self.jitter * random.random()) if self.jitter else ttl  # noqa: S311


def seconds(what: str, value: object) -> float:
    """Check a length of time: a number of seconds, more than zero and not for ever.

    The value is typed loosely on purpose: this guards callers the type
    checker never saw.

    Raises:
        TypeError: If it is not a number.
        ValueError: If it is zero or less, or not finite.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        msg = f"{what} must be a number of seconds; got {value!r}."
        raise TypeError(msg)
    try:
        length = float(value)
    except OverflowError:  # a whole number too large to be a number of seconds
        length = math.inf
    if not (length > 0 and math.isfinite(length)):
        msg = f"{what} must be more than zero and finite; got {length!r}."
        raise ValueError(msg)
    return length


def fraction(what: str, value: object) -> float:
    """Check a fraction: a number from 0 up to, and not, 1.

    Raises:
        TypeError: If it is not a number.
        ValueError: If it is less than 0, or 1 or more.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        msg = f"{what} must be a number; got {value!r}."
        raise TypeError(msg)
    if not 0 <= value < 1:
        msg = f"{what} must be at least 0 and less than 1; got {value!r}."
        raise ValueError(msg)
    return float(value)


def for_clients(client_ttl: object) -> float | None:
    """Check how long a client may keep a response: `None`, or seconds from zero up.

    Raises:
        TypeError: If it is neither `None` nor a number.
        ValueError: If it is less than zero, or not finite.
    """
    if client_ttl is None:
        return None
    if isinstance(client_ttl, bool) or not isinstance(client_ttl, (int, float)):
        msg = f"client_ttl must be a number of seconds; got {client_ttl!r}."
        raise TypeError(msg)
    try:
        time = float(client_ttl)
    except OverflowError:  # a whole number too large to be a number of seconds
        time = math.inf
    if not (time >= 0 and math.isfinite(time)):
        msg = f"client_ttl must be zero or more, and finite; got {client_ttl!r}."
        raise ValueError(msg)
    return time


def lifetime(ttl: object) -> float:
    """Check a time to live: a number of seconds, more than zero and not for ever.

    Raises:
        TypeError: If it is not a number.
        ValueError: If it is zero or less, or not finite.
    """
    return seconds("ttl", ttl)
