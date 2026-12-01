"""What a cache keeps a value as, and for how long.

Until values are typed, a value is kept as JSON.
"""

import json
import math


def encode(value: object) -> bytes:
    """Write a value as it will be kept.

    Raises:
        TypeError: If JSON cannot write it.
    """
    try:
        return json.dumps(value, allow_nan=False, separators=(",", ":")).encode()
    except (TypeError, ValueError) as error:
        msg = (
            f"{value!r} cannot be kept as JSON, which is how a cache keeps values for now. "
            "Keep text, numbers, true and false, None, and lists and dictionaries of those."
        )
        raise TypeError(msg) from error


def decode(data: bytes) -> object:
    """Read a value back.

    Raises:
        ValueError: If the bytes are not something `encode` wrote.
    """
    return json.loads(data)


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
    if not (ttl > 0 and math.isfinite(ttl)):
        msg = f"ttl must be more than zero and finite; got {ttl!r}."
        raise ValueError(msg)
    return float(ttl)
