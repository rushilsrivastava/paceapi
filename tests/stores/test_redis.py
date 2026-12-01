"""The Redis store, against real servers."""

from typing import cast

import pytest
from redis.asyncio import Redis, RedisCluster, from_url
from redis.exceptions import RedisClusterException

from paceapi.ratelimit.algorithms import FixedWindow, SlidingWindow, TokenBucket
from paceapi.rates import Rate
from paceapi.stores.limiting import Algorithm, Bucket, LimiterStore
from paceapi.stores.redis import RedisStore
from tests.stores.conformance import FW, LimiterStoreContract, Probe
from tests.stores.servers import SERVERS, Counting, Plain, Prefixed, address

pytestmark = pytest.mark.anyio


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


async def test_a_key_outlives_its_state_when_the_caller_brings_its_own_clock(
    store: Prefixed, redis_client: Redis
) -> None:
    # A test that holds time still can take longer than the state lasts on its own
    # clock. The expiry inside the value decides, so the key is kept a minute more.
    for name, algorithm in (("built-in", FW), ("custom", Probe(keep=5.0))):
        await store.apply([Bucket(name, algorithm, Rate(1, 5.0))], cost=1, force=False, now=0.0)
        assert 64_000 < await redis_client.pttl(store.key(name)) <= 65_000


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


@pytest.mark.parametrize("algorithm", [FW, Plain(FW)], ids=["in Redis", "in Python"])
async def test_a_value_paceapi_did_not_write_is_treated_as_nothing(
    algorithm: Algorithm, store: Prefixed, redis_client: Redis
) -> None:
    key, bucket = store.key("k"), Bucket("k", algorithm, Rate(2, 60.0))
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
        self.writes = 0

    async def evalsha(self, sha: str, numkeys: int, *keys_and_args: str | bytes) -> object:
        writing = len(keys_and_args) > numkeys  # a read is given keys and nothing else
        if writing:
            self.writes += 1
        if writing and self.left:
            self.left -= 1
            # A different time each round, so that what is stored really changes.
            moment = float(self.left)
            await self._other.apply([self._bucket], cost=1, force=False, now=moment)
        return cast("object", await self._client.evalsha(sha, numkeys, *keys_and_args))

    async def eval(self, script: str, numkeys: int, *keys_and_args: str | bytes) -> object:
        return cast("object", await self._client.eval(script, numkeys, *keys_and_args))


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
    assert meddling.writes == 21  # twenty lost races, and the one that got through


@pytest.mark.parametrize(
    "algorithm",
    [FixedWindow(), SlidingWindow(), TokenBucket()],
    ids=lambda algorithm: algorithm.name,
)
async def test_a_built_in_algorithm_costs_one_round_trip_however_many_rates(
    algorithm: Algorithm, redis_client: Redis, prefix: str
) -> None:
    counting = Counting(redis_client)
    store = Prefixed(RedisStore(counting.as_client()), prefix)
    buckets = [Bucket(name, algorithm, Rate(5, 60.0)) for name in ("a", "b", "c")]
    await store.apply(buckets, cost=1, force=False, now=None)  # the script is known from here on
    counting.round_trips = 0
    decisions = await store.apply(buckets, cost=1, force=False, now=None)
    assert [decision.remaining for decision in decisions] == [3, 3, 3]
    assert counting.round_trips == 1


async def test_a_built_in_and_a_custom_algorithm_in_one_call_still_stand_or_fall_together(
    store: Prefixed,
) -> None:
    tight = Bucket("tight", FW, Rate(1, 60.0))
    probe = Bucket("probe", Probe(keep=60.0), Rate(1, 60.0))
    await store.apply([tight, probe], cost=1, force=False, now=0.0)
    denied = await store.apply([tight, probe], cost=1, force=False, now=1.0)
    assert [decision.allowed for decision in denied] == [False, True]
    (seen,) = await store.apply(
        [Bucket("probe", Probe(keep=0.0), Rate(1, 60.0))], cost=0, force=False, now=2.0
    )
    assert (
        seen.remaining == 1
    )  # the probe's state is from the first call; the denied one wrote nothing


@pytest.mark.parametrize("algorithm", [FW, Plain(FW)], ids=["in Redis", "in Python"])
async def test_a_client_that_decodes_replies_works_the_same(
    algorithm: Algorithm, redis_client: Redis, request: pytest.FixtureRequest, prefix: str
) -> None:
    # Many apps create their client with decode_responses=True, and then replies are text.
    server = request.node.callspec.params["redis_client"]
    decoding = from_url(address(server, SERVERS[server]), decode_responses=True)
    try:
        store = Prefixed(RedisStore(decoding), prefix)
        bucket = Bucket("k", algorithm, Rate(2, 60.0))
        taken = [(await store.apply([bucket], cost=1, force=False, now=None))[0] for _ in range(3)]
    finally:
        await decoding.aclose()
    assert [decision.allowed for decision in taken] == [True, True, False]
    assert [decision.remaining for decision in taken] == [1, 0, 0]
