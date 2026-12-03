"""A cache over a tiered store: two processes' worth of it, over each store it may be behind."""

import asyncio
from collections.abc import Awaitable, Callable

import pytest
from redis.asyncio import Redis, RedisCluster

from paceapi import Cache, MemoryStore, TieredStore
from paceapi.stores.caching import CacheStore
from paceapi.stores.redis import RedisStore
from paceapi.testing import FrozenClock
from tests.stores.conftest import cluster_client, prefix, redis_client

pytestmark = pytest.mark.anyio

__all__ = ["cluster_client", "prefix", "redis_client"]  # fixtures, shared with the store's tests

LEVELS = ["set", "delete", "resource", "entity", "namespace", "cache", "purge", "purge all"]


async def changed_at(level: str, shared: CacheStore, prefix: str) -> None:
    """Whoever changes something sees it at once, and another for no longer than it says."""
    clock = FrozenClock(1000.0)

    def process() -> Cache:
        return Cache(TieredStore(shared, local_ttl=2.0), clock=clock, ttl=600, prefix=prefix)

    here_cache, there_cache = process(), process()
    here = here_cache.namespace("user").entity(42)
    there = there_cache.namespace("user").entity(42)
    made: list[int] = []

    async def make() -> int:
        made.append(1)
        return len(made)

    assert await here.get_or_set("profile", make) == 1
    assert await there.get_or_set("profile", make) == 1
    assert await here.get("profile") == 1  # from memory
    if level == "set":
        await here.set("profile", 7)
    elif level == "delete":
        await here.delete("profile")
    elif level == "resource":
        await here.invalidate("profile")
    elif level == "entity":
        await here.invalidate()
    elif level == "namespace":
        await here_cache.namespace("user").invalidate()
    elif level == "cache":
        await here_cache.invalidate()
    elif level == "purge":
        await here.purge()
    else:
        await here_cache.purge()
    expected = 7 if level == "set" else None
    assert await here.get("profile") == expected  # whoever changed it, at once
    assert await there.get("profile") == 1  # the other goes by its copy
    clock.advance(1.99)
    assert await there.get("profile") == 1
    clock.advance(0.01)
    assert await there.get("profile") == expected  # and for no longer than it said
    assert await here.get("profile") == expected


@pytest.mark.parametrize("level", LEVELS)
async def test_a_change_at_any_level_is_seen_in_time_over_memory(level: str, prefix: str) -> None:
    await changed_at(level, MemoryStore(), prefix)


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("redis_client", ["redis8"], indirect=True)
async def test_a_change_at_any_level_is_seen_in_time_over_redis(
    level: str, redis_client: Redis, prefix: str
) -> None:
    await changed_at(level, RedisStore(redis_client), prefix)


@pytest.mark.parametrize("level", LEVELS)
async def test_a_change_at_any_level_is_seen_in_time_over_a_cluster(
    level: str, cluster_client: RedisCluster, prefix: str
) -> None:
    await changed_at(level, RedisStore(cluster_client), prefix)


async def made_under_a_lock(shared: CacheStore, prefix: str) -> None:
    """Four processes ask at once for what none has, and it is made by one."""
    calls: list[int] = []

    def process() -> Cache:
        return Cache(TieredStore(shared, local_ttl=2.0), prefix=prefix)

    async def ask(cache: Cache) -> int:
        @cache.namespace("report").cached("monthly", ttl=60, lock=True)
        async def report() -> int:
            calls.append(1)
            await asyncio.sleep(0.2)
            return len(calls)

        return await report()

    assert await asyncio.gather(*(ask(process()) for _ in range(4))) == [1, 1, 1, 1]
    assert calls == [1]


async def test_a_value_is_made_once_under_a_lock_through_it_over_memory(prefix: str) -> None:
    await made_under_a_lock(MemoryStore(), prefix)


@pytest.mark.parametrize("redis_client", ["redis8"], indirect=True)
async def test_a_value_is_made_once_under_a_lock_through_it_over_redis(
    redis_client: Redis, prefix: str
) -> None:
    await made_under_a_lock(RedisStore(redis_client), prefix)


async def test_a_value_is_made_once_under_a_lock_through_it_over_a_cluster(
    cluster_client: RedisCluster, prefix: str
) -> None:
    await made_under_a_lock(RedisStore(cluster_client), prefix)


@pytest.mark.parametrize(("tiered", "again"), [(False, 1), (True, 3)])
async def test_under_a_lock_a_value_is_made_again_once_by_each_process_with_a_copy(
    *, tiered: bool, again: int
) -> None:
    # What a tiered store gives up of a lock, and says it does: after taking the lock a
    # process looks at its own copy, which is still due, and not at what another has made.
    shared, clock = MemoryStore(), FrozenClock()
    calls: list[int] = []

    def process() -> tuple[Cache, Callable[[], Awaitable[int]]]:
        store: CacheStore = TieredStore(shared, local_ttl=2.0) if tiered else shared
        cache = Cache(store, clock=clock)

        @cache.namespace("report").cached("monthly", ttl=60, refresh_after=10, lock=True)
        async def report() -> int:
            calls.append(1)
            return len(calls)

        return cache, report

    processes = [process() for _ in range(3)]
    for _, report in processes:
        await report()  # made once, and read by the rest
    assert calls == [1]
    clock.advance(9.5)
    for _, report in processes:
        await report()  # each has it in hand, a little before it is due
    clock.advance(1.0)  # due now, for each of them
    for cache, report in processes:
        await report()  # each in turn: the one before has finished, and let the lock go
        await cache.drain()
    assert len(calls) == 1 + again
