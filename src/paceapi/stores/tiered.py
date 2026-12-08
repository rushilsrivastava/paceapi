"""A cache store that briefly keeps values read from another store in process memory."""

import math
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Final, NamedTuple, cast, final

from paceapi.stores.caching import CacheStore, Entry, SelectiveSweepingStore, SweepingStore

_METHODS: Final = ("read", "write", "remove", "replace")
"""What a cache's store has to have."""


class _Copy(NamedTuple):
    """A value as it was read, and how long this process goes by it."""

    value: bytes
    names: tuple[str, ...]
    tokens: tuple[str, ...]
    since: float
    until: float
    expires: float
    born: int


@final
class TieredStore:
    """Store a cache's values in another store, with a local copy of recent reads in memory.

    ```python
    cache = Cache(TieredStore(RedisStore(client), local_ttl=2.0))
    ```

    A frequently read value is read from the backing store once, and for
    the next `local_ttl` seconds from this process's memory, with no round
    trip. Writes and invalidations still go to the backing store.

    - **Bounded staleness:** For up to `local_ttl` seconds after *another
      writer* changes something, this store can still serve its local copy.
      That is the whole trade-off. Another writer is another process,
      another `TieredStore` over the same backing store in this process, or
      anything that writes to the backing store without going through this
      store.
    - **Own changes are visible immediately:** A change made through this
      store is seen through it at once. From the moment the change is
      requested, no local copy it could affect is served.
    - **Abandoned changes:** A change this store stopped waiting for,
      because it timed out or was cancelled, may still reach the backing
      store afterwards. It is then the same as a change by another writer.
    - **No stale write-backs:** A value computed from a stale copy is still
      not stored: the write goes to the backing store, which reports that
      the tokens have changed.
    - **When to use it:** It suits data that is read far more often than it
      changes, not data that every worker must read as last written. Use it
      for one cache, and give another cache the backing store directly.
    - **Bounded memory:** Memory is bounded by count, not by size. At
      `max_entries` copies, the least recently read copy is evicted. An
      expired copy stays in memory until it is read again or evicted to
      make room for another.
    - **Cache only:** It is a cache store only, and a limiter rejects it.
    - **Locks and sweeps:** Locks and prefix sweeps are the backing store's,
      where it supports them.

    Two more things follow from a copy being local to the process:

    - **Refresh under a lock:** With `stale=` or `refresh_after=`, and
      `lock=True`, a value is refreshed once by each process that holds a
      copy of it, not once across all of them: after acquiring the lock, a
      process checks its own copy, which is still due for refresh.
    - **Clock:** A copy is timed by the clock its cache was given. A copy
      read at a later time than the current one, as when a clock is set
      back, is not served.

    Args:
        store: The backing store: any cache store, in practice a
            [`RedisStore`][paceapi.stores.redis.RedisStore].
        local_ttl: Seconds a local copy is served before the backing store
            is read again. This is the longest another process's change
            can go unseen.
        max_entries: The maximum number of copies held at once. At least 1.

    Raises:
        TypeError: If `store` is a class, is itself a `TieredStore`, or is
            not a cache store, or if `local_ttl` is not a number.
        ValueError: If `local_ttl` is not positive and finite, or
            `max_entries` is less than 1.
    """

    def __init__(
        self, store: CacheStore, *, local_ttl: float = 2.0, max_entries: int = 10_000
    ) -> None:
        self._store = _a_store(store)
        self._local_ttl = _seconds(local_ttl)
        self._most = _at_least_one(max_entries)
        self._copies: OrderedDict[str, _Copy] = OrderedDict()
        # Every change this process makes is counted. A copy remembers the count when it
        # was read, and a name the count when it last changed: a copy stands only if
        # nothing it is filed under has changed since. Oldest change first.
        self._changes = 0
        self._changed: OrderedDict[str, int] = OrderedDict()
        self._forgotten = 0
        # What this process has asked to change and has not yet had an answer about.
        # Nothing filed under one of these is remembered until the answer is in.
        self._pending: dict[str, int] = {}
        self._sweeping = 0

    if TYPE_CHECKING:
        pass  # to a type checker, a name that is not here stays an error
    else:

        def __getattr__(self, name: str) -> object:
            """Delegate locks and sweeps to the backing store, if it has them."""
            if name in {"acquire", "release"}:
                return cast("object", getattr(self._store, name))
            if name in {"sweep", "sweep_if"} and callable(getattr(self._store, name, None)):
                return self._sweep if name == "sweep" else self._sweep_if
            raise AttributeError(name)

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        """Read a value from its local copy if one is current, else from the backing store."""
        at = time.monotonic() if now is None else now
        names = tuple(tokens)
        copy = self._copies.get(key)
        if copy is not None:
            within = copy.since <= at < min(copy.until, copy.expires)
            if copy.names == names and within and self._stands(key):
                self._copies.move_to_end(key)
                return Entry(copy.value, copy.tokens, copy.expires - at), copy.tokens
            del self._copies[key]
        born = self._changes
        entry, current = await self._store.read(key, tokens, now=now)
        if entry is not None and entry.tokens == current and not self._changing(key, names):
            life = at + entry.expires_in
            self._remember(
                key, _Copy(entry.value, names, current, at, at + self._local_ttl, life, born)
            )
        return entry, current

    async def write(  # noqa: PLR0913 - the protocol's own arguments
        self,
        key: str,
        value: bytes,
        *,
        tokens: Sequence[str],
        seen: Sequence[str] | None,
        ttl: float,
        now: float | None,
        renew: str | None = None,
    ) -> bool:
        """Write to the backing store, and keep a local copy of a value stored under `seen`."""
        at = time.monotonic() if now is None else now
        self._asked(key, renew)
        born = self._changes
        try:
            kept = await self._store.write(
                key, value, tokens=tokens, seen=seen, ttl=ttl, now=now, renew=renew
            )
        finally:
            self._answered(key, renew)
        if kept and seen is not None and ttl > 0 and not self._changing(key, tokens):
            # The store behind has just said those tokens stand. Written under the
            # tokens "as they are", what they are is not known here. And not while
            # another change to any of this is on its way, which may yet undo it.
            copy = _Copy(
                value, tuple(tokens), tuple(seen), at, at + self._local_ttl, at + ttl, born + 1
            )
            self._remember(key, copy)
        return kept

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        """Remove a value from the backing store, and its local copy from memory."""
        self._asked(key, renew)
        try:
            await self._store.remove(key, renew=renew)
        finally:
            self._answered(key, renew)

    async def replace(self, token: str) -> None:
        """Rotate a token in the backing store, and stop serving every local copy under it."""
        self._asked(token)
        try:
            await self._store.replace(token)
        finally:
            self._answered(token)

    async def _sweep(self, prefix: str) -> int:
        """Remove every value under a prefix from the backing store, and every local copy."""
        return await self._sweeping_with(cast("SweepingStore", self._store).sweep(prefix))

    async def _sweep_if(self, prefix: str, gone: Callable[[str], bool]) -> int:
        """Remove the values under a prefix that `gone` picks, and every local copy."""
        behind = cast("SelectiveSweepingStore", self._store)
        return await self._sweeping_with(behind.sweep_if(prefix, gone))

    async def _sweeping_with(self, sweep: Awaitable[int]) -> int:
        """Let the backing store sweep, with no local copy kept from before it or during it."""
        self._swept()
        self._sweeping += 1
        try:
            return await sweep
        finally:
            self._sweeping -= 1
            self._swept()

    def _swept(self) -> None:
        """Count a change to everything: no copy is gone by, and no read on its way believed."""
        self._copies.clear()
        self._changes += 1
        self._forgotten = self._changes

    def _asked(self, *names: str | None) -> None:
        """Count a change that has been asked for, and note that its answer is awaited.

        A change is counted twice. When it is asked for, so that from then on
        nobody here is answered from a copy it may have overtaken. And when
        it is answered, so that a read that was on its way meanwhile, and may
        have fetched what was there before the change landed, is not
        believed. In between, nothing filed under what is changing is
        remembered at all: fetched before the change lands, it would be
        given out again after.
        """
        self._change(*names)
        for name in names:
            if name is not None:
                self._pending[name] = self._pending.get(name, 0) + 1

    def _answered(self, *names: str | None) -> None:
        """Count a change again now that the store behind has answered, or failed to."""
        for name in names:
            if name is not None:
                left = self._pending[name] - 1
                if left:
                    self._pending[name] = left
                else:
                    del self._pending[name]
        self._change(*names)

    def _changing(self, key: str, names: Sequence[str]) -> bool:
        """Whether a change to a value, or to what it is filed under, is still on its way."""
        return bool(self._sweeping) or any(name in self._pending for name in (key, *names))

    def _stands(self, key: str) -> bool:
        """Whether nothing a copy is filed under has been changed here since it was read."""
        copy = self._copies[key]
        if copy.born < self._forgotten:
            return False  # a change since has been forgotten, and may have been to this
        return all(self._changed.get(name, 0) <= copy.born for name in (key, *copy.names))

    def _remember(self, key: str, copy: _Copy) -> None:
        self._copies[key] = copy
        self._copies.move_to_end(key)
        if len(self._copies) > self._most:
            self._copies.popitem(last=False)

    def _change(self, *names: str | None) -> None:
        """Count a change to a value or to tokens, which a read on its way may not have seen."""
        self._changes += 1
        for name in names:
            if name is not None:
                self._copies.pop(name, None)
                self._changed.pop(name, None)
                self._changed[name] = self._changes
        while len(self._changed) > self._most:
            _, gone = self._changed.popitem(last=False)
            self._forgotten = max(self._forgotten, gone)  # a sweep may have forgotten more


def _a_store(store: object) -> CacheStore:
    if isinstance(store, type):
        msg = f"store must be an instance, not a class; write {store.__name__}()."
        raise TypeError(msg)
    if isinstance(store, TieredStore):
        msg = (
            "store is a TieredStore already. Each of the two would go by its copies for its "
            "own time, and another process's change could go unseen for both: give this "
            "one the store behind that one."
        )
        raise TypeError(msg)
    missing = [name for name in _METHODS if not callable(getattr(store, name, None))]
    if missing:
        msg = (
            f"store must be a cache's store, to keep copies of what is read from it; "
            f"{type(store).__name__} has no {', '.join(missing)}."
        )
        raise TypeError(msg)
    return cast("CacheStore", store)


def _seconds(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        msg = f"local_ttl must be a number of seconds; got {value!r}."
        raise TypeError(msg)
    if not (value > 0 and math.isfinite(value)):
        msg = f"local_ttl must be more than zero and finite; got {value!r}."
        raise ValueError(msg)
    return float(value)


def _at_least_one(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        msg = f"max_entries must be a whole number, at least 1; got {value!r}."
        raise ValueError(msg)
    return value
