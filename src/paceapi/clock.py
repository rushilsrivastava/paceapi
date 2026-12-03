"""Clocks: the time source a limiter reads."""

from typing import Protocol


class Clock(Protocol):
    """A source of the current time.

    Pass a clock to a limiter to control time yourself, as tests do with
    [`FrozenClock`][paceapi.testing.FrozenClock]. Without one, each store uses its own
    clock, which for a shared store is the same for every process.
    """

    def now(self) -> float:
        """Return the current time in seconds."""
        ...
