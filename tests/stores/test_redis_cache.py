"""The Redis store, as a cache keeps values in it, against real servers."""

from collections.abc import AsyncIterator, Sequence
from typing import cast

import pytest
from redis.asyncio import Redis, RedisCluster

from paceapi.stores._redis_cache import RedisCache
from paceapi.stores.caching import CacheStore
from paceapi.stores.redis import RedisStore
from tests.stores.cache_conformance import CacheStoreContract
from tests.stores.servers import SERVERS, PrefixedCache, address

pytestmark = pytest.mark.anyio


class TestRedisStore(CacheStoreContract):
    @pytest.fixture
    def store(self, redis_client: Redis, prefix: str) -> CacheStore:
        return PrefixedCache(RedisStore(redis_client), prefix, redis_client)

    async def forget(self, store: CacheStore, token: str) -> None:
        await cast("PrefixedCache", store).forget(token)


class TestRedisStoreOnACluster(CacheStoreContract):
    @pytest.fixture
    def store(self, cluster_client: RedisCluster, prefix: str) -> CacheStore:
        return PrefixedCache(RedisStore(cluster_client), prefix, cluster_client)

    async def forget(self, store: CacheStore, token: str) -> None:
        await cast("PrefixedCache", store).forget(token)


async def test_a_value_and_its_tokens_run_out_on_the_server_too(
    redis_client: Redis, prefix: str
) -> None:
    store = RedisStore(redis_client, token_ttl=3600)
    key, token = f"{{{prefix}}}:c:a", f"{{{prefix}}}:t"
    await store.read(key, [token], now=None)
    assert 3_590_000 < await redis_client.pttl(token) <= 3_600_000
    await store.write(key, b"value", tokens=[token], seen=None, ttl=30.0, now=None)
    assert 29_000 < await redis_client.pttl(key) <= 30_000
    await store.write(key, b"value", tokens=[token], seen=None, ttl=7200.0, now=None)
    assert await redis_client.pttl(token) > 7_200_000  # a token outlives what is under it


async def test_a_value_outlives_its_time_on_the_server_when_the_caller_brings_a_clock(
    redis_client: Redis, prefix: str
) -> None:
    store = RedisStore(redis_client)
    key, token = f"{{{prefix}}}:c:a", f"{{{prefix}}}:t"
    await store.write(key, b"value", tokens=[token], seen=None, ttl=1.0, now=1000.0)
    assert 60_000 < await redis_client.pttl(key) <= 61_000
    entry, _ = await store.read(key, [token], now=1001.0)
    assert entry is None  # the time it was given is what decides


async def test_a_sweep_removes_thousands_under_a_prefix_and_nothing_else(
    redis_client: Redis, prefix: str
) -> None:
    store = RedisStore(redis_client)
    token = f"{{{prefix}}}:t"
    for number in range(1203):
        await store.write(
            f"{{{prefix}}}:c:user:{number}", b"v", tokens=[token], seen=None, ttl=60.0, now=None
        )
    for name in ("c:users:1", "c:team:1", "x:c:user:1", "c:use[r]:1"):
        await store.write(
            f"{{{prefix}}}:{name}", b"v", tokens=[token], seen=None, ttl=60.0, now=None
        )
    assert await store.sweep(f"{{{prefix}}}:c:user:") == 1203
    assert await store.sweep(f"{{{prefix}}}:c:user:") == 0
    assert await store.sweep(f"{{{prefix}}}:c:use[r]:") == 1  # a prefix is not a pattern
    assert await store.sweep(f"{{{prefix}}}:c:") == 2
    assert await redis_client.exists(token) == 1  # which a sweep of values leaves alone
    assert await store.sweep(f"{{{prefix}}}:x:") == 1


async def test_on_a_cluster_tokens_in_other_slots_are_read_and_checked_all_the_same(
    cluster_client: RedisCluster, prefix: str
) -> None:
    store = RedisStore(cluster_client)
    key = f"{prefix}:c:{{user:1}}:profile"
    tokens = [
        f"{prefix}:t",
        f"{prefix}:t:user",
        f"{prefix}:t:{{user:1}}",
        f"{prefix}:t:{{user:1}}:p",
    ]
    _, saw = await store.read(key, tokens, now=None)
    assert len(set(saw)) == 4
    assert await store.write(key, b"value", tokens=tokens, seen=saw, ttl=60.0, now=None)
    entry, current = await store.read(key, tokens, now=None)
    assert entry is not None
    assert entry.tokens == current == saw
    for index, name in enumerate(tokens):  # each of the four makes the value stale
        await store.replace(name)
        entry, current = await store.read(key, tokens, now=None)
        assert entry is not None
        assert entry.tokens != current
        assert not await store.write(key, b"late", tokens=tokens, seen=saw, ttl=60.0, now=None)
        assert await store.write(key, b"value", tokens=tokens, seen=None, ttl=60.0, now=None)
        entry, saw = await store.read(key, tokens, now=None)
        assert entry is not None
        assert entry.tokens == saw, index
    assert await cluster_client.pttl(tokens[0]) > 60_000


async def test_on_a_cluster_a_token_in_another_slot_can_be_renewed_with_a_write_or_a_removal(
    cluster_client: RedisCluster, prefix: str
) -> None:
    store = RedisStore(cluster_client)
    key, far = f"{prefix}:c:{{user:1}}:profile", f"{prefix}:t:elsewhere"
    _, (before,) = await store.read(key, [far], now=None)
    assert await store.write(key, b"v", tokens=[far], seen=None, ttl=60.0, now=None, renew=far)
    entry, (after,) = await store.read(key, [far], now=None)
    assert entry is not None
    assert entry.tokens == (after,)
    assert after != before
    await store.remove(key, renew=far)
    entry, (last,) = await store.read(key, [far], now=None)
    assert entry is None
    assert last != after


async def test_a_client_that_decodes_replies_can_keep_text(prefix: str) -> None:
    client = Redis.from_url(address("redis8", SERVERS["redis8"]), decode_responses=True)  # pyright: ignore[reportUnknownMemberType]
    try:
        store = RedisStore(client)
        key, token = f"{{{prefix}}}:c:a", f"{{{prefix}}}:t"
        await store.write(key, b'{"name":"Ada"}', tokens=[token], seen=None, ttl=60.0, now=None)
        entry, current = await store.read(key, [token], now=None)
        assert entry is not None
        assert entry.value == b'{"name":"Ada"}'
        assert entry.tokens == current
    finally:
        await client.aclose()


@pytest.mark.parametrize("token_ttl", [0, -1, float("inf"), float("nan")])
def test_a_tokens_life_is_more_than_nothing_and_not_for_ever(
    redis_client: Redis, token_ttl: float
) -> None:
    with pytest.raises(ValueError, match="token_ttl must be more than zero and finite"):
        RedisStore(redis_client, token_ttl=token_ttl)


@pytest.mark.parametrize("token_ttl", ["3600", True, None])
def test_a_tokens_life_is_a_number(redis_client: Redis, token_ttl: object) -> None:
    with pytest.raises(TypeError, match="token_ttl must be a number of seconds"):
        RedisStore(redis_client, token_ttl=token_ttl)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]


class Odd:
    """A server that answers the cache's script with something the script never gives."""

    cluster = False

    async def script(self, name: str, keys: Sequence[str], args: Sequence[str | bytes]) -> object:
        return "OK"

    async def command(self, *args: str | bytes) -> object:
        raise AssertionError

    def scan(self, match: str, count: int) -> AsyncIterator[object]:
        raise AssertionError


async def test_a_reply_that_is_not_the_scripts_is_an_error_and_not_a_value() -> None:
    # Something between the store and the server, or a script of the same name that
    # is not ours. Whatever it was, it must not be taken for a cached value.
    cache = RedisCache(Odd(), 3600)
    with pytest.raises(TypeError, match="reply was not what the cache's script gives: str"):
        await cache.read("c:a", ["t"], None)
