"""The Redis store, as a cache keeps values in it, against real servers."""

import asyncio
import time
from collections.abc import AsyncIterator, Sequence
from typing import cast

import pytest
from redis.asyncio import Redis, RedisCluster

from paceapi.stores._redis_cache import RedisCache, reads_as
from paceapi.stores.caching import CacheStore, LockingStore
from paceapi.stores.redis import RedisStore
from tests.stores.cache_conformance import (
    CacheStoreContract,
    SelectiveSweepingStoreContract,
    SweepingStoreContract,
)
from tests.stores.conftest import decoding
from tests.stores.lock_conformance import LockingStoreContract
from tests.stores.servers import (
    SERVERS,
    Counting,
    PrefixedCache,
    PrefixedLocks,
    address,
)

pytestmark = pytest.mark.anyio


class TestRedisStore(CacheStoreContract, SweepingStoreContract, SelectiveSweepingStoreContract):
    @pytest.fixture
    def store(self, redis_client: Redis, prefix: str) -> CacheStore:
        return PrefixedCache(RedisStore(redis_client), prefix, redis_client)

    async def forget(self, store: CacheStore, token: str) -> None:
        await cast("PrefixedCache", store).forget(token)


class TestRedisStoreOnACluster(
    CacheStoreContract, SweepingStoreContract, SelectiveSweepingStoreContract
):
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


async def test_a_sweep_of_what_is_picked_removes_it_in_batches_and_leaves_the_rest(
    redis_client: Redis, prefix: str
) -> None:
    store = RedisStore(redis_client)
    token = f"{{{prefix}}}:t"
    for number in range(1203):
        await store.write(
            f"{{{prefix}}}:c:user:{number}", b"v", tokens=[token], seen=None, ttl=60.0, now=None
        )

    def odd(key: str) -> bool:
        return int(key.rpartition(":")[2]) % 2 == 1

    assert await store.sweep_if(f"{{{prefix}}}:c:user:", odd) == 601
    assert await store.sweep_if(f"{{{prefix}}}:c:user:", odd) == 0
    assert await store.sweep(f"{{{prefix}}}:c:user:") == 602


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


async def test_a_client_that_decodes_replies_its_own_way_hands_back_what_was_written(
    prefix: str,
) -> None:
    # Told to read replies as Latin-1, a client turns each byte into one character:
    # written back the same way, any bytes at all come back as they went in.
    async with decoding(encoding="latin-1") as client:
        store = RedisStore(client)
        key, token = f"{{{prefix}}}:c:a", f"{{{prefix}}}:t"
        for value in ("Zoë ☕".encode(), b"\x80\x04 a pickle"):
            await store.write(key, value, tokens=[token], seen=None, ttl=60.0, now=None)
            entry, _ = await store.read(key, [token], now=None)
            assert entry is not None
            assert entry.value == value


async def test_a_refused_value_changes_nothing_on_a_cluster_either(prefix: str) -> None:
    # A token in another slot is renewed by a command of its own before the write: not for
    # a value that is going to be refused.
    async with decoding("cluster") as client:
        store = RedisStore(client)
        key, near, far = f"{{{prefix}}}:c:a", f"{{{prefix}}}:t", f"{{{prefix}-elsewhere}}:t"
        _, before = await store.read(key, [far, near], now=None)
        with pytest.raises(ValueError, match="decode_responses=True"):
            await store.write(
                key, b"\x80 not text", tokens=[far, near], seen=None, ttl=60.0, now=None, renew=far
            )
        _, after = await store.read(key, [far, near], now=None)
        assert after == before


def test_something_that_stands_in_for_a_client_is_taken_not_to_decode() -> None:
    assert reads_as(object()) is None
    assert reads_as(Redis(decode_responses=True)) == "utf-8"
    assert reads_as(Redis(decode_responses=True, encoding="latin-1")) == "latin-1"
    assert reads_as(Redis()) is None


async def test_a_client_that_decodes_replies_can_keep_text(prefix: str) -> None:
    async with decoding() as client:
        store = RedisStore(client)
        key, token = f"{{{prefix}}}:c:a", f"{{{prefix}}}:t"
        await store.write(key, b'{"name":"Ada"}', tokens=[token], seen=None, ttl=60.0, now=None)
        entry, current = await store.read(key, [token], now=None)
        assert entry is not None
        assert entry.value == b'{"name":"Ada"}'
        assert entry.tokens == current


@pytest.mark.parametrize("where", ["redis8", "cluster"])
async def test_a_client_that_decodes_replies_is_not_given_what_it_could_never_hand_back(
    where: str, prefix: str
) -> None:
    # Bytes that are not text, as a pickle is or a compressed body. Such a client reads
    # everything as text, so the value would be written, take up room, and fail every read.
    async with decoding(where) as client:
        store = RedisStore(client)
        key, token = f"{{{prefix}}}:c:a", f"{{{prefix}}}:t"
        with pytest.raises(ValueError, match="decode_responses=True") as refused:
            await store.write(
                key, b"\x80\x04 not text", tokens=[token], seen=None, ttl=60.0, now=None
            )
        assert "PickleSerializer" not in str(refused.value)  # it does not guess at the cause
        entry, _ = await store.read(key, [token], now=None)
        assert entry is None  # nothing was written
        # Text is kept as it always was.
        await store.write(key, "é".encode(), tokens=[token], seen=None, ttl=60.0, now=None)
        entry, _ = await store.read(key, [token], now=None)
        assert entry is not None
        assert entry.value == "é".encode()


async def test_a_client_that_decodes_replies_removes_a_value_whatever_is_written_in_its_place(
    prefix: str,
) -> None:
    # A write with no time to live is a removal. What it carries is never kept, so it
    # does not matter that it could not be read back.
    async with decoding() as client:
        store = RedisStore(client)
        key, token = f"{{{prefix}}}:c:a", f"{{{prefix}}}:t"
        for ttl in (0.0, -1.0):
            await store.write(key, b"text", tokens=[token], seen=None, ttl=60.0, now=None)
            await store.write(key, b"\x80 not text", tokens=[token], seen=None, ttl=ttl, now=None)
            entry, _ = await store.read(key, [token], now=None)
            assert entry is None


@pytest.mark.parametrize("token_ttl", [0, -1, float("inf"), float("nan")])
def test_a_tokens_life_is_more_than_nothing_and_not_for_ever(
    redis_client: Redis, token_ttl: float
) -> None:
    with pytest.raises(ValueError, match="token_ttl must be more than zero and finite"):
        RedisStore(redis_client, token_ttl=token_ttl)


@pytest.mark.parametrize("token_ttl", ["3600", True, None])
def test_a_tokens_life_is_a_number(redis_client: Redis, token_ttl: object) -> None:
    with pytest.raises(TypeError, match="token_ttl must be a number of seconds"):
        RedisStore(redis_client, token_ttl=token_ttl)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


class Odd:
    """A server that answers the cache's script with something the script never gives."""

    cluster = False
    reads_as = None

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


async def test_a_burst_of_calls_waits_for_room_in_the_clients_pool(prefix: str) -> None:
    # A pool that is full raises. The store has a line for a limiter's calls, and a
    # cache's have to stand in it too.
    client = Redis.from_url(address("redis8", SERVERS["redis8"]), max_connections=4)  # pyright: ignore[reportUnknownMemberType]
    try:
        store = RedisStore(client)
        key, token = f"{{{prefix}}}:c:a", f"{{{prefix}}}:t"
        await store.write(key, b"value", tokens=[token], seen=None, ttl=60.0, now=None)
        read = await asyncio.gather(*(store.read(key, [token], now=None) for _ in range(200)))
        assert all(entry is not None for entry, _ in read)
        await asyncio.gather(*(store.replace(f"{token}:{n}") for n in range(200)))
        kept = await asyncio.gather(
            *(
                store.write(f"{key}:{n}", b"v", tokens=[token], seen=None, ttl=60.0, now=None)
                for n in range(200)
            )
        )
        assert all(kept)
        await asyncio.gather(*(store.remove(f"{key}:{n}") for n in range(200)))
        assert await store.sweep(f"{{{prefix}}}:c:") == 1
    finally:
        await client.aclose()


async def test_a_token_made_by_a_read_is_soon_gone_and_one_under_a_value_outlives_it(
    redis_client: Redis, prefix: str
) -> None:
    # Asking for something that was never cached makes its tokens. Kept for long, the
    # tokens of every id anyone ever asked about would fill the server.
    store = RedisStore(redis_client)
    key, tokens = f"{{{prefix}}}:c:a", [f"{{{prefix}}}:t", f"{{{prefix}}}:t:a"]
    await store.read(key, tokens, now=None)
    for token in tokens:
        assert 0 < await redis_client.pttl(token) <= 300_000
    await store.write(key, b"value", tokens=tokens, seen=None, ttl=3600.0, now=None)
    for token in tokens:
        assert await redis_client.pttl(token) > 3_600_000


async def test_every_token_is_made_to_run_out(redis_client: Redis, prefix: str) -> None:
    store = RedisStore(redis_client, token_ttl=600)
    key = f"{{{prefix}}}:c:a"
    made = {
        "by a write": f"{{{prefix}}}:t:1",
        "by a renewal with a write": f"{{{prefix}}}:t:2",
        "by a renewal with a removal": f"{{{prefix}}}:t:3",
        "by a replacement": f"{{{prefix}}}:t:4",
    }
    await store.write(key, b"v", tokens=[made["by a write"]], seen=None, ttl=1.0, now=None)
    renewed = made["by a renewal with a write"]
    await store.write(key, b"v", tokens=[renewed], seen=None, ttl=1.0, now=None, renew=renewed)
    await store.remove(key, renew=made["by a renewal with a removal"])
    await store.replace(made["by a replacement"])
    for how, token in made.items():
        assert 0 < await redis_client.pttl(token) <= 600_000, how


async def test_on_a_cluster_a_token_in_another_slot_is_made_to_run_out_and_to_outlive_its_values(
    cluster_client: RedisCluster, prefix: str
) -> None:
    store = RedisStore(cluster_client, token_ttl=5)
    key, far = f"{prefix}:c:{{user:1}}:profile", f"{prefix}:t:elsewhere"
    await store.read(key, [far], now=None)
    assert 0 < await cluster_client.pttl(far) <= 5_000
    await store.write(key, b"v", tokens=[far], seen=None, ttl=600.0, now=None)
    assert await cluster_client.pttl(far) > 600_000
    await store.write(key, b"v", tokens=[far], seen=None, ttl=1.0, now=None)
    assert await cluster_client.pttl(far) > 600_000  # and a shorter value does not cut it short


async def test_on_one_server_each_call_is_one_round_trip(redis_client: Redis, prefix: str) -> None:
    counting = Counting(redis_client)
    store = RedisStore(counting.as_client())
    key = f"{prefix}:c:{{user:1}}:profile"
    tokens = [
        f"{prefix}:t",
        f"{prefix}:t:user",
        f"{prefix}:t:{{user:1}}",
        f"{prefix}:t:{{user:1}}:p",
    ]
    await store.read(key, tokens, now=None)  # which loads the script, as a first call does
    counting.round_trips = 0
    _, saw = await store.read(key, tokens, now=None)
    assert counting.round_trips == 1
    await store.write(key, b"v", tokens=tokens, seen=saw, ttl=60.0, now=None)
    assert counting.round_trips == 2
    await store.write(key, b"v", tokens=tokens, seen=None, ttl=60.0, now=None, renew=tokens[3])
    assert counting.round_trips == 3
    await store.remove(key, renew=tokens[3])
    assert counting.round_trips == 4
    await store.replace(tokens[0])
    assert counting.round_trips == 5


async def test_the_servers_clock_is_read_to_the_microsecond(
    redis_client: Redis, prefix: str
) -> None:
    store = RedisStore(redis_client)
    key, token = f"{{{prefix}}}:c:a", f"{{{prefix}}}:t"
    await store.write(key, b"value", tokens=[token], seen=None, ttl=60.0, now=None)
    entry, _ = await store.read(key, [token], now=time.time())  # this machine's clock
    assert entry is not None
    assert 55 < entry.expires_in < 65  # the two clocks agree to within a few seconds


async def test_a_time_to_live_longer_than_the_server_can_count_is_kept_as_long_as_it_can_be(
    redis_client: Redis, prefix: str
) -> None:
    store = RedisStore(redis_client)
    key, token = f"{{{prefix}}}:c:a", f"{{{prefix}}}:t"
    assert await store.write(key, b"value", tokens=[token], seen=None, ttl=1e18, now=None)
    assert await redis_client.pttl(key) > 0  # not kept for ever, and not refused half done
    entry, _ = await store.read(key, [token], now=None)
    assert entry is not None


async def test_something_else_at_a_values_key_is_nothing_and_is_replaced(
    redis_client: Redis, prefix: str
) -> None:
    store = RedisStore(redis_client)
    key, token = f"{{{prefix}}}:c:a", f"{{{prefix}}}:t"
    await redis_client.set(key, "not a cached value")
    entry, saw = await store.read(key, [token], now=None)
    assert entry is None
    assert await store.write(key, b"value", tokens=[token], seen=saw, ttl=60.0, now=None)
    entry, _ = await store.read(key, [token], now=None)
    assert entry is not None
    assert entry.value == b"value"


class TestRedisStoreLocks(LockingStoreContract):
    @pytest.fixture
    def locks(self, redis_client: Redis, prefix: str) -> LockingStore:
        return PrefixedLocks(RedisStore(redis_client), prefix)


class TestRedisStoreLocksOnACluster(LockingStoreContract):
    @pytest.fixture
    def locks(self, cluster_client: RedisCluster, prefix: str) -> LockingStore:
        return PrefixedLocks(RedisStore(cluster_client), prefix)


async def test_a_lock_runs_out_on_the_server_and_is_gone_when_it_is_let_go(
    redis_client: Redis, prefix: str
) -> None:
    store = RedisStore(redis_client)
    name = f"{{{prefix}}}:c:a:lock"
    held = await store.acquire(name, ttl=30.0)
    assert held is not None
    assert 29_000 < await redis_client.pttl(name) <= 30_000
    await store.release(name, held)
    assert await redis_client.exists(name) == 0
