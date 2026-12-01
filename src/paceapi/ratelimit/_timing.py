"""A limit on how long a call may take, which a busy event loop cannot use up."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Final, final

TICKS: Final = 32
"""How many ticks a call's time is cut into."""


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
    of its time, and every call is given this many turns of the loop before
    it is given up on.
    """

    def __init__(self, limit: asyncio.Timeout, seconds: float) -> None:
        self._loop = asyncio.get_running_loop()
        self._limit = limit
        self._tick = seconds / TICKS
        self._left = TICKS
        self._timer = self._loop.call_later(self._tick, self._on_tick)

    def _on_tick(self) -> None:
        self._left -= 1
        if self._left:
            self._timer = self._loop.call_later(self._tick, self._on_tick)
        else:
            self._limit.reschedule(self._loop.time())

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
