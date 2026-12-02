"""How late the event loop is running."""

import asyncio
from typing import final


@final
class Lag:
    """Measures how late a timer runs, which is how long the loop was held up.

    A timer is set again each time it runs, for as long as anyone is
    asking. When nobody has asked for a while it is not set again, and the
    next ask starts it: nothing has to be started or stopped with the app,
    and no timer is left running for an app that nobody calls.

    Args:
        every: How many seconds between two measurements.
        idle_after: How many seconds without an ask before measuring stops.
    """

    def __init__(self, *, every: float = 0.1, idle_after: float = 1.0) -> None:
        self._every = every
        self._idle_after = idle_after
        self._loop: asyncio.AbstractEventLoop | None = None
        self._late = 0.0
        self._due = 0.0
        self._asked = 0.0
        self.ticks = 0

    def read(self) -> float:
        """How many seconds late the loop is running, as far as is known.

        Where no loop is running there is none to be late, and it is nothing.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return 0.0
        now = loop.time()
        self._asked = now
        if self._loop is not loop:
            # Not measuring, or measuring a loop that is gone: start with this one.
            self._loop, self._late = loop, 0.0
            self._set(loop, now)
            return 0.0
        # A timer that is overdue at this moment is lag already, before it has run.
        return max(self._late, now - self._due)

    def _set(self, loop: asyncio.AbstractEventLoop, now: float) -> None:
        self._due = now + self._every
        loop.call_at(self._due, self._tick, loop)

    def _tick(self, loop: asyncio.AbstractEventLoop) -> None:
        now = loop.time()
        self.ticks += 1
        if now - self._asked > self._idle_after:
            self._loop = None  # nobody is asking: the next ask starts it again
            return
        self._late = max(0.0, now - self._due)
        self._set(loop, now)
