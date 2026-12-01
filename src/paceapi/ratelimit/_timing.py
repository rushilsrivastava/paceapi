"""A limit on how long a call may take, which a busy event loop cannot use up."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Final, final

TICKS: Final = 32
"""The most ticks a call's time is cut into."""

SHORTEST_TICK: Final = 0.001
"""No tick is shorter than this many seconds.

An event loop may round a timer to the millisecond, or run one that is
shorter at once. A short timeout therefore has fewer ticks, not shorter ones.
"""


@final
class _Ticks:
    """Counts a call's time down in ticks, and ends the call when none is left.

    One timer for the whole time would measure the clock on the wall. When
    something holds the event loop up, such a timer runs out although the
    answer may have been waiting to be read all along, and the call is given
    up on for no fault of the store's.

    Ticks measure the loop as well. Each is a short timer that is only
    started once the one before it has fired, so a tick counts once however
    late it comes. A loop that stood still for a second costs a call one tick
    of its time, and a call is given as many turns of the loop as it has
    ticks before it is given up on.

    The clock still has its say. A call is never given up on before its time
    is up, even on a loop that runs timers early.
    """

    def __init__(self, limit: asyncio.Timeout, seconds: float) -> None:
        self._loop = asyncio.get_running_loop()
        self._limit = limit
        self._left = max(1, min(TICKS, int(seconds / SHORTEST_TICK)))
        self._tick = max(seconds / self._left, SHORTEST_TICK)
        now = self._loop.time()
        self._until = now + seconds
        self._due = now + self._tick
        self._timer = self._loop.call_at(self._due, self._on_tick)

    def _on_tick(self) -> None:
        now = self._loop.time()
        self._left -= 1
        # Half a tick of leeway, so that a timer the loop ran a moment early
        # does not cost a whole tick more.
        if self._left <= 0 and self._until - now < self._tick / 2:
            self._limit.reschedule(now)
            return
        # The next tick keeps to the timetable while the loop keeps up, so a
        # timeout is as long as it says. After a tick that came late, the
        # timetable starts again from now, or the ticks that were missed
        # would all be counted at once.
        self._due += self._tick
        if self._due <= now:
            self._due = now + self._tick
        self._timer = self._loop.call_at(self._due, self._on_tick)

    def stop(self) -> None:
        self._timer.cancel()


def can_time() -> bool:
    """Whether there is anything to time a call with: an asyncio task to give up in."""
    try:
        return asyncio.current_task() is not None
    except RuntimeError:  # no asyncio loop is running
        return False


async def within[T](seconds: float, call: Callable[[], Awaitable[T]]) -> T:
    """Make a call and wait for it, giving up once its time is used up.

    Args:
        seconds: How long the call may take, on a loop that is not held up.
        call: Makes the call. It is cancelled if it is given up on.

    Returns:
        What the call returned.

    Raises:
        TimeoutError: If the call was given up on, or raised one itself.
    """
    limit = asyncio.timeout(None)
    try:
        async with limit:
            ticks = _Ticks(limit, seconds)
            try:
                return await call()
            finally:
                ticks.stop()
    except TimeoutError:
        if not limit.expired():
            raise  # the call's own, which says something else than this one would
        msg = f"The store did not answer in time (store_timeout={seconds:g})."
        raise TimeoutError(msg) from None
