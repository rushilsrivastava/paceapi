"""Whether a cache is on, and what it owes its store for the time it was off."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import final


@final
class Switch:
    """A cache's switch.

    Off, a cache asks its store nothing. A change it is asked to make
    meanwhile is dropped, and noted: what was kept before may no longer
    be so. When the cache is on again, and before it asks its store
    anything else, everything it kept is made out of date in one step.

    Attributes:
        on: What the cache was last set to.
        blocks: How many `disabled()` blocks are open. The cache is off
            while any is.
    """

    def __init__(self, *, on: bool) -> None:
        self.on = on
        self.blocks = 0
        # How many changes have been dropped, and how many of those have been made good.
        # Counted, and not a yes or no: one can be dropped while another is being made good.
        self._dropped = 0
        self._settled = 0
        self._settling = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        """Whether the cache is on now."""
        return self._is_on()

    def dropped(self) -> None:
        """Note that a change was asked for while the cache was off, and not made."""
        self._dropped += 1

    async def settle(self, make_good: Callable[[], Awaitable[None]]) -> None:
        """Make good what is owed, if anything is, before the store is asked anything else.

        Whoever arrives while that is being done waits for it. If it
        fails, it is still owed. A change that is dropped while it is
        being done is owed as well, and is made good in its turn. Nothing
        is done while the cache is off: it is owed until the cache is on.

        Args:
            make_good: What makes everything the cache has kept out of date.
        """
        while self._is_on() and self._settled != self._dropped:
            async with self._settling:
                owed = self._dropped
                # Asked again: it may have been turned off, or settled, while this waited.
                if self._is_on() and self._settled != owed:
                    await make_good()
                    self._settled = owed

    def _is_on(self) -> bool:
        return self.on and not self.blocks
