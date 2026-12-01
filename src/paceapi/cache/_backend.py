"""What every handle of one cache shares: its store, its clock and its prefix."""

from typing import Final, final

from paceapi.cache._names import Place
from paceapi.clock import Clock
from paceapi.stores.caching import CacheStore

_BATCH: Final = 500
"""How many values a purge asks the store to remove at a time."""


@final
class Backend:
    """A cache's store, asked on behalf of its namespaces.

    Every call to the store goes through here.

    Attributes:
        prefix: What every name this cache uses in the store starts with,
            already escaped.
    """

    def __init__(self, store: CacheStore, clock: Clock | None, prefix: str) -> None:
        self._store = store
        self._clock = clock
        self.prefix = prefix

    async def read(self, where: Place) -> tuple[bytes | None, tuple[str, ...]]:
        """Read a value, if it is there and nothing it was written under has changed.

        Returns:
            The value or `None`, and the tokens as they are now, for a
            writer to hand back.
        """
        entry, current = await self._store.read(where.key, where.tokens, now=self._now())
        if entry is None or entry.tokens != current:
            return None, current
        return entry.value, current

    async def write(
        self, where: Place, value: bytes, *, seen: tuple[str, ...] | None, ttl: float
    ) -> None:
        """Store a value, under the tokens its writer saw or under those of this moment."""
        await self._store.write(
            where.key, value, tokens=where.tokens, seen=seen, ttl=ttl, now=self._now()
        )

    async def remove(self, where: Place) -> None:
        """Remove one value."""
        await self._store.remove(where.key)

    async def replace(self, token: str) -> None:
        """Give a token a new value, which makes everything written under it stale."""
        await self._store.replace(token)

    async def sweep(self, prefix: str) -> int:
        """Remove every value whose key starts with a prefix, a batch at a time.

        Returns:
            How many were removed.
        """
        total = 0
        while True:
            removed = await self._store.sweep(prefix, limit=_BATCH)
            total += removed
            if removed < _BATCH:
                return total

    def _now(self) -> float | None:
        return None if self._clock is None else self._clock.now()
