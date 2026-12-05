"""A store that keeps rate-limit counts, cached values, and locks in Memcached.

This module requires emcache, which the `memcached` extra installs:
`pip install "paceapi[memcached]"`. No other module in paceapi imports it.
"""

import asyncio
import weakref
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from typing import Final, cast, final

from paceapi.stores._common import group_of, pool_room, seconds_of
from paceapi.stores._memcached_ops import MemcachedCache, MemcachedLimiter
from paceapi.stores.caching import Entry
from paceapi.stores.limiting import Bucket, Decision, LimiterStore

try:
    import emcache
    from emcache import (
        NotFoundCommandError,
        NotStoredStorageCommandError,
        StorageCommandError,
    )
except ModuleNotFoundError as _error:
    if _error.name != "emcache":  # emcache is installed, and something it needs is not
        raise
    _needs_emcache = (
        "MemcachedStore needs emcache. Install it with: pip install 'paceapi[memcached]'"
    )
    raise ImportError(_needs_emcache) from None

_CLIENT_METHODS: Final = ("get", "gets", "gets_many", "set", "add", "cas", "delete")


@final
class _EmcacheBackend:
    """Thin adapter from `emcache.Client` to the commands `MemcachedStore` runs."""

    def __init__(self, client: emcache.Client) -> None:
        self._client = client

    async def get(self, key: bytes) -> bytes | None:
        item = await self._client.get(key)
        return None if item is None else item.value

    async def gets(self, key: bytes) -> tuple[bytes, int] | None:
        item = await self._client.gets(key)
        if item is None:
            return None
        return item.value, cast("int", item.cas)

    async def gets_many(self, keys: Sequence[bytes]) -> dict[bytes, tuple[bytes, int]]:
        found = await self._client.gets_many(keys)
        return {key: (item.value, cast("int", item.cas)) for key, item in found.items()}

    async def set(self, key: bytes, value: bytes, exptime: int) -> None:
        await self._client.set(key, value, exptime=exptime)

    async def add(self, key: bytes, value: bytes, exptime: int) -> bool:
        try:
            await self._client.add(key, value, exptime=exptime)
        except NotStoredStorageCommandError:
            return False
        return True

    async def cas(self, key: bytes, value: bytes, cas_token: int, exptime: int) -> bool:
        try:
            await self._client.cas(key, value, cas_token, exptime=exptime)
        except NotStoredStorageCommandError:
            return False
        except StorageCommandError as error:
            if "NOT_FOUND" in str(error):
                return False
            raise
        return True

    async def delete(self, key: bytes) -> None:
        try:
            await self._client.delete(key)
        except NotFoundCommandError:
            return


@final
class MemcachedStore:
    """Store rate-limit counts, cached values, and locks in Memcached.

    ```python
    import emcache

    from paceapi import Cache, Limiter
    from paceapi.stores.memcached import MemcachedStore

    client = await emcache.create_client(
        [emcache.MemcachedHostAddress("localhost", 11211)], max_connections=32
    )
    store = MemcachedStore(client)
    limiter = Limiter(store)
    cache = Cache(store, ttl=300)
    ```

    - **Atomic multi-rate limits:** Buckets sharing a `{hash_tag}` (which
      `Limiter` adds automatically) are stored together in one Memcached item
      and updated with single-key `gets`/`cas`, so multi-rate limits are atomic
      across all workers and every algorithm works identically.
    - **O(1) cache invalidation, `purge()` removes nothing:** `invalidate()`
      rotates a single generation token and works natively at every level.
      Because Memcached cannot enumerate keys by prefix, `MemcachedStore` does
      not implement [`SweepingStore`][paceapi.stores.caching.SweepingStore]:
      `purge()` invalidates, returns 0, and the cache logs one warning.
    - **Atomic locks:** Implements
      [`LockingStore`][paceapi.stores.caching.LockingStore] using `add` and
      compare-and-swap release.
    - **Host clock:** Memcached has no microsecond server clock, so workers use
      the host clock (`time.time()`) and should stay NTP-synchronized.
    - **Key limits and TTLs:** Keys longer than 248 bytes or containing
      whitespace/non-ASCII characters are hashed to fit Memcached's 250-byte
      limit. Exact float expiry is embedded in each payload for sub-second
      accuracy, and TTLs over 30 days are encoded as Unix timestamps.
    - **Bounded in-flight calls:** Caps concurrency at half of the client's
      `max_connections` (at most 64) and implements
      [`QueueingStore`][paceapi.stores.limiting.QueueingStore]. emcache's
      default of 2 connections allows one call at a time, so pass
      `max_connections` to `emcache.create_client`.

    Args:
        client: An `emcache.Client` created by your app, with
            `max_connections` at twice the store calls you expect in flight.
            The store uses it as given and never closes it.
        token_ttl: Seconds a cache invalidation token lives when no value is
            written under it. Stored values extend their tokens to outlive them.

    Raises:
        TypeError: If `client` is a URL or is not an `emcache.Client`.
        ValueError: If `token_ttl` is not positive and finite.
    """

    def __init__(self, client: emcache.Client, *, token_ttl: float = 300.0) -> None:
        _a_client(client)
        self._backend = _EmcacheBackend(client)
        self._limiter = MemcachedLimiter(self._backend)
        self._cache = MemcachedCache(self._backend, seconds_of("token_ttl", token_ttl))
        self._room = asyncio.Semaphore(_most_at_once(client))
        self._turns: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None = None
    ) -> list[Decision]:
        """Apply one cost to several buckets as a single atomic step.

        See [`LimiterStore`][paceapi.stores.limiting.LimiterStore] for the
        contract.
        """
        async with self.turn(buckets) as ready:
            return await ready.apply(buckets, cost=cost, force=force, now=now)

    @asynccontextmanager
    async def turn(self, buckets: Sequence[Bucket]) -> AsyncGenerator[LimiterStore]:
        """Queue for one step on a set of buckets.

        See [`QueueingStore`][paceapi.stores.limiting.QueueingStore].
        """
        if not buckets:
            async with self._room:
                yield self._limiter
            return
        group, _ = group_of(buckets)
        turn = self._turns.get(group)
        if turn is None:
            turn = self._turns[group] = asyncio.Lock()
        async with turn, self._room:
            yield self._limiter

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None = None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        """Read a cached value and the current tokens that determine whether it is fresh."""
        async with self._room:
            return await self._cache.read(key, tokens, now)

    async def write(  # noqa: PLR0913 - mirrors CacheStore.write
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
        async with self._room:
            return await self._cache.write(
                key, value, tokens=tokens, seen=seen, ttl=ttl, now=now, renew=renew
            )

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        """Remove a cached value, if present."""
        async with self._room:
            await self._cache.remove(key, renew)

    async def replace(self, token: str) -> None:
        """Rotate a token, which makes every value written under it stale."""
        async with self._room:
            await self._cache.replace(token)

    async def acquire(self, name: str, *, ttl: float) -> str | None:
        """Acquire a cache lock, if no process holds it."""
        async with self._room:
            return await self._cache.acquire(name, ttl)

    async def release(self, name: str, held: str) -> None:
        """Release a lock, if `held` still matches its current holder."""
        async with self._room:
            await self._cache.release(name, held)


def _a_client(client: object) -> None:
    """Refuse URLs and objects that do not implement the emcache client interface."""
    if client is None or isinstance(client, (str, bytes)):
        given = "a URL" if isinstance(client, (str, bytes)) else repr(client)
        msg = (
            f"MemcachedStore takes an emcache.Client from emcache.create_client(...); got {given}."
        )
        raise TypeError(msg)
    if not all(callable(getattr(client, name, None)) for name in _CLIENT_METHODS):
        msg = (
            "MemcachedStore takes an emcache.Client from emcache.create_client(...); "
            f"got {client!r}."
        )
        raise TypeError(msg)


def _most_at_once(client: object) -> int:
    cluster: object = getattr(client, "_cluster", None)
    options: object = getattr(cluster, "_new_node_options", None)
    size: object = (
        cast("list[object]", options)[0] if isinstance(options, list) and options else None
    )
    return pool_room(size)
