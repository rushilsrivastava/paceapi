"""A cache whose values are kept in Redis, against real servers."""

import asyncio
import dataclasses
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import cast

import pytest
from pydantic import BaseModel
from redis.asyncio import Redis, RedisCluster

from paceapi import Cache, Limiter
from paceapi.cache.serializers import PickleSerializer
from paceapi.observe import CacheErrorEvent, CacheEvent
from paceapi.stores.redis import RedisStore
from tests.stores.conftest import cluster_client, prefix, redis_client
from tests.stores.servers import SERVERS, address

pytestmark = pytest.mark.anyio

__all__ = ["cluster_client", "prefix", "redis_client"]  # fixtures, shared with the store's tests


class Profile(BaseModel):
    id: int
    name: str = "Ada"


@dataclasses.dataclass(frozen=True)
class Point:
    x: int
    y: int


async def locks_held(client: Redis | RedisCluster, prefix: str) -> list[object]:
    """The locks a cache with this prefix holds in the store right now."""
    scan = cast("Callable[..., AsyncIterator[object]]", client.scan_iter)  # pyright: ignore[reportUnknownMemberType]
    return [key async for key in scan(match=f"{prefix}:l:*")]


async def everything_a_cache_does(client: Redis | RedisCluster, prefix: str) -> None:
    cache = Cache(RedisStore(client), prefix=prefix, ttl=60)
    users = cache.namespace("user")
    ada, grace = users.scope(1), users.scope(2)
    loads: list[int] = []

    async def load() -> Profile:
        loads.append(1)
        return Profile(id=1)

    assert await ada.get("profile", type=Profile) is None
    assert await ada.get_or_set("profile", load, type=Profile) == Profile(id=1)
    assert await ada.get_or_set("profile", load, type=Profile) == Profile(id=1)
    assert loads == [1]
    await ada.set("settings", {"theme": "dark"})
    await grace.set("profile", Profile(id=2, name="Grace"), type=Profile)
    await users.set("defaults", [1, 2, 3])
    assert await ada.get("settings") == {"theme": "dark"}

    await ada.invalidate("profile")  # one resource of one entity
    assert await ada.get("profile", type=Profile) is None
    assert await ada.get("settings") == {"theme": "dark"}
    await ada.invalidate()  # everything of one entity
    assert await ada.get("settings") is None
    assert await grace.get("profile", type=Profile) == Profile(id=2, name="Grace")
    await users.invalidate()  # the namespace
    assert await grace.get("profile", type=Profile) is None
    assert await users.get("defaults") is None

    await ada.set("profile", Profile(id=1), type=Profile)
    await cache.namespace("team").set("name", "core")
    await cache.invalidate()  # the cache
    assert await ada.get("profile", type=Profile) is None
    assert await cache.namespace("team").get("name") is None

    assert await users.purge() == 4  # all of them were still there, unreadable
    assert await cache.purge() == 1
    await ada.set("profile", Profile(id=1), type=Profile)
    await ada.delete("profile")
    assert await ada.get("profile", type=Profile) is None
    assert await cache.purge() == 0


async def test_a_cache_on_one_server_does_everything_a_cache_does(
    redis_client: Redis, prefix: str
) -> None:
    await everything_a_cache_does(redis_client, prefix)


async def test_a_cache_on_a_cluster_does_everything_a_cache_does(
    cluster_client: RedisCluster, prefix: str
) -> None:
    await everything_a_cache_does(cluster_client, prefix)


async def test_pickled_values_and_cached_functions_work_in_redis(
    redis_client: Redis, prefix: str
) -> None:
    cache = Cache(RedisStore(redis_client), prefix=prefix, ttl=60)
    points = cache.namespace("point", serializer=PickleSerializer())
    await points.set("origin", Point(0, 0))
    assert await points.get("origin") == Point(0, 0)
    calls: list[int] = []

    @cache.namespace("user").cached("orders", scope="user_id")
    async def orders(user_id: int, page: int = 1) -> list[int]:
        calls.append(page)
        return [user_id, page]

    assert await orders(1) == await orders(1) == [1, 1]
    assert await orders(1, page=2) == [1, 2]
    await cache.namespace("user").scope(1).invalidate("orders")
    assert await orders(1) == [1, 1]
    assert calls == [1, 2, 1]


async def test_two_caches_and_a_limiter_share_one_client(redis_client: Redis, prefix: str) -> None:
    store = RedisStore(redis_client)
    one = Cache(store, prefix=f"{prefix}-one", ttl=60)
    other = Cache(store, prefix=f"{prefix}-other", ttl=60)
    limiter = Limiter(store, prefix=f"{prefix}-limits", on_store_error="raise")
    await one.namespace("user").set("name", "one")
    await other.namespace("user").set("name", "other")
    assert (await limiter.hit("caller", "5/minute")).allowed
    await one.invalidate()
    assert await one.namespace("user").get("name") is None
    assert await other.namespace("user").get("name") == "other"
    assert await one.purge() == 1
    assert await other.purge() == 1
    assert (await limiter.hit("caller", "5/minute")).remaining == 3


async def test_on_a_cluster_nobody_is_given_what_an_invalidation_made_stale(
    cluster_client: RedisCluster, prefix: str
) -> None:
    # Two of a value's four tokens are in other slots on a cluster, and are read just
    # before the rest. However the reads and the invalidations fall, a read that began
    # after an invalidation had finished must not be given what was loaded before it.
    cache = Cache(RedisStore(cluster_client), prefix=prefix, ttl=60)
    users = cache.namespace("user")
    ada = users.scope(1)
    version = 0  # what the database holds
    finished = 0  # the newest version whose invalidation has finished
    stale: list[tuple[int, int]] = []

    async def load() -> int:
        read = version
        await asyncio.sleep(0)
        return read

    levels: list[Callable[[], Awaitable[None]]] = [
        lambda: ada.invalidate("count"),
        ada.invalidate,
        users.invalidate,
        cache.invalidate,
    ]

    async def writer(invalidate: Callable[[], Awaitable[None]]) -> None:
        nonlocal version, finished
        for _ in range(30):
            version += 1
            mine = version
            await invalidate()
            finished = max(finished, mine)

    async def reader() -> None:
        for _ in range(120):
            floor = finished
            got = await ada.get_or_set("count", load, type=int)
            if got < floor:
                stale.append((got, floor))

    await asyncio.gather(*(writer(level) for level in levels), *(reader() for _ in range(8)))
    assert stale == []
    assert version == 120


async def test_on_a_cluster_two_processes_that_ask_together_make_a_value_once(
    cluster_client: RedisCluster, prefix: str
) -> None:
    store = RedisStore(cluster_client)
    one, other = Cache(store, prefix=prefix, ttl=60), Cache(store, prefix=prefix, ttl=60)
    loads: list[int] = []

    async def load() -> int:
        loads.append(1)
        await asyncio.sleep(0.1)
        return len(loads)

    asking = [
        cache.namespace("user").scope(1).get_or_set("report", load, type=int, lock=True)
        for cache in (one, other, one, other, one, other, one, other)
    ]
    assert await asyncio.gather(*asking) == [1] * 8
    assert loads == [1]
    assert await locks_held(cluster_client, prefix) == []  # let go


async def test_a_purge_leaves_the_locks_alone(redis_client: Redis, prefix: str) -> None:
    cache = Cache(RedisStore(redis_client), prefix=prefix, ttl=60)
    ada = cache.namespace("user").scope(1)
    await ada.set("name", "Ada")
    may_finish = asyncio.Event()

    async def report() -> int:
        await may_finish.wait()
        return 1

    making = asyncio.create_task(ada.get_or_set("report", report, type=int, lock=True))
    await asyncio.sleep(0.1)
    locks = await locks_held(redis_client, prefix)
    assert len(locks) == 1
    assert await cache.purge() == 1  # the value: a lock is not one
    assert await locks_held(redis_client, prefix) == locks
    may_finish.set()
    assert await making == 1
    assert await locks_held(redis_client, prefix) == []


async def test_through_a_client_that_decodes_replies_a_pickle_is_made_each_time_and_said_so(
    prefix: str,
) -> None:
    # Such a client could never hand the pickle back. Kept, it would only take up room.
    client = Redis.from_url(address("redis8", SERVERS["redis8"]), decode_responses=True)  # pyright: ignore[reportUnknownMemberType]
    told: list[CacheErrorEvent] = []

    class Listening:
        def on_cache(self, event: CacheEvent) -> None: ...

        def on_cache_error(self, event: CacheErrorEvent) -> None:
            told.append(event)

    try:
        cache = Cache(
            RedisStore(client),
            prefix=prefix,
            ttl=60,
            serializer=PickleSerializer(),
            observers=[Listening()],
        )
        points = cache.namespace("point")
        made: list[int] = []

        async def point() -> Point:
            made.append(1)
            return Point(len(made), 0)

        assert await points.get_or_set("origin", point) == Point(1, 0)
        assert await points.get_or_set("origin", point) == Point(2, 0)  # not kept, and not broken
        assert [(event.operation, type(event.error)) for event in told] == [("set", ValueError)] * 2
        with pytest.raises(ValueError, match="decode_responses=True"):
            await points.set("origin", Point(0, 0))  # asked for outright, it is refused out loud
    finally:
        await client.aclose()
