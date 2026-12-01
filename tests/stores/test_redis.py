"""The Redis store, against real servers."""

import asyncio
import logging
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

TB = TokenBucket()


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
    marker, *numbers = stored.split()
    assert marker == b"p1"
    expires_at, seen = (float(number) for number in numbers)
    assert abs(seen - float(seconds)) < 2
    assert expires_at == pytest.approx(seen + 60.0)


@pytest.mark.parametrize("algorithm", [FW, Plain(FW)], ids=["in Redis", "in Python"])
async def test_a_value_paceapi_did_not_write_is_treated_as_nothing(
    algorithm: Algorithm, store: Prefixed, redis_client: Redis
) -> None:
    key, bucket = store.key("k"), Bucket("k", algorithm, Rate(2, 60.0))
    for foreign in ("something else entirely", "", "12", "12 0 1", "p1", "p1 soon 0 1", b"\xff"):
        await redis_client.eval("redis.call('SET', KEYS[1], ARGV[1])", 1, key, foreign)
        (decision,) = await store.apply([bucket], cost=1, force=False, now=0.0)
        assert (decision.allowed, decision.remaining) == (True, 1)


@pytest.mark.parametrize("stored", ["p1 99999999999", "p1 99999999999 7", "p1 99999999999 1 2 3 4"])
async def test_state_with_the_wrong_number_of_fields_is_treated_as_nothing(
    stored: str, store: Prefixed, redis_client: Redis
) -> None:
    # Written in paceapi's own format, but not a fixed window's two numbers.
    key = store.key("k")
    await redis_client.eval("redis.call('SET', KEYS[1], ARGV[1])", 1, key, stored)
    (decision,) = await store.apply([Bucket("k", FW, Rate(2, 60.0))], cost=1, force=False, now=0.0)
    assert (decision.allowed, decision.remaining) == (True, 1)


class Forgetful:
    """A client whose server has forgotten the script the first time it is asked.

    It asks the real server for a script that does not exist, so the error is
    the server's own, and no other test loses its scripts.
    """

    def __init__(self, client: Redis) -> None:
        self._client = client
        self.asked: list[str] = []

    async def evalsha(self, sha: str, numkeys: int, *keys_and_args: str | bytes) -> object:
        self.asked.append("evalsha")
        known = sha if len(self.asked) > 1 else "0" * 40
        return cast("object", await self._client.evalsha(known, numkeys, *keys_and_args))

    async def eval(self, script: str, numkeys: int, *keys_and_args: str | bytes) -> object:
        self.asked.append("eval")
        return cast("object", await self._client.eval(script, numkeys, *keys_and_args))


async def test_the_store_recovers_when_the_server_forgets_its_scripts(
    redis_client: Redis, prefix: str
) -> None:
    forgetful = Forgetful(redis_client)
    store = Prefixed(RedisStore(cast("Redis", forgetful)), prefix)
    bucket = Bucket("k", FW, Rate(5, 60.0))
    first = await store.apply([bucket], cost=1, force=False, now=0.0)
    second = await store.apply([bucket], cost=1, force=False, now=0.0)
    assert [first[0].remaining, second[0].remaining] == [4, 3]
    assert forgetful.asked == ["evalsha", "eval", "evalsha"]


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
    meddling = Meddling(redis_client, store, bucket, times=5)
    racing = Prefixed(RedisStore(cast("Redis", meddling)), prefix)
    (decision,) = await racing.apply([bucket], cost=1, force=False, now=0.0)
    assert decision.allowed
    assert decision.remaining == 1  # it saw the other caller's state in the end
    assert meddling.left == 0
    assert meddling.writes == 6  # five lost races, and the one that got through


async def test_a_key_that_never_stops_changing_is_treated_as_over_the_limit(
    store: Prefixed, redis_client: Redis, prefix: str
) -> None:
    # Giving up must not let the request through uncounted, and must not go on forever.
    bucket = Bucket("k", Probe(keep=60.0), Rate(1, 60.0))
    meddling = Meddling(redis_client, store, bucket, times=10_000)
    racing = Prefixed(RedisStore(cast("Redis", meddling)), prefix)
    (decision,) = await asyncio.wait_for(
        racing.apply([bucket], cost=1, force=False, now=0.0), timeout=20
    )
    assert not decision.allowed
    assert decision.retry_after > 0
    assert 8 <= meddling.writes <= 64


async def test_callers_in_one_process_take_turns_at_a_key_instead_of_racing(
    redis_client: Redis, prefix: str
) -> None:
    # Racing costs every loser another read and write. A hundred callers who queue
    # cost two round trips each, with a little room for the scripts being loaded.
    counting = Counting(redis_client)
    store = Prefixed(RedisStore(counting.as_client()), prefix)
    bucket = Bucket("hot", Plain(FW), Rate(1_000, 3600.0))
    results = await asyncio.gather(
        *(store.apply([bucket], cost=1, force=False, now=0.0) for _ in range(100))
    )
    assert sum(decisions[0].allowed for decisions in results) == 100
    assert counting.round_trips <= 2 * 100 + 4


async def test_a_value_the_client_cannot_read_back_exactly_does_not_trap_the_store(
    redis_client: Redis, request: pytest.FixtureRequest, prefix: str
) -> None:
    # A client that decodes replies and replaces bytes it cannot decode never sees the
    # stored value as it is, so "write only if it still equals what I read" cannot be
    # a comparison of values.
    server = request.node.callspec.params["redis_client"]
    lossy = from_url(
        address(server, SERVERS[server]), decode_responses=True, encoding_errors="replace"
    )
    try:
        store = Prefixed(RedisStore(lossy), prefix)
        await redis_client.eval(
            "redis.call('SET', KEYS[1], ARGV[1])", 1, store.key("k"), b"\xff\xfe"
        )
        bucket = Bucket("k", Plain(FW), Rate(2, 60.0))
        (decision,) = await asyncio.wait_for(
            store.apply([bucket], cost=1, force=False, now=0.0), timeout=10
        )
    finally:
        await lossy.aclose()
    assert (decision.allowed, decision.remaining) == (True, 1)


@pytest.mark.parametrize("algorithm", [FW, Plain(FW)], ids=["in Redis", "in Python"])
async def test_a_burst_larger_than_the_connection_pool_waits_its_turn(
    algorithm: Algorithm, redis_client: Redis, request: pytest.FixtureRequest, prefix: str
) -> None:
    # redis-py's pool raises when it runs out. If the store let that happen, the limiter
    # would treat it as a failure and, by default, let the burst through uncounted.
    server = request.node.callspec.params["redis_client"]
    small = from_url(address(server, SERVERS[server]), max_connections=4)
    try:
        store = Prefixed(RedisStore(small), prefix)
        bucket = Bucket("hot", algorithm, Rate(10, 3600.0))
        results = await asyncio.gather(
            *(store.apply([bucket], cost=1, force=False, now=0.0) for _ in range(100))
        )
    finally:
        await small.aclose()
    assert sum(decisions[0].allowed for decisions in results) == 10


async def test_a_burst_over_many_keys_with_an_algorithm_of_ones_own_stays_inside_the_pool(
    redis_client: Redis, request: pytest.FixtureRequest, prefix: str
) -> None:
    # Taking turns at a key does not help here: every caller has a key to itself.
    server = request.node.callspec.params["redis_client"]
    small = from_url(address(server, SERVERS[server]), max_connections=4)
    try:
        store = Prefixed(RedisStore(small), prefix)
        results = await asyncio.gather(
            *(
                store.apply(
                    [Bucket(f"caller-{n}", Plain(FW), Rate(10, 3600.0))],
                    cost=1,
                    force=False,
                    now=0.0,
                )
                for n in range(100)
            )
        )
    finally:
        await small.aclose()
    assert all(decisions[0].allowed for decisions in results)


async def test_a_cost_given_as_true_counts_as_one(store: Prefixed) -> None:
    # A cost dependency can return a bool, and the memory store counts True as 1.
    bucket = Bucket("k", FW, Rate(3, 60.0))
    (decision,) = await store.apply([bucket], cost=True, force=False, now=0.0)
    assert (decision.allowed, decision.remaining) == (True, 2)


@pytest.mark.parametrize(
    "algorithm",
    [FixedWindow(), SlidingWindow(), TokenBucket()],
    ids=lambda algorithm: algorithm.name,
)
async def test_a_built_in_key_lives_as_long_as_its_state_on_the_servers_clock(
    algorithm: Algorithm, store: Prefixed, redis_client: Redis
) -> None:
    # The scripted path with no time given: the one every production request takes.
    (decision,) = await store.apply(
        [Bucket("k", algorithm, Rate(1, 3600.0))], cost=1, force=False, now=None
    )
    assert decision.reset_after > 1
    assert abs(await redis_client.pttl(store.key("k")) - decision.reset_after * 1000) < 500


async def server_time(client: Redis) -> float:
    seconds, micros = cast("tuple[bytes, bytes]", await client.eval("return redis.call('TIME')", 0))
    return float(seconds) + float(micros) / 1_000_000


async def test_the_script_reads_the_servers_clock_to_the_microsecond(
    store: Prefixed, redis_client: Redis
) -> None:
    # A token bucket stores the time it was last filled. With whole seconds only, a
    # rate of ten a second would be wrong by up to its entire period.
    before = await server_time(redis_client)
    await store.apply([Bucket("k", TokenBucket(), Rate(5, 3600.0))], cost=1, force=False, now=None)
    after = await server_time(redis_client)
    stored = await redis_client.get(store.key("k"))
    assert stored is not None
    _, _, _, updated = stored.split()
    assert before <= float(updated) <= after
    assert after - before < 1  # so a whole-second clock could not land in between by luck
    assert float(updated) != int(float(updated))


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
    await store.apply(buckets, cost=1, force=False, now=0.0)  # the script is known from here on
    counting.round_trips = 0
    decisions = await store.apply(buckets, cost=1, force=False, now=0.0)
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
        taken = [(await store.apply([bucket], cost=1, force=False, now=0.0))[0] for _ in range(3)]
    finally:
        await decoding.aclose()
    assert [decision.allowed for decision in taken] == [True, True, False]
    assert [decision.remaining for decision in taken] == [1, 0, 0]


def named(prefix: str, name: str, algorithm: Algorithm, rate: Rate) -> Bucket:
    """A bucket whose key no other test uses, for a store that is not wrapped."""
    return Bucket(f"{{{prefix}}}:{name}", algorithm, rate)


async def test_a_turn_is_a_place_in_line_that_is_kept_until_it_is_given_up(
    redis_client: Redis, request: pytest.FixtureRequest, prefix: str
) -> None:
    server = request.node.callspec.params["redis_client"]
    small = from_url(address(server, SERVERS[server]), max_connections=2)  # room for one call
    try:
        store = RedisStore(small)
        first = named(prefix, "first", FW, Rate(5, 60.0))
        second = named(prefix, "second", FW, Rate(5, 60.0))
        async with store.turn([first]) as ready:
            behind = asyncio.ensure_future(store.apply([second], cost=1, force=False, now=0.0))
            await asyncio.sleep(0.05)
            assert not behind.done()  # it is waiting in line
            # The one whose turn it is does not wait again, however long it took to get here.
            (decision,) = await asyncio.wait_for(
                ready.apply([first], cost=1, force=False, now=0.0), timeout=5
            )
            assert decision.remaining == 4
            assert not behind.done()
        (after,) = await asyncio.wait_for(behind, timeout=5)
        assert after.remaining == 4
    finally:
        await small.aclose()


async def test_with_an_algorithm_of_their_own_callers_wait_in_line_for_their_key(
    redis_client: Redis, prefix: str
) -> None:
    store = RedisStore(redis_client)
    hot = named(prefix, "hot", Plain(FW), Rate(5, 60.0))
    other = named(prefix, "other", Plain(FW), Rate(5, 60.0))
    async with store.turn([hot]):
        same_key = asyncio.ensure_future(store.apply([hot], cost=1, force=False, now=0.0))
        (elsewhere,) = await asyncio.wait_for(
            store.apply([other], cost=1, force=False, now=0.0), timeout=5
        )
        await asyncio.sleep(0.05)
        assert elsewhere.remaining == 4  # another key is not held up
        assert not same_key.done()  # the same key is
    (decision,) = await asyncio.wait_for(same_key, timeout=5)
    assert decision.remaining == 4


async def test_callers_waiting_for_a_key_hold_no_place_in_the_pool_meanwhile(
    redis_client: Redis, request: pytest.FixtureRequest, prefix: str
) -> None:
    server = request.node.callspec.params["redis_client"]
    small = from_url(address(server, SERVERS[server]), max_connections=4)  # two calls at a time
    try:
        store = RedisStore(small)
        hot = named(prefix, "hot", Plain(FW), Rate(100, 60.0))
        other = named(prefix, "other", Plain(FW), Rate(100, 60.0))
        async with store.turn([hot]):  # the key, and one of the two places
            waiting = [
                asyncio.ensure_future(store.apply([hot], cost=1, force=False, now=0.0))
                for _ in range(3)
            ]
            await asyncio.sleep(0.02)
            # Were the three to take a place each before their turn at the key, one busy
            # key would leave no place for anyone else.
            (elsewhere,) = await asyncio.wait_for(
                store.apply([other], cost=1, force=False, now=0.0), timeout=5
            )
            assert elsewhere.remaining == 99
        await asyncio.wait_for(asyncio.gather(*waiting), timeout=5)
    finally:
        await small.aclose()


@pytest.mark.parametrize("algorithm", [FW, Plain(FW)], ids=["in Redis", "in Python"])
async def test_giving_up_a_wait_in_line_costs_nobody_their_place(
    algorithm: Algorithm, redis_client: Redis, request: pytest.FixtureRequest, prefix: str
) -> None:
    server = request.node.callspec.params["redis_client"]
    small = from_url(address(server, SERVERS[server]), max_connections=2)
    try:
        store = RedisStore(small)
        bucket = named(prefix, "k", algorithm, Rate(100, 60.0))
        async with store.turn([bucket]):
            waiting = [
                asyncio.ensure_future(store.apply([bucket], cost=1, force=False, now=0.0))
                for _ in range(6)
            ]
            await asyncio.sleep(0.02)
            for request_ in waiting[::2]:
                request_.cancel()
        answered = await asyncio.wait_for(
            asyncio.gather(*waiting, return_exceptions=True), timeout=5
        )
        counted = [reply for reply in answered if not isinstance(reply, BaseException)]
        assert len(counted) == 3
        # The line is as it was: the next caller gets its turn at once, and nothing is owed.
        (decision,) = await asyncio.wait_for(
            store.apply([bucket], cost=1, force=False, now=0.0), timeout=5
        )
        assert decision.remaining == 100 - 4
    finally:
        await small.aclose()


async def test_a_forced_cost_is_counted_however_often_its_key_changes(
    store: Prefixed, redis_client: Redis, prefix: str
) -> None:
    # Forced means counted. Giving up after so many lost races would drop a cost for work
    # that has already been done.
    bucket = Bucket("k", Probe(keep=60.0), Rate(1, 60.0))
    meddling = Meddling(redis_client, store, bucket, times=40)
    racing = Prefixed(RedisStore(cast("Redis", meddling)), prefix)
    (decision,) = await asyncio.wait_for(
        racing.apply([bucket], cost=1, force=True, now=0.0), timeout=20
    )
    assert decision.allowed
    assert meddling.left == 0
    assert meddling.writes == 41  # forty lost races, more than an unforced cost is given


async def test_giving_up_on_a_key_is_logged_but_not_for_every_request(
    store: Prefixed, redis_client: Redis, prefix: str, caplog: pytest.LogCaptureFixture
) -> None:
    bucket = Bucket("k", Probe(keep=60.0), Rate(1, 60.0))
    meddling = Meddling(redis_client, store, bucket, times=10_000)
    racing = Prefixed(RedisStore(cast("Redis", meddling)), prefix)
    with caplog.at_level(logging.INFO, logger="paceapi"):
        for _ in range(2):
            (decision,) = await asyncio.wait_for(
                racing.apply([bucket], cost=1, force=False, now=0.0), timeout=20
            )
            assert not decision.allowed
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert "answered as over the limit" in caplog.records[0].getMessage()


@pytest.mark.parametrize("algorithm", [TB, Plain(TB)], ids=["in Redis", "in Python"])
async def test_a_debt_too_long_for_redis_to_time_is_remembered_all_the_same(
    algorithm: Algorithm, store: Prefixed, redis_client: Redis
) -> None:
    # Two forced costs this large take longer to pay off than Redis can express as a
    # lifetime. Refusing them would be a store failure, and those let requests through.
    bucket = Bucket("k", algorithm, Rate(100, 60.0))
    for _ in range(2):
        (forced,) = await store.apply([bucket], cost=2**53, force=True, now=None)
        assert not forced.allowed
    (after,) = await store.apply([bucket], cost=1, force=False, now=None)
    assert not after.allowed
    century = 100 * 366 * 24 * 3600 * 1000
    assert century / 2 < await redis_client.pttl(store.key("k")) <= century


@pytest.mark.parametrize("algorithm", [FW, Plain(FW)], ids=["in Redis", "in Python"])
async def test_a_period_longer_than_redis_can_time_still_counts(
    algorithm: Algorithm, store: Prefixed
) -> None:
    bucket = Bucket("k", algorithm, Rate(2, 1e18))
    taken = [(await store.apply([bucket], cost=1, force=False, now=None))[0] for _ in range(3)]
    assert [decision.allowed for decision in taken] == [True, True, False]
