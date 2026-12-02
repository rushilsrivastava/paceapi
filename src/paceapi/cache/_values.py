"""How a cache keeps a value: for how long, written by what, and under what stamp."""

import json
import math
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
class Keeping:
    """How a namespace keeps its values.

    Attributes:
        ttl: How many seconds, when a call does not say, or `None` if a
            call has to.
        serializer: What writes them.
        schema: The namespace's schema number.
    """

    ttl: float | None
    serializer: Serializer
    schema: int

    def codec(self, kind: type[object] | None) -> Codec:
        """Get what writes and reads values declared with a type, or with none."""
        return Codec(self.serializer, kind, self.schema)


def lifetime(ttl: object) -> float:
    """Check a time to live: a number of seconds, more than zero and not for ever.

    The value is typed loosely on purpose: this guards callers the type
    checker never saw.

    Raises:
        TypeError: If it is not a number.
        ValueError: If it is zero or less, or not finite.
    """
    if isinstance(ttl, bool) or not isinstance(ttl, (int, float)):
        msg = f"ttl must be a number of seconds; got {ttl!r}."
        raise TypeError(msg)
    try:
        seconds = float(ttl)
    except OverflowError:  # a whole number too large to be a number of seconds
        seconds = math.inf
    if not (seconds > 0 and math.isfinite(seconds)):
        msg = f"ttl must be more than zero and finite; got {seconds!r}."
        raise ValueError(msg)
    return seconds
