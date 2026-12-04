"""A tiered store in front of the real servers, and seen from two real processes."""

import asyncio
import subprocess
import sys
import time
from typing import cast

import pytest
from redis.asyncio import Redis, RedisCluster

from paceapi import Cache, TieredStore
from paceapi.cache.namespace import Namespace
from paceapi.stores.caching import CacheStore
from paceapi.stores.redis import RedisStore
from tests.stores.conftest import cluster_client, prefix, redis_client
from tests.stores.servers import SERVERS, PrefixedCache, address
from tests.stores.test_tiered import TestTieredStore

pytestmark = pytest.mark.anyio

__all__ = ["cluster_client", "prefix", "redis_client"]  # fixtures, shared with the store's tests

ELSEWHERE = """
import asyncio
import sys

from redis.asyncio import Redis

from paceapi import Cache, TieredStore
from paceapi.stores.redis import RedisStore


async def main() -> None:
    client = Redis.from_url({url!r})
    try:
        cache = Cache(TieredStore(RedisStore(client)), prefix={prefix!r}, ttl=60)
        await client.ping()
        print("ready", flush=True)
        sys.stdin.readline()  # until it is told to
        await cache.namespace("page").invalidate("home")
    finally:
        await client.aclose()


asyncio.run(main())
"""


class TestTieredStoreOverRedis(TestTieredStore):
    @pytest.fixture
    def store(self, redis_client: Redis, prefix: str) -> TieredStore:
        self.server = PrefixedCache(RedisStore(redis_client), prefix, redis_client)
        return TieredStore(cast("CacheStore", self.server), local_ttl=2.0)

    async def forget(self, store: CacheStore, token: str) -> None:
        await self.server.forget(token)


class TestTieredStoreOnACluster(TestTieredStoreOverRedis):
    @pytest.fixture
    def store(self, cluster_client: RedisCluster, prefix: str) -> TieredStore:
        self.server = PrefixedCache(RedisStore(cluster_client), prefix, cluster_client)
        return TieredStore(cast("CacheStore", self.server), local_ttl=2.0)


@pytest.mark.parametrize("redis_client", ["redis8"], indirect=True)
async def test_a_change_by_another_process_is_unseen_for_no_longer_than_the_store_says(
    redis_client: Redis, prefix: str
) -> None:
    # Two stores in this process, over the one server: one goes by a copy for a minute,
    # to show another process's change is not seen, and one for a second, to show for
    # how long.
    def pages(local_ttl: float) -> Namespace:
        store = TieredStore(RedisStore(redis_client), local_ttl=local_ttl)
        return Cache(store, prefix=prefix, ttl=60).namespace("page")

    slow, quick = pages(60.0), pages(1.0)
    made: list[int] = []

    async def make() -> int:
        made.append(1)
        return len(made)

    script = ELSEWHERE.format(url=address("redis8", SERVERS["redis8"]), prefix=prefix)
    elsewhere = await asyncio.to_thread(
        lambda: subprocess.Popen(  # noqa: S603 - this interpreter, and a script written just above
            [sys.executable, "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    )
    with elsewhere:
        assert elsewhere.stdout is not None
        try:
            # Neither wait is without end: a child that has stalled is a failure, not a hang.
            ready = await asyncio.wait_for(asyncio.to_thread(elsewhere.stdout.readline), 60)
            assert await slow.get_or_set("home", make) == 1
            assert await quick.get_or_set("home", make) == 1
            read_at = time.monotonic()
            _, errors = await asyncio.to_thread(elsewhere.communicate, "now\n", 60)
        finally:
            if elsewhere.poll() is None:
                elsewhere.kill()  # or leaving this block would wait for it for ever
        assert (ready, elsewhere.returncode) == ("ready\n", 0), errors
    # Invalidated by another process, and this one still goes by its copy.
    assert await slow.get_or_set("home", make) == 1
    await asyncio.sleep(max(0.0, read_at + 1.0 + 0.05 - time.monotonic()))
    assert await quick.get_or_set("home", make) == 2  # and for no longer than it said
    assert made == [1, 1]
