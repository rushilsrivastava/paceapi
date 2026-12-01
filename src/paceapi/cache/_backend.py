"""What every handle of one cache shares: its store, its clock and its prefix."""

from typing import final

from paceapi.cache._names import Place
from paceapi.clock import Clock
from paceapi.stores.caching import CacheStore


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

    def _now(self) -> float | None:
        return None if self._clock is None else self._clock.now()
