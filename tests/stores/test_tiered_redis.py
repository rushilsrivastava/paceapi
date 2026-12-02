"""A tiered store in front of the real servers, and seen from two real processes."""

import asyncio
import subprocess
import sys
import time
from typing import TYPE_CHECKING, cast

import pytest
from redis.asyncio import Redis

from paceapi import Cache, TieredStore
from paceapi.stores.redis import RedisStore
from tests.stores.conftest import prefix, redis_client
from tests.stores.servers import SERVERS, PrefixedCache, address
from tests.stores.test_tiered import TestTieredStore

if TYPE_CHECKING:
    from paceapi.stores.caching import CacheStore

pytestmark = pytest.mark.anyio

__all__ = ["prefix", "redis_client"]  # fixtures, shared with the store's tests

ELSEWHERE = """
import asyncio

from redis.asyncio import Redis

from paceapi import Cache, TieredStore
from paceapi.stores.redis import RedisStore


async def main() -> None:
    client = Redis.from_url({url!r})
    try:
        cache = Cache(TieredStore(RedisStore(client)), prefix={prefix!r}, ttl=60)
        await cache.namespace("page").invalidate("home")
    finally:
        await client.aclose()


asyncio.run(main())
"""


class TestTieredStoreOverRedis(TestTieredStore):
    @pytest.fixture
    def store(self, redis_client: Redis, prefix: str) -> TieredStore:
        behind = PrefixedCache(RedisStore(redis_client), prefix, redis_client)
        return TieredStore(cast("CacheStore", behind), local_ttl=2.0)


@pytest.mark.parametrize("redis_client", ["redis8"], indirect=True)
async def test_a_change_by_another_process_is_unseen_for_no_longer_than_the_store_says(
    redis_client: Redis, prefix: str
) -> None:
    local_ttl = 3.0
    store = TieredStore(RedisStore(redis_client), local_ttl=local_ttl)
    pages = Cache(store, prefix=prefix, ttl=60).namespace("page")
    made: list[int] = []

    async def make() -> int:
        made.append(1)
        return len(made)

    assert await pages.get_or_set("home", make) == 1
    read_at = time.monotonic()
    script = ELSEWHERE.format(url=address("redis8", SERVERS["redis8"]), prefix=prefix)
    elsewhere = await asyncio.to_thread(
        subprocess.run,  # this interpreter, and a script written just above
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert elsewhere.returncode == 0, elsewhere.stderr
    if time.monotonic() - read_at < local_ttl - 0.5:
        # Invalidated by another process, and this one still goes by its copy.
        assert await pages.get_or_set("home", make) == 1
    await asyncio.sleep(max(0.0, read_at + local_ttl + 0.05 - time.monotonic()))
    assert await pages.get_or_set("home", make) == 2  # and for no longer than it said
