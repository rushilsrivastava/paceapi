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
        self._owed = False
        self._settling = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        """Whether the cache is on now."""
        return self.on and not self.blocks

    def dropped(self) -> None:
        """Note that a change was asked for while the cache was off, and not made."""
        self._owed = True

    async def settle(self, make_good: Callable[[], Awaitable[None]]) -> None:
        """Make good what is owed, if anything is, before the store is asked anything else.

        Whoever arrives while that is being done waits for it. If it
        fails, it is still owed.

        Args:
            make_good: What makes everything the cache has kept out of date.
        """
        if self._owed:
            async with self._settling:
                if self._owed:
                    await make_good()
                    self._owed = False
