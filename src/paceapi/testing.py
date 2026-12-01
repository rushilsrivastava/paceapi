"""Helpers for testing code that uses paceapi."""

from typing import final


@final
class FrozenClock:
    """A clock that stands still until it is moved.

    Pass it to a limiter to make time-dependent behaviour deterministic:

    ```python
    clock = FrozenClock()
    limiter = Limiter(clock=clock)
    ...
    clock.advance(60)  # a minute later, as far as the limiter can tell
    ```

    Args:
        start: The time the clock shows at first, in seconds.
    """

    def __init__(self, start: float = 0.0) -> None:
        self._now = start

    def now(self) -> float:
        """Return the time the clock currently shows, in seconds."""
        return self._now

    def advance(self, seconds: float) -> None:
        """Move the clock forward.

        Args:
            seconds: How far to move it. Must not be negative.

        Raises:
            ValueError: If `seconds` is negative.
        """
        if seconds < 0:
            msg = f"A FrozenClock cannot go backwards; advance() was given {seconds!r}."
            raise ValueError(msg)
        self._now += seconds
