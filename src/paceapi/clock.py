"""Clocks: where the limiter gets the time from."""

from typing import Protocol


class Clock(Protocol):
    """Something that knows what time it is.

    Give a limiter a clock to control time yourself, as tests do with
    [`FrozenClock`][paceapi.testing.FrozenClock]. Without one, each store uses its own
    clock, which for a shared store is the same for every process.
    """

    def now(self) -> float:
        """Return the current time in seconds."""
        ...
