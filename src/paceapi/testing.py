"""Test helpers for code that uses paceapi."""

from typing import final


@final
class FrozenClock:
    """A clock that does not move until it is advanced.

    Pass it to a limiter to make time-dependent behavior deterministic:

    ```python
    clock = FrozenClock()
    limiter = Limiter(clock=clock)
    ...
    clock.advance(60)  # a minute later, as far as the limiter can tell
    ```

    Args:
        start: The clock's initial time, in seconds.
    """

    def __init__(self, start: float = 0.0) -> None:
        self._now = start

    def now(self) -> float:
        """Return the clock's current time, in seconds."""
        return self._now

    def advance(self, seconds: float) -> None:
        """Advance the clock.

        Args:
            seconds: The number of seconds to advance by. Must not be negative.

        Raises:
            ValueError: If `seconds` is negative.
        """
        if seconds < 0:
            msg = f"A FrozenClock cannot go backwards; advance() was given {seconds!r}."
            raise ValueError(msg)
        self._now += seconds
