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

    It takes a loop that runs without pause. One that is stopped between
    two requests, as an adapter that runs the loop a request at a time
    does, comes back to a timer that is overdue, and that cannot be told
    from a loop that was held up.

    Args:
        every: How many seconds between two measurements.
        idle_after: How many seconds without an ask before measuring stops.
    """

    def __init__(self, *, every: float = 0.1, idle_after: float = 1.0) -> None:
        self._every = every
        self._idle_after = idle_after
        self._loop: asyncio.AbstractEventLoop | None = None
        # What marks the timers that are in use. One loop is measured at a time.
        self._chain: object | None = None
        self._late = 0.0
        self._due = 0.0
        self._asked = 0.0
        self.ticks = 0

    def read(self) -> float:
        """How many seconds late the loop is running, as far as is known.

        Read where no loop is running, from a thread that gathers numbers
        for a metric, it is what the loop being measured would say, and
        does not count as anyone asking. Where none is being measured, or
        the one that was has stopped, there is none to be late, and it is
        nothing.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            measured = self._loop
            if measured is None or not measured.is_running():
                # A loop that has stopped runs no timer again: what is overdue on it
                # would read as later and later, for as long as the process lives.
                return 0.0
            return max(self._late, measured.time() - self._due)
        now = loop.time()
        self._asked = now
        if self._loop is not loop:
            # Not measuring, or measuring another loop: start with this one. Whatever
            # timer is still set on the other finds it is no longer the one in use.
            self._late, self._chain = 0.0, object()
            self._set(loop, now, self._chain)
            # Said last: a thread that reads meanwhile must not find this loop beside
            # the time a timer was due on the one before it.
            self._loop = loop
            return 0.0
        # A timer that is overdue at this moment is lag already, before it has run.
        return max(self._late, now - self._due)

    def _set(self, loop: asyncio.AbstractEventLoop, now: float, chain: object) -> None:
        self._due = now + self._every
        loop.call_at(self._due, self._tick, loop, chain)

    def _tick(self, loop: asyncio.AbstractEventLoop, chain: object) -> None:
        if chain is not self._chain:
            return  # another loop was asked on since: its timer is the one that counts
        now = loop.time()
        self.ticks += 1
        # Idle is judged by when this was due, not by when it ran. Nobody can ask
        # while the loop is held up, and a long hold is the last thing to take for
        # nobody asking.
        if self._due - self._asked > self._idle_after:
            self._loop = self._chain = None  # the next ask starts it again
            return
        self._late = max(0.0, now - self._due)
        self._set(loop, now, chain)
