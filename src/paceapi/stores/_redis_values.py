"""How bucket state is written to Redis, and read back.

A stored value is `p1 <expires_at> <state numbers…>`. The step script in
`_redis_scripts` writes the same format.
"""

import math
from typing import Final

from paceapi.stores.limiting import BucketState

FORMAT: Final = "p1"
"""What every stored value starts with."""

OWN_CLOCK_GRACE: Final = 60_000
"""Extra milliseconds a key is kept when the caller brings its own clock.

A key's time to live runs on the server's clock. When the time comes from the
server too, the two agree and a key lives exactly as long as its state. A
caller with a clock of its own, such as a test that holds time still, can take
longer in real time than the state lasts on its clock. The expiry stored in
the value is what decides, so the key only has to outlive it comfortably.
"""

LONGEST_LIFE: Final = 100 * 366 * 24 * 3600 * 1000
"""The longest a key is kept, in milliseconds: a hundred years.

Redis refuses a lifetime it cannot count, and a forced cost or a period that
is large enough asks for one. A refused write is a failure of the store, which
lets requests through, so the lifetime is capped instead. The step script
has the same number.
"""


def change(
    digest: str, state: BucketState, moment: float, keep: float, grace: int
) -> tuple[str, str, str]:
    """The three arguments the write script takes for one key."""
    if keep <= 0:
        return digest, "", "0"
    numbers = (moment + keep, *state)
    value = " ".join((FORMAT, *(f"{number:.17g}" for number in numbers)))
    return digest, value, str(min(max(1, math.ceil(keep * 1000)) + grace, LONGEST_LIFE))


def decode(stored: object, moment: float) -> BucketState | None:
    """Read a stored value: when its state stops meaning anything, then the state.

    The expiry travels with the state because the caller's clock decides when
    state is stale, and in a test that clock is not the server's. A value that
    paceapi did not write reads as nothing.
    """
    if stored is None:
        return None
    try:
        marker, *parts = text(stored).split()
        expires_at, *numbers = (float(part) for part in parts)
    except ValueError:
        return None
    if marker != FORMAT or moment >= expires_at:
        return None
    return tuple(numbers)


def seconds(whole: object, micros: object) -> float:
    """The server's clock, from the two whole numbers its TIME command gives."""
    return float(text(whole)) + float(text(micros)) / 1_000_000


def text(value: object) -> str:
    """A reply as text, whether or not the client was set up to decode replies."""
    return value.decode() if isinstance(value, bytes) else str(value)


def seconds_of(what: str, value: object) -> float:
    """Check a length of time: a number of seconds, more than zero and not for ever.

    Raises:
        TypeError: If it is not a number.
        ValueError: If it is zero or less, or not finite.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        msg = f"{what} must be a number of seconds; got {value!r}."
        raise TypeError(msg)
    if not (value > 0 and math.isfinite(value)):
        msg = f"{what} must be more than zero and finite; got {value!r}."
        raise ValueError(msg)
    return float(value)
