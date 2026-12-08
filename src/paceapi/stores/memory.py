"""A store that keeps everything in process memory."""

import asyncio
import heapq
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from typing import final

from paceapi.stores._memory_cache import CacheTable, LockTable
from paceapi.stores.caching import Entry
from paceapi.stores.limiting import Bucket, BucketState, Decision, evaluate

_SLACK = 64
"""How many out-of-date heap items to tolerate before rebuilding the heap."""

_SWEEP_STEP = 1000
"""How many cached values a sweep looks at before it lets other work go on."""


@final
class MemoryStore:
    """Store a limiter's counts, a cache's values, or both, in process memory.

    It needs no setup, which makes it the default and the natural choice for
    tests and single-process apps.

    - **Per process:** Nothing is shared. With several worker processes,
      each keeps its own counts and its own cache, so a limit applies per
      worker. Use a shared store when that matters.
    - **Bounded memory:** A limiter's counts and a cache's values are stored
      separately, each with its own bound, so neither can evict the other.
    - **Counts:** Counts are removed as they expire. If `max_entries` live
      keys are still held, the least recently written key is evicted, so a
      flood of distinct keys cannot grow the store without bound. Keep
      `max_entries` well above the number of rates used in one call, or a
      call can evict its own buckets.
    - **Cached values:** Cached values are bounded by count, not by size.
      At `max_cached`, the least recently used value is evicted. An expired
      value is removed when it is next read, or when space is needed.

    Args:
        max_entries: The maximum number of counts held at once. At least 1.
        max_cached: The maximum number of cached values held at once. At
            least 1.

    Raises:
        ValueError: If either bound is less than 1.
    """

    def __init__(self, *, max_entries: int = 100_000, max_cached: int = 10_000) -> None:
        for name, bound in (("max_entries", max_entries), ("max_cached", max_cached)):
            if bound < 1:
                msg = f"{name} must be at least 1, not {bound!r}."
                raise ValueError(msg)
        self._max_entries = max_entries
        self._cached = CacheTable(max_cached)
        self._locks = LockTable(max_cached + _SLACK)
        # Ordered by when each key was last written, oldest first.
        self._entries: OrderedDict[str, tuple[BucketState, float]] = OrderedDict()
        # A heap of (expires_at, key), soonest first. An item can be out of
        # date, because its key was rewritten or dropped since; _expire checks.
        self._expiries: list[tuple[float, str]] = []

    def __len__(self) -> int:
        return len(self._entries)

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None = None
    ) -> list[Decision]:
        """Apply one cost to several buckets as a single atomic step.

        See [`LimiterStore`][paceapi.stores.limiting.LimiterStore] for the
        contract. The method contains no `await`, so on one event loop
        nothing else can run between reading the state and writing it back.
        """
        moment = time.time() if now is None else now
        self._expire(moment)
        states = [self._state(bucket.key) for bucket in buckets]
        new_states, decisions = evaluate(buckets, states, cost=cost, force=force, now=moment)
        if new_states is not None:
            for bucket, state, decision in zip(buckets, new_states, decisions, strict=True):
                self._write(bucket.key, state, moment + decision.reset_after, moment)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
            self._compact()
        return decisions

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None = None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        """Read a cached value and the current tokens that determine whether it is fresh.

        See [`CacheStore`][paceapi.stores.caching.CacheStore] for the contract.
        """
        return self._cached.read(key, tokens, time.time() if now is None else now)

    async def write(  # noqa: PLR0913 - the protocol's own arguments
        self,
        key: str,
        value: bytes,
        *,
        tokens: Sequence[str],
        seen: Sequence[str] | None = None,
        ttl: float,
        now: float | None = None,
        renew: str | None = None,
    ) -> bool:
        """Store a cached value, unless the tokens it was computed under have changed."""
        moment = time.time() if now is None else now
        return self._cached.write(
            key, value, tokens=tokens, seen=seen, ttl=ttl, moment=moment, renew=renew
        )

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        """Remove a cached value, if present."""
        self._cached.remove(key, renew)

    async def replace(self, token: str) -> None:
        """Rotate a token, which makes every value written under it stale."""
        self._cached.replace(token)

    async def acquire(self, name: str, *, ttl: float) -> str | None:
        """Acquire a cache lock, if it is not held in this process.

        See [`LockingStore`][paceapi.stores.caching.LockingStore] for the contract.
        """
        return self._locks.acquire(name, ttl, time.monotonic())

    async def release(self, name: str, held: str) -> None:
        """Release a lock, if `held` still matches its current holder."""
        self._locks.release(name, held)

    async def sweep(self, prefix: str) -> int:
        """Remove every cached value whose key starts with `prefix`.

        It scans the values that existed when it started, 1,000 at a time,
        and yields to the event loop between batches.
        """
        return await self._sweep(prefix, None)

    async def sweep_if(self, prefix: str, gone: Callable[[str], bool]) -> int:
        """Remove every cached value whose key starts with `prefix` and that `gone` picks.

        It scans as `sweep` does.
        """
        return await self._sweep(prefix, gone)

    async def _sweep(self, prefix: str, gone: Callable[[str], bool] | None) -> int:
        keys = self._cached.keys()
        removed = 0
        for start in range(0, len(keys), _SWEEP_STEP):
            removed += self._cached.remove_under(prefix, keys[start : start + _SWEEP_STEP], gone)
            await asyncio.sleep(0)
        return removed

    def _state(self, key: str) -> BucketState | None:
        entry = self._entries.get(key)
        return None if entry is None else entry[0]

    def _expire(self, moment: float) -> None:
        """Remove every entry whose time has passed, so only live ones compete for room."""
        expiries = self._expiries
        while expiries and expiries[0][0] <= moment:
            _, key = heapq.heappop(expiries)
            entry = self._entries.get(key)
            if entry is not None and entry[1] <= moment:
                del self._entries[key]

    def _write(self, key: str, state: BucketState, expires_at: float, moment: float) -> None:
        self._entries.pop(key, None)
        if expires_at > moment:
            self._entries[key] = (state, expires_at)
            heapq.heappush(self._expiries, (expires_at, key))

    def _compact(self) -> None:
        """Rebuild the heap once out-of-date items outnumber the entries.

        Rewriting one key adds a heap item each time. Without this, a busy key
        with a long window would grow the heap for as long as the window lasts.
        """
        if len(self._expiries) > 2 * len(self._entries) + _SLACK:
            self._expiries = [(expires_at, key) for key, (_, expires_at) in self._entries.items()]
            heapq.heapify(self._expiries)
