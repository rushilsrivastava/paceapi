"""The MongoDB store, against real MongoDB servers."""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

import pytest
from pymongo.asynchronous.database import AsyncDatabase
from starlette.applications import Starlette

from paceapi import Limiter
from paceapi.ratelimit.algorithms import FixedWindow, SlidingWindow, TokenBucket
from paceapi.rates import Rate
from paceapi.stores._mongo_ops import MongoLimiter
from paceapi.stores.limiting import Algorithm, Bucket, LimiterStore
from paceapi.stores.mongodb import MongoStore
from tests.stores.conformance import FW, LimiterStoreContract, Probe
from tests.stores.servers import Prefixed

if TYPE_CHECKING:
    from paceapi.stores._mongo_ops import MongoBackend

pytestmark = pytest.mark.anyio

TB = TokenBucket()


class TestMongoStore(LimiterStoreContract):
    @pytest.fixture
    def store(self, mongo_db: AsyncDatabase[dict[str, object]], prefix: str) -> LimiterStore:
        return Prefixed(MongoStore(mongo_db), prefix)


@pytest.fixture
def store(mongo_db: AsyncDatabase[dict[str, object]], prefix: str) -> Prefixed:
    return Prefixed(MongoStore(mongo_db), prefix)


async def test_nothing_to_count_against_is_nothing_to_do(store: Prefixed) -> None:
    assert await store.apply([], cost=1, force=False, now=None) == []


async def test_ensure_indexes_creates_ttl_indexes_and_is_idempotent(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    store = MongoStore(mongo_db)
    await asyncio.gather(store.ensure_indexes(), store.ensure_indexes())
    await store.ensure_indexes()
    for name in ("paceapi_limits", "paceapi_cache", "paceapi_tokens", "paceapi_locks"):
        info = await mongo_db[name].index_information()
        ttls = [spec for spec in info.values() if spec.get("expireAfterSeconds") == 0]
        assert len(ttls) == 1


COLLECTIONS = ("paceapi_limits", "paceapi_cache", "paceapi_tokens", "paceapi_locks")


async def ttl_indexes(db: AsyncDatabase[dict[str, object]]) -> dict[str, int]:
    """How many TTL indexes each of the store's collections has."""
    found: dict[str, int] = {}
    for name in COLLECTIONS:
        info = await db[name].index_information()
        found[name] = sum("expireAfterSeconds" in spec for spec in info.values())
    return found


async def test_create_indexes_false_refuses_a_database_without_the_ttl_indexes(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    store = MongoStore(mongo_db, create_indexes=False)
    all_four = "paceapi_limits, paceapi_cache, paceapi_tokens, paceapi_locks"
    missing = f"create_indexes=False, but no TTL index on 'expire_at' was found on: {all_four}"
    with pytest.raises(ValueError, match=missing):
        await store.ensure_indexes()
    assert await ttl_indexes(mongo_db) == dict.fromkeys(COLLECTIONS, 0)  # and it made none


async def test_a_missing_ttl_index_never_fails_a_call_only_the_check(
    mongo_db: AsyncDatabase[dict[str, object]], prefix: str
) -> None:
    # The app never asked at startup. A missing index only leaves expired documents
    # behind, so limits are still counted and values are still cached.
    store = MongoStore(mongo_db, create_indexes=False)
    bucket = Bucket(f"{{{prefix}}}:a", FW, Rate(2, 60.0))
    taken = [(await store.apply([bucket], cost=1, force=False, now=0.0))[0] for _ in range(3)]
    assert [each.allowed for each in taken] == [True, True, False]
    assert await store.write(f"{prefix}:k", b"v", tokens=[f"{prefix}:t"], seen=None, ttl=60.0)
    entry, _ = await store.read(f"{prefix}:k", [f"{prefix}:t"])
    assert entry is not None
    assert await ttl_indexes(mongo_db) == dict.fromkeys(COLLECTIONS, 0)
    # Having served calls does not count as having been checked.
    with pytest.raises(ValueError, match="no TTL index"):
        await store.ensure_indexes()


async def test_the_check_at_startup_stops_an_app_whose_database_is_not_set_up(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    db = mongo_db
    # --8<-- [start:startup-check]
    store = MongoStore(db, create_indexes=False)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncGenerator[None]:
        await store.ensure_indexes()  # raises ValueError if a TTL index is missing
        yield

    app = Starlette(lifespan=lifespan)
    # --8<-- [end:startup-check]
    with pytest.raises(ValueError, match="no TTL index"):
        async with lifespan(app):
            pytest.fail("the app started")
    await MongoStore(db).ensure_indexes()  # the deploy step, with a user that may
    async with lifespan(app):
        pass


async def test_create_indexes_false_names_only_the_collections_without_one(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    for name in ("paceapi_limits", "paceapi_tokens", "paceapi_locks"):
        await mongo_db[name].create_index([("expire_at", 1)], expireAfterSeconds=0)
    # An index on the field that expires nothing is not one, and neither is one that
    # expires on another field.
    await mongo_db["paceapi_cache"].create_index([("expire_at", 1)])
    await mongo_db["paceapi_cache"].create_index([("made_at", 1)], expireAfterSeconds=0)
    store = MongoStore(mongo_db, create_indexes=False)
    with pytest.raises(ValueError, match=r"was found on: paceapi_cache\. "):
        await store.ensure_indexes()


async def test_create_indexes_false_uses_indexes_made_elsewhere_and_makes_none(
    mongo_db: AsyncDatabase[dict[str, object]], prefix: str
) -> None:
    await MongoStore(mongo_db).ensure_indexes()  # as a deploy step with more rights does
    before = [await mongo_db[name].index_information() for name in COLLECTIONS]
    store = MongoStore(mongo_db, create_indexes=False)
    # Every kind of call goes through, whether or not the app asked at startup.
    bucket = Bucket(f"{{{prefix}}}:a", FW, Rate(2, 60.0))
    assert (await store.apply([bucket], cost=1, force=False, now=0.0))[0].allowed
    assert await store.write(f"{prefix}:k", b"v", tokens=[f"{prefix}:t"], seen=None, ttl=60.0)
    entry, _ = await store.read(f"{prefix}:k", [f"{prefix}:t"])
    assert entry is not None
    held = await store.acquire(f"{prefix}:l", ttl=30.0)
    assert held is not None
    await store.release(f"{prefix}:l", held)
    assert await store.sweep(f"{prefix}:") == 1
    await asyncio.gather(store.ensure_indexes(), store.ensure_indexes())
    assert [await mongo_db[name].index_information() for name in COLLECTIONS] == before


async def test_a_store_that_was_refused_works_once_the_indexes_are_there(
    mongo_db: AsyncDatabase[dict[str, object]], prefix: str
) -> None:
    store = MongoStore(mongo_db, create_indexes=False)
    with pytest.raises(ValueError, match="no TTL index"):
        await store.ensure_indexes()
    for name in COLLECTIONS:
        await mongo_db[name].create_index([("expire_at", -1)], expireAfterSeconds=0)
    await store.ensure_indexes()
    bucket = Bucket(f"{{{prefix}}}:a", FW, Rate(2, 60.0))
    assert (await store.apply([bucket], cost=1, force=False, now=0.0))[0].allowed


async def test_recreated_limit_document_gets_a_fresh_version_preventing_aba(
    store: Prefixed, mongo_db: AsyncDatabase[dict[str, object]], prefix: str
) -> None:
    group = f"{{{prefix}}}"
    rate = Rate(2, 60.0)
    await store.apply([Bucket("k", Probe(keep=5.0), rate)], cost=1, force=False, now=0.0)
    first = await mongo_db["paceapi_limits"].find_one({"_id": group})
    assert first is not None
    first_ver = first["ver"]
    # Delete the document by transitioning to zero keep, then recreate it.
    await store.apply([Bucket("k", Probe(keep=0.0), rate)], cost=1, force=False, now=0.0)
    assert await mongo_db["paceapi_limits"].find_one({"_id": group}) is None
    await store.apply([Bucket("k", Probe(keep=5.0), rate)], cost=1, force=False, now=1.0)
    recreated = await mongo_db["paceapi_limits"].find_one({"_id": group})
    assert recreated is not None
    assert recreated["ver"] != first_ver
    # A stale caller holding the deleted document's version cannot overwrite or delete it.
    raw_store = MongoStore(mongo_db)
    backend = cast("MongoBackend", vars(raw_store)["_backend"])
    exp = datetime.now(UTC) + timedelta(minutes=5)
    assert await backend.replace_limit(group, first_ver, "stale-ver", {":k": [60.0]}, exp) is False
    assert await backend.delete_limit(group, first_ver) is False
    still = await mongo_db["paceapi_limits"].find_one({"_id": group})
    assert still is not None
    assert still["ver"] == recreated["ver"]


async def test_duplicate_first_insert_reports_a_lost_race(
    mongo_db: AsyncDatabase[dict[str, object]], prefix: str
) -> None:
    store = MongoStore(mongo_db)
    backend = cast("MongoBackend", vars(store)["_backend"])
    exp = datetime.now(UTC) + timedelta(minutes=5)
    assert await backend.insert_limit(f"{{{prefix}}}", "v1", {":a": [60.0]}, exp) is True
    assert await backend.insert_limit(f"{{{prefix}}}", "v2", {":a": [60.0]}, exp) is False


async def test_multi_bucket_apply_requires_a_shared_hash_tag(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    store = MongoStore(mongo_db)
    apart = [Bucket("a", FW, Rate(2, 60.0)), Bucket("b", FW, Rate(5, 60.0))]
    with pytest.raises(ValueError, match="hash_tag"):
        await store.apply(apart, cost=1, force=False, now=0.0)
    mixed = [Bucket("{tag}:a", FW, Rate(2, 60.0)), Bucket("{other}:b", FW, Rate(5, 60.0))]
    with pytest.raises(ValueError, match="hash_tag"):
        await store.apply(mixed, cost=1, force=False, now=0.0)


async def test_a_single_bucket_without_a_hash_tag_works(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    store = MongoStore(mongo_db)
    bucket = Bucket("plain-key", FW, Rate(2, 60.0))
    taken = [(await store.apply([bucket], cost=1, force=False, now=0.0))[0] for _ in range(3)]
    assert [decision.allowed for decision in taken] == [True, True, False]


async def test_empty_braces_are_not_a_hash_tag(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    store = MongoStore(mongo_db)
    single = Bucket("{}:a", FW, Rate(2, 60.0))
    assert (await store.apply([single], cost=1, force=False, now=0.0))[0].allowed
    pair = [Bucket("{}:a", FW, Rate(2, 60.0)), Bucket("{}:b", FW, Rate(2, 60.0))]
    with pytest.raises(ValueError, match="hash_tag"):
        await store.apply(pair, cost=1, force=False, now=0.0)


async def test_state_with_nothing_left_to_remember_removes_the_document(
    store: Prefixed, mongo_db: AsyncDatabase[dict[str, object]], prefix: str
) -> None:
    rate = Rate(1, 60.0)
    await store.apply([Bucket("k", Probe(keep=5.0), rate)], cost=1, force=False, now=None)
    assert await mongo_db["paceapi_limits"].find_one({"_id": f"{{{prefix}}}"}) is not None
    await store.apply([Bucket("k", Probe(keep=0.0), rate)], cost=1, force=False, now=None)
    assert await mongo_db["paceapi_limits"].find_one({"_id": f"{{{prefix}}}"}) is None
    # A zero-TTL step when nothing is stored leaves nothing behind either.
    await store.apply([Bucket("k", Probe(keep=0.0), rate)], cost=1, force=False, now=None)
    assert await mongo_db["paceapi_limits"].find_one({"_id": f"{{{prefix}}}"}) is None


async def test_without_a_time_the_servers_clock_is_used(
    store: Prefixed, mongo_db: AsyncDatabase[dict[str, object]], prefix: str
) -> None:
    await store.apply([Bucket("k", Probe(keep=60.0), Rate(1, 60.0))], cost=1, force=False, now=None)
    hello = await mongo_db.command("hello")
    server_now = cast("datetime", hello["localTime"])
    if server_now.tzinfo is None:
        server_now = server_now.replace(tzinfo=UTC)
    doc = await mongo_db["paceapi_limits"].find_one({"_id": f"{{{prefix}}}"})
    assert doc is not None
    buckets = cast("dict[str, list[float]]", doc["buckets"])
    expires_at, seen = buckets[":k"]
    assert abs(seen - server_now.timestamp()) < 2.0
    assert expires_at == pytest.approx(seen + 60.0)


@pytest.mark.parametrize(
    "foreign",
    [
        {"ver": "not-an-int", "buckets": {}},
        {"ver": 1, "buckets": "not-a-dict"},
        {"ver": 1, "buckets": {":k": "not-a-list"}},
        {"ver": 1, "buckets": {":k": []}},
        {"ver": 1, "buckets": {":k": ["bad"]}},
        {"ver": 1, "buckets": {":k": [True, 1.0]}},
    ],
)
async def test_a_document_paceapi_did_not_write_is_treated_as_nothing(
    foreign: dict[str, object],
    store: Prefixed,
    mongo_db: AsyncDatabase[dict[str, object]],
    prefix: str,
) -> None:
    await mongo_db["paceapi_limits"].replace_one(
        {"_id": f"{{{prefix}}}"},
        {"_id": f"{{{prefix}}}", **foreign, "expire_at": datetime.now(UTC) + timedelta(minutes=5)},
        upsert=True,
    )
    (decision,) = await store.apply([Bucket("k", FW, Rate(2, 60.0))], cost=1, force=False, now=0.0)
    assert (decision.allowed, decision.remaining) == (True, 1)


@pytest.mark.parametrize(
    "algorithm",
    [FixedWindow(), SlidingWindow(), TokenBucket()],
    ids=lambda algorithm: algorithm.name,
)
async def test_every_built_in_algorithm_works_in_mongodb(
    algorithm: Algorithm, store: Prefixed
) -> None:
    buckets = [Bucket(name, algorithm, Rate(2, 60.0)) for name in ("a", "b")]
    first = await store.apply(buckets, cost=1, force=False, now=None)
    second = await store.apply(buckets, cost=1, force=False, now=None)
    third = await store.apply(buckets, cost=1, force=False, now=None)
    assert all(d.allowed for d in first)
    assert all(d.allowed for d in second)
    assert not any(d.allowed for d in third)


async def test_several_rates_and_two_limiters_share_counts_in_mongodb(
    mongo_db: AsyncDatabase[dict[str, object]], prefix: str
) -> None:
    here = Limiter(MongoStore(mongo_db), prefix=prefix, on_store_error="raise")
    there = Limiter(MongoStore(mongo_db), prefix=prefix, on_store_error="raise")
    taken = [
        await limiter.hit("user:1", "2/hour", "5/day", scope="GET /items")
        for limiter in (here, there, here)
    ]
    assert [decision.allowed for decision in taken] == [True, True, False]
    assert taken[-1].rate.limit == 2


async def test_unrelated_expired_sub_buckets_are_pruned_and_live_ones_kept(
    store: Prefixed, mongo_db: AsyncDatabase[dict[str, object]], prefix: str
) -> None:
    await store.apply(
        [Bucket("short", Probe(keep=5.0), Rate(1, 60.0))], cost=1, force=False, now=0.0
    )
    await store.apply(
        [Bucket("long", Probe(keep=60.0), Rate(1, 60.0))], cost=1, force=False, now=0.0
    )
    await store.apply(
        [Bucket("other", Probe(keep=60.0), Rate(1, 60.0))], cost=1, force=False, now=10.0
    )
    doc = await mongo_db["paceapi_limits"].find_one({"_id": f"{{{prefix}}}"})
    assert doc is not None
    buckets = cast("dict[str, object]", doc["buckets"])
    assert set(buckets) == {":long", ":other"}


async def test_a_debt_or_period_longer_than_a_century_is_remembered(store: Prefixed) -> None:
    bucket = Bucket("k", TB, Rate(100, 60.0))
    for _ in range(2):
        (forced,) = await store.apply([bucket], cost=2**53, force=True, now=None)
        assert not forced.allowed
    (after,) = await store.apply([bucket], cost=1, force=False, now=None)
    assert not after.allowed
    long_bucket = Bucket("long", FW, Rate(2, 1e18))
    taken = [(await store.apply([long_bucket], cost=1, force=False, now=None))[0] for _ in range(3)]
    assert [decision.allowed for decision in taken] == [True, True, False]


class _AlwaysRacingMongo:
    """Delegates to the real MongoDB backend while failing the first N writes."""

    def __init__(self, real: "MongoBackend", fail_writes: int) -> None:
        self._real = real
        self.fail_writes = fail_writes
        self.attempts = 0

    async def prepare(self) -> None:
        await self._real.prepare()

    async def server_time(self) -> float:
        return await self._real.server_time()

    async def read_limit(
        self, group: str, *, need_clock: bool
    ) -> tuple[dict[str, object] | None, float | None]:
        return await self._real.read_limit(group, need_clock=need_clock)

    async def insert_limit(
        self, group: str, ver: str, buckets: dict[str, list[float]], expire_at: datetime
    ) -> bool:
        self.attempts += 1
        if self.fail_writes > 0:
            self.fail_writes -= 1
            return False
        return await self._real.insert_limit(group, ver, buckets, expire_at)

    async def replace_limit(
        self,
        group: str,
        expected_ver: object,
        next_ver: str,
        buckets: dict[str, list[float]],
        expire_at: datetime,
    ) -> bool:
        self.attempts += 1
        if self.fail_writes > 0:
            self.fail_writes -= 1
            return False
        return await self._real.replace_limit(group, expected_ver, next_ver, buckets, expire_at)

    async def delete_limit(self, group: str, expected_ver: object) -> bool:
        return await self._real.delete_limit(group, expected_ver)


async def test_cross_process_races_retry_and_exhaustion_fails_closed(
    mongo_db: AsyncDatabase[dict[str, object]],
    prefix: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    one, other = Prefixed(MongoStore(mongo_db), prefix), Prefixed(MongoStore(mongo_db), prefix)
    bucket = Bucket("race", FW, Rate(10, 60.0))
    results = await asyncio.gather(
        *(one.apply([bucket], cost=1, force=False, now=0.0) for _ in range(15)),
        *(other.apply([bucket], cost=1, force=False, now=0.0) for _ in range(15)),
    )
    assert sum(decisions[0].allowed for decisions in results) == 10

    real_store = MongoStore(mongo_db)
    real_backend = cast("MongoBackend", vars(real_store)["_backend"])
    stuck = _AlwaysRacingMongo(real_backend, fail_writes=10_000)
    limiter_stuck = MongoLimiter(cast("MongoBackend", stuck))
    probe = Bucket(f"{{{prefix}}}:stuck", Probe(keep=60.0), Rate(1, 60.0))
    with caplog.at_level(logging.INFO, logger="paceapi"):
        for _ in range(2):
            (denied,) = await limiter_stuck.apply([probe], cost=1, force=False, now=0.0)
            assert not denied.allowed
            assert denied.retry_after >= 1.0
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert "answered as over the limit" in caplog.records[0].getMessage()

    forced_racing = _AlwaysRacingMongo(real_backend, fail_writes=35)
    limiter_forced = MongoLimiter(cast("MongoBackend", forced_racing))
    (forced_ok,) = await limiter_forced.apply([probe], cost=1, force=True, now=0.0)
    assert forced_ok.allowed
    assert forced_racing.attempts == 36


async def test_turn_queues_same_group_without_holding_up_another_group(
    mongo_db: AsyncDatabase[dict[str, object]], prefix: str
) -> None:
    store = MongoStore(mongo_db)
    hot = Bucket(f"{{{prefix}:hot}}:a", FW, Rate(5, 60.0))
    other = Bucket(f"{{{prefix}:other}}:a", FW, Rate(5, 60.0))
    async with store.turn([hot]) as ready:
        waiting = asyncio.ensure_future(store.apply([hot], cost=1, force=False, now=0.0))
        (elsewhere,) = await asyncio.wait_for(
            store.apply([other], cost=1, force=False, now=0.0), timeout=5
        )
        await asyncio.sleep(0.05)
        assert elsewhere.remaining == 4
        assert not waiting.done()
        (mine,) = await ready.apply([hot], cost=1, force=False, now=0.0)
        assert mine.remaining == 4
    (after,) = await asyncio.wait_for(waiting, timeout=5)
    assert after.remaining == 3
    # Empty turn yields a ready store without taking a group lock.
    async with store.turn([]) as ready_empty:
        assert await ready_empty.apply([], cost=1, force=False, now=0.0) == []
