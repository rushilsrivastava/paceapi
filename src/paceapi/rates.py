"""Rates: a limit and the period it applies to."""

import math
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Final, final

from paceapi.errors import InvalidRateError

SECOND: Final[float] = 1.0
"""One second. Periods are measured in seconds."""

MINUTE: Final[float] = 60.0
"""One minute, in seconds."""

HOUR: Final[float] = 3600.0
"""One hour, in seconds."""

DAY: Final[float] = 86400.0
"""One day, in seconds."""

_UNITS: Final = {"second": SECOND, "minute": MINUTE, "hour": HOUR, "day": DAY}

_MOST: Final = 2**63 - 1
"""The largest limit a rate can have: what a signed 64-bit integer holds.

Large enough for a rate that stands for no limit at all, as `sys.maxsize`
is often written for one. Past it a store has nothing to count in: a limit
of a few hundred digits fails inside every store, on every request.
"""
# Each run of optional whitespace belongs to exactly one piece of the pattern.
# Two such runs side by side would make a failed match try every way of
# splitting the spaces between them, which takes time in the square of the length.
_PATTERN: Final = re.compile(
    r"\s*(?P<limit>\d+)(?:\s*/\s*|\s+per\s+)"
    r"(?:(?P<count>\d+(?:\.\d+)?)\s*)?(?P<unit>second|minute|hour|day)s?\s*",
    re.IGNORECASE,
)


@final
@dataclass(frozen=True, slots=True)
class Rate:
    """Allow at most `limit` units of cost every `period` seconds.

    Build the period from the unit constants, for example
    `Rate(100, MINUTE)` or `Rate(10, 30 * SECOND)`.

    Attributes:
        limit: The cost allowed in one period. An integer, at least 1 and
            at most 9,223,372,036,854,775,807.
        period: The length of the period in seconds. Positive and finite.

    Raises:
        InvalidRateError: If the limit or the period is out of range.
    """

    limit: int
    period: float

    def __post_init__(self) -> None:
        if type(self.limit) is not int or not 1 <= self.limit <= _MOST:
            raise InvalidRateError(_not_a_limit(repr(self.limit)))
        try:
            usable = math.isfinite(self.period) and self.period > 0
        except TypeError:  # not a number at all, such as the word "minute"
            usable = False
        if not usable:
            msg = (
                f"A rate's period must be a positive number of seconds, not {self.period!r}. "
                "Use the unit constants, as in Rate(5, MINUTE), or text such as '5/minute'."
            )
            raise InvalidRateError(msg)

    def __str__(self) -> str:
        period = int(self.period) if float(self.period).is_integer() else self.period
        return f"{self.limit}/{period}s"

    @classmethod
    def parse(cls, text: str) -> "Rate":
        """Parse a rate from a string.

        The accepted forms are `"100/minute"`, `"100 per minute"` and, with a
        count before the unit, `"10/30 seconds"`. The units are `second`,
        `minute`, `hour` and `day`, with or without a trailing `s`, and are
        case-insensitive.

        Args:
            text: The rate as a string.

        Returns:
            The parsed rate.

        Raises:
            InvalidRateError: If the text is not in one of the accepted forms.
        """
        return _parse(text)


type RateLike = Rate | str
"""A [`Rate`][paceapi.rates.Rate], or a string [`Rate.parse`][paceapi.rates.Rate.parse] accepts."""


def as_rate(value: RateLike) -> Rate:
    """Return `value` as a [`Rate`][paceapi.rates.Rate], parsing it if it is a string."""
    return value if isinstance(value, Rate) else _parse(value)


@lru_cache(maxsize=1024)
def _parse(text: str) -> Rate:
    match = _PATTERN.fullmatch(text)
    if match is not None:
        digits = match["limit"].lstrip("0")
        if len(digits) > len(str(_MOST)):
            # Said here, of the digits: text of any length is not made a number of first.
            raise InvalidRateError(_not_a_limit(digits))
        limit = int(digits or "0")
        period = _seconds(match["count"] or "1", match["unit"].lower())
        if limit >= 1 and period > 0:
            return Rate(limit, period)
    msg = (
        f"Invalid rate {text!r}. Expected something like '100/minute' or '10/30 seconds'. "
        "The units are second, minute, hour and day."
    )
    raise InvalidRateError(msg)


def _seconds(count: str, unit: str) -> float:
    """How many seconds so many of a unit are, worked out in whole numbers.

    "1.1 hours" is 3960 seconds. As one float times another it is
    3960.0000000000005, and a rate written two ways would be two rates.
    """
    whole, _, part = count.partition(".")
    try:
        return int(whole + part) * int(_UNITS[unit]) / int("1" + "0" * len(part))
    except (OverflowError, ValueError):  # more digits than a number of seconds can have
        return math.inf


def _not_a_limit(given: str) -> str:
    return (
        f"A rate's limit must be a whole number of at least 1 and at most {_MOST:,}, not {given}."
    )
