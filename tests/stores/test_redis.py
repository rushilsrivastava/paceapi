"""The Redis store, against real servers."""

from collections.abc import Sequence
from typing import cast

import pytest
from redis.asyncio import Redis, RedisCluster
from redis.exceptions import RedisClusterException

from paceapi.rates import Rate
from paceapi.stores.limiting import Bucket, Decision, LimiterStore
from paceapi.stores.redis import RedisStore
from tests.stores.conformance import FW, LimiterStoreContract, Probe

pytestmark = pytest.mark.anyio


class Prefixed:
    """A store whose keys no other test uses, so tests can share a server.

    The prefix is a hash tag, so the keys of one call also share a slot on
    the cluster, as the limiter's own keys do.
    """

    def __init__(self, inner: LimiterStore, prefix: str) -> None:
        self._inner = inner
        self._prefix = prefix

    def key(self, name: str) -> str:
        return f"{{{self._prefix}}}:{name}"

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        renamed = [Bucket(self.key(b.key), b.algorithm, b.rate) for b in buckets]
        return await self._inner.apply(renamed, cost=cost, force=force, now=now)


async def test_each_server_answers(redis_client: Redis, prefix: str) -> None:
    assert await redis_client.eval("return ARGV[1]", 0, prefix) == prefix.encode()


async def test_the_cluster_enforces_one_slot_per_command(
    cluster_client: RedisCluster, prefix: str
) -> None:
    # Keys in different slots cannot be used by one script. That is the rule the
    # limiter's bucket keys have to live with, and the reason for their hash tag.
    script = "return #KEYS"
    apart = [f"{prefix}:a", f"{prefix}:b", f"{prefix}:c", f"{prefix}:d"]
    together = [f"{{{prefix}}}:a", f"{{{prefix}}}:b", f"{{{prefix}}}:c", f"{{{prefix}}}:d"]
    with pytest.raises(RedisClusterException, match="same key slot"):
        await cluster_client.eval(script, len(apart), *apart)
    assert await cluster_client.eval(script, len(together), *together) == len(together)


class TestRedisStore(LimiterStoreContract):
    @pytest.fixture
    def store(self, redis_client: Redis, prefix: str) -> LimiterStore:
        return Prefixed(RedisStore(redis_client), prefix)


class TestRedisStoreOnACluster(LimiterStoreContract):
    @pytest.fixture
    def store(self, cluster_client: RedisCluster, prefix: str) -> LimiterStore:
        return Prefixed(RedisStore(cluster_client), prefix)


@pytest.fixture
def store(redis_client: Redis, prefix: str) -> Prefixed:
    return Prefixed(RedisStore(redis_client), prefix)


async def test_a_key_lives_only_as_long_as_its_state_means_something(
    store: Prefixed, redis_client: Redis
) -> None:
    bucket = Bucket("k", Probe(keep=5.0), Rate(1, 60.0))
    await store.apply([bucket], cost=1, force=False, now=None)
    assert 4_000 < await redis_client.pttl(store.key("k")) <= 5_000


async def test_state_with_nothing_left_to_remember_leaves_no_key(
    store: Prefixed, redis_client: Redis
) -> None:
    rate = Rate(1, 60.0)
    await store.apply([Bucket("k", Probe(keep=5.0), rate)], cost=1, force=False, now=None)
    assert await redis_client.get(store.key("k")) is not None
    await store.apply([Bucket("k", Probe(keep=0.0), rate)], cost=1, force=False, now=None)
    assert await redis_client.get(store.key("k")) is None


async def test_without_a_time_the_servers_clock_is_used(
    store: Prefixed, redis_client: Redis
) -> None:
    # Probe stores the time it was given, so the stored value shows which clock was read.
    await store.apply([Bucket("k", Probe(keep=60.0), Rate(1, 60.0))], cost=1, force=False, now=None)
    stored = await redis_client.get(store.key("k"))
    assert stored is not None
    seconds, _ = cast(
        "tuple[bytes, bytes]", await redis_client.eval("return redis.call('TIME')", 0)
    )
    expires_at, seen = (float(part) for part in stored.split())
    assert abs(seen - float(seconds)) < 2
    assert expires_at == pytest.approx(seen + 60.0)


async def test_a_value_paceapi_did_not_write_is_treated_as_nothing(
    store: Prefixed, redis_client: Redis
) -> None:
    key, bucket = store.key("k"), Bucket("k", FW, Rate(2, 60.0))
    for foreign in ("something else entirely", "", "12", b"\xff\xfe"):
        await redis_client.eval("redis.call('SET', KEYS[1], ARGV[1])", 1, key, foreign)
        (decision,) = await store.apply([bucket], cost=1, force=False, now=0.0)
        assert (decision.allowed, decision.remaining) == (True, 1)


async def test_the_store_recovers_when_the_server_forgets_its_scripts(
    store: Prefixed, redis_client: Redis
) -> None:
    bucket = Bucket("k", FW, Rate(5, 60.0))
    await store.apply([bucket], cost=1, force=False, now=0.0)
    await redis_client.script_flush()
    (decision,) = await store.apply([bucket], cost=1, force=False, now=0.0)
    assert decision.remaining == 3


async def test_nothing_to_count_against_is_nothing_to_do(store: Prefixed) -> None:
    assert await store.apply([], cost=1, force=False, now=None) == []


class Meddling:
    """A client that lets another caller change the key just after it has been read.

    It passes everything to a real client. Before each of the first `times`
    writes, it has another store count one more against the same bucket, which
    is exactly what a concurrent caller does.
    """

    def __init__(self, client: Redis, other: Prefixed, bucket: Bucket, times: int) -> None:
        self._client = client
        self._other = other
        self._bucket = bucket
        self.left = times
        self.calls = 0

    async def evalsha(self, sha: str, numkeys: int, *keys_and_args: str | bytes) -> object:
        self.calls += 1
        writing = self.calls % 2 == 0  # each attempt is one read, then one write
        if writing and self.left:
            self.left -= 1
            # A different time each round, so that what is stored really changes.
            moment = float(self.left)
            await self._other.apply([self._bucket], cost=1, force=False, now=moment)
        return cast("object", await self._client.evalsha(sha, numkeys, *keys_and_args))


async def test_a_write_that_lost_a_race_is_tried_again_until_it_fits(
    store: Prefixed, redis_client: Redis, prefix: str
) -> None:
    # Probe is not built in, so it goes the read, decide, compare-and-set way.
    bucket = Bucket("k", Probe(keep=60.0), Rate(1, 60.0))
    meddling = Meddling(redis_client, store, bucket, times=20)
    racing = Prefixed(RedisStore(cast("Redis", meddling)), prefix)
    (decision,) = await racing.apply([bucket], cost=1, force=False, now=0.0)
    assert decision.remaining == 1  # it saw the other caller's state in the end
    assert meddling.left == 0
    assert meddling.calls == 2 * 21  # twenty lost races, and the one that got through
