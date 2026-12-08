"""The MongoDB store, as a cache keeps values in it, against real MongoDB servers."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

import pytest
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.collation import Collation

from paceapi.stores._mongo_ops import MongoCache
from paceapi.stores.caching import CacheStore, LockingStore
from paceapi.stores.mongodb import MongoStore
from tests.stores.cache_conformance import (
    CacheStoreContract,
    SelectiveSweepingStoreContract,
    SweepingStoreContract,
)
from tests.stores.lock_conformance import LockingStoreContract

if TYPE_CHECKING:
    from paceapi.stores._mongo_ops import MongoBackend

pytestmark = pytest.mark.anyio


class TestMongoStoreCache(
    CacheStoreContract, SweepingStoreContract, SelectiveSweepingStoreContract
):
    @pytest.fixture
    def store(self, mongo_db: AsyncDatabase[dict[str, object]]) -> MongoStore:
        self.db = mongo_db
        return MongoStore(mongo_db)

    async def forget(self, store: CacheStore, token: str) -> None:
        await self.db["paceapi_tokens"].delete_one({"_id": token})


class TestMongoStoreLocks(LockingStoreContract):
    @pytest.fixture
    def locks(self, mongo_db: AsyncDatabase[dict[str, object]]) -> LockingStore:
        return MongoStore(mongo_db)


async def test_a_sweep_removes_thousands_and_handles_regex_metacharacters(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    store = MongoStore(mongo_db)
    for number in range(605):
        await store.write(f"c:user:{number}", b"v", tokens=["t"], seen=None, ttl=60.0, now=None)
    for name in ("c:users:1", "c:team:1", "x:c:user:1", "c:use[r].*:1"):
        await store.write(name, b"v", tokens=["t"], seen=None, ttl=60.0, now=None)
    assert await store.sweep("c:user:") == 605
    assert await store.sweep("c:user:") == 0
    assert await store.sweep("c:use[r].*:") == 1
    assert await store.sweep("") == 3  # remaining entries under empty prefix
    assert await store.sweep("\U0010ffff") == 0


async def test_a_sweep_of_what_is_picked_goes_on_past_a_batch_with_nothing_picked_in_it(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    store = MongoStore(mongo_db)
    for number in range(1203):
        await store.write(f"c:user:{number:04}", b"v", tokens=["t"], seen=None, ttl=60.0, now=None)

    def late_or_even(key: str) -> bool:
        number = int(key.rpartition(":")[2])
        return number >= 1000 or (number >= 500 and number % 2 == 0)

    # Nothing in the first batch of 500 is picked, half of the second is, and all the rest.
    assert await store.sweep_if("c:user:", late_or_even) == 453
    assert await store.sweep_if("c:user:", late_or_even) == 0
    assert await store.sweep("c:user:") == 750


async def test_sweep_completes_even_when_concurrent_deletes_shorten_a_full_batch(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    store = MongoStore(mongo_db)
    await store.ensure_indexes()
    docs: list[dict[str, object]] = [
        {
            "_id": f"c:race:{number:04d}",
            "value": b"v",
            "tokens": ["t"],
            "expires_at": 9_999_999_999.0,
            "expire_at": datetime.now(UTC) + timedelta(minutes=5),
        }
        for number in range(520)
    ]
    await mongo_db["paceapi_cache"].insert_many(docs)

    # Delete one entry from the first batch of 500 right as delete_many runs, so
    # deleted_count is 499 (< 500) even though 20 more entries remain after the batch.
    collection = mongo_db["paceapi_cache"]
    real_delete_many = collection.delete_many
    shortened = False

    async def delete_one_before_first_batch(
        filter_doc: dict[str, object], **kwargs: object
    ) -> object:
        nonlocal shortened
        if not shortened:
            shortened = True
            await collection.delete_one({"_id": "c:race:0000"})
        return await real_delete_many(filter_doc, **kwargs)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - forwards pymongo kwargs

    # Wrap only the cache collection inside a fresh store's backend via a thin proxy.
    backend = vars(store)["_backend"]
    original_cache = backend._cache  # noqa: SLF001 - test interleaving on real collection

    class _ShortFirstDelete:
        def find(self, *args: object, **kwargs: object) -> object:
            return original_cache.find(*args, **kwargs)

        async def delete_many(self, filter_doc: dict[str, object], **kwargs: object) -> object:
            return await delete_one_before_first_batch(filter_doc, **kwargs)

    backend._cache = _ShortFirstDelete()  # noqa: SLF001 - inject concurrent deletion race
    try:
        removed = await store.sweep("c:race:")
    finally:
        backend._cache = original_cache  # noqa: SLF001

    assert removed == 519
    assert await collection.count_documents({"_id": {"$gte": "c:race:", "$lt": "c:race;"}}) == 0


async def test_non_simple_collection_collation_is_refused_during_setup(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    await mongo_db.create_collection("paceapi_cache", collation=Collation(locale="en"))
    store = MongoStore(mongo_db)
    with pytest.raises(ValueError, match=r"paceapi_cache.*simple collation"):
        await store.ensure_indexes()

    # A store that creates no indexes checks the collections all the same.
    checking = MongoStore(mongo_db, create_indexes=False)
    with pytest.raises(ValueError, match=r"paceapi_cache.*simple collation"):
        await checking.ensure_indexes()

    # A store that creates no indexes checks nothing until it is asked, and its
    # queries keep simple ordering even so.
    bypass = MongoStore(mongo_db, create_indexes=False)
    await bypass.write("c:user:1", b"lower-1", tokens=["t"], seen=None, ttl=60.0, now=None)
    await bypass.write("c:user:2", b"lower-2", tokens=["t"], seen=None, ttl=60.0, now=None)
    await bypass.write("c:USER:1", b"upper-1", tokens=["t"], seen=None, ttl=60.0, now=None)

    assert await bypass.sweep("c:user:") == 2
    remaining, _ = await bypass.read("c:USER:1", ["t"], now=None)
    assert remaining is not None
    assert remaining.value == b"upper-1"


async def test_binary_values_and_corrupt_docs_are_handled_cleanly(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    store = MongoStore(mongo_db)
    raw = b"\x80\x04\x00\xff\n\tbinary"
    assert await store.write("c:bin", raw, tokens=["t"], seen=None, ttl=60.0, now=None)
    entry, _ = await store.read("c:bin", ["t"], now=None)
    assert entry is not None
    assert entry.value == raw

    # A document not written by paceapi reads as nothing and can be overwritten.
    for bad_doc in (
        {"junk": 1},
        {"value": b"x", "tokens": [123], "expires_at": 9_999_999_999.0},
    ):
        await mongo_db["paceapi_cache"].replace_one(
            {"_id": "c:bad"},
            {"_id": "c:bad", **bad_doc, "expire_at": datetime.now(UTC) + timedelta(minutes=5)},
            upsert=True,
        )
        entry, saw = await store.read("c:bad", ["t"], now=None)
        assert entry is None
    assert await store.write("c:bad", b"good", tokens=["t"], seen=saw, ttl=60.0, now=None)
    entry, _ = await store.read("c:bad", ["t"], now=None)
    assert entry is not None
    assert entry.value == b"good"

    # A corrupt token document is ignored and cleanly replaced on next read.
    await mongo_db["paceapi_tokens"].replace_one(
        {"_id": "t:corrupt"},
        {"_id": "t:corrupt", "junk": 1, "expire_at": datetime.now(UTC) + timedelta(minutes=5)},
        upsert=True,
    )
    _, (recovered,) = await store.read("c:bad", ["t:corrupt"], now=None)
    assert isinstance(recovered, str)
    assert recovered


async def test_rotating_a_token_that_another_caller_already_rotated_returns_theirs(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    store = MongoStore(mongo_db)
    backend = cast("MongoBackend", vars(store)["_backend"])
    future = datetime.now(UTC) + timedelta(minutes=5)
    created = await backend.create_token("t:raced", "first", future)
    assert created == "first"
    # Second create_token hits DuplicateKeyError and returns the winner's token.
    assert await backend.create_token("t:raced", "second", future) == "first"
    # A stale cutoff does not overwrite a freshly rotated token.
    stale_cutoff = datetime.now(UTC) - timedelta(minutes=1)
    assert await backend.rotate_expired_token("t:raced", stale_cutoff, "third", future) == "first"


async def test_tokens_outlive_values_and_shorter_writes_never_shorten_them(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    store = MongoStore(mongo_db, token_ttl=30.0)
    await store.write("c:a", b"v", tokens=["t:1"], seen=None, ttl=3600.0, now=None)
    doc = await mongo_db["paceapi_tokens"].find_one({"_id": "t:1"})
    assert doc is not None
    long_exp = cast("datetime", doc["expire_at"])
    await store.write("c:b", b"v", tokens=["t:1"], seen=None, ttl=1.0, now=None)
    after = await mongo_db["paceapi_tokens"].find_one({"_id": "t:1"})
    assert after is not None
    assert cast("datetime", after["expire_at"]) >= long_exp


async def test_an_expired_token_not_yet_swept_by_mongodb_is_rotated_on_read(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    store = MongoStore(mongo_db)
    await store.write("c:a", b"v", tokens=["t:old"], seen=None, ttl=60.0, now=None)
    entry, (before,) = await store.read("c:a", ["t:old"], now=None)
    assert entry is not None
    # Simulate an expired token still present before MongoDB's 60s TTL sweep runs.
    await mongo_db["paceapi_tokens"].update_one(
        {"_id": "t:old"},
        {"$set": {"expire_at": datetime.now(UTC) - timedelta(seconds=10)}},
    )
    entry, (after,) = await store.read("c:a", ["t:old"], now=None)
    assert after != before
    assert entry is not None
    assert entry.tokens == (before,)


async def test_concurrent_reads_creating_the_same_token_agree_on_one_value(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    store = MongoStore(mongo_db)
    results = await asyncio.gather(
        *(store.read("c:a", ["t:shared"], now=1000.0) for _ in range(25))
    )
    tokens = {tok for _, (tok,) in results}
    assert len(tokens) == 1


async def test_no_tokens_needed_for_read_or_write(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    store = MongoStore(mongo_db)
    assert await store.write("c:empty", b"v", tokens=[], seen=None, ttl=60.0, now=1000.0)
    entry, tokens = await store.read("c:empty", [], now=1000.0)
    assert entry is not None
    assert entry.value == b"v"
    assert tokens == ()


async def test_a_long_ttl_is_capped_safely_for_mongodb(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    store = MongoStore(mongo_db)
    assert await store.write("c:forever", b"v", tokens=["t"], seen=None, ttl=1e18, now=None)
    entry, _ = await store.read("c:forever", ["t"], now=None)
    assert entry is not None
    assert entry.value == b"v"


@pytest.mark.parametrize("key", ["$$NOW", "$field", "$$ROOT"])
async def test_dollar_prefixed_keys_round_trip_with_the_default_server_clock(
    mongo_db: AsyncDatabase[dict[str, object]], key: str
) -> None:
    store = MongoStore(mongo_db)
    assert await store.write(key, b"literal", tokens=["t"], seen=None, ttl=60.0, now=None)
    entry, _ = await store.read(key, ["t"], now=None)
    assert entry is not None
    assert entry.value == b"literal"


class _InterleavingMongoCacheBackend:
    """Delegates to the real MongoDB backend while injecting one event before cache CAS writes."""

    def __init__(
        self,
        real: "MongoBackend",
        *,
        on_store: Callable[[], Awaitable[None]] | None,
        always_fail: bool = False,
    ) -> None:
        self._real = real
        self._on_store = on_store
        self._always_fail = always_fail
        self._fired = False

    async def _trigger(self) -> None:
        if not self._fired and self._on_store is not None:
            self._fired = True
            await self._on_store()

    async def prepare(self) -> None:
        await self._real.prepare()

    async def server_time(self) -> float:
        return await self._real.server_time()

    async def get_tokens(self, names: Sequence[str]) -> dict[str, tuple[str, float]]:
        return await self._real.get_tokens(names)

    async def create_token(self, name: str, value: str, expire_at: datetime) -> str:
        return await self._real.create_token(name, value, expire_at)

    async def rotate_expired_token(
        self, name: str, cutoff: datetime, value: str, expire_at: datetime
    ) -> str:
        return await self._real.rotate_expired_token(name, cutoff, value, expire_at)

    async def replace_token(self, name: str, value: str, expire_at: datetime) -> None:
        await self._real.replace_token(name, value, expire_at)

    async def extend_tokens(self, names: Sequence[str], expire_at: datetime) -> None:
        await self._real.extend_tokens(names, expire_at)

    async def read_entry(
        self, key: str, *, need_clock: bool
    ) -> tuple[dict[str, object] | None, float | None]:
        return await self._real.read_entry(key, need_clock=need_clock)

    async def write_entry(self, key: str, doc: dict[str, object]) -> None:
        await self._trigger()
        await self._real.write_entry(key, doc)

    async def insert_entry(self, doc: dict[str, object]) -> bool:
        await self._trigger()
        if self._always_fail:
            return False
        return await self._real.insert_entry(doc)

    async def replace_entry(self, key: str, expected_ver: object, doc: dict[str, object]) -> bool:
        await self._trigger()
        if self._always_fail:
            return False
        return await self._real.replace_entry(key, expected_ver, doc)

    async def delete_entry(self, key: str) -> None:
        await self._real.delete_entry(key)

    async def delete_entry_if_ver(self, key: str, expected_ver: object) -> bool:
        await self._trigger()
        if self._always_fail:
            return False
        return await self._real.delete_entry_if_ver(key, expected_ver)


async def test_stale_writer_cannot_overwrite_a_newer_value_after_token_rotation(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    store = MongoStore(mongo_db)
    real = cast("MongoBackend", vars(store)["_backend"])

    # 1. Key starts absent: writer 1 sees token A, then writer 2 rotates and stores "fresh".
    _, seen1 = await store.read("c:cas-absent", ["t:cas-absent"], now=None)

    async def write_fresh_1() -> None:
        await store.write(
            "c:cas-absent",
            b"fresh",
            tokens=["t:cas-absent"],
            seen=None,
            ttl=60.0,
            now=None,
            renew="t:cas-absent",
        )

    raced1 = MongoCache(
        cast("MongoBackend", _InterleavingMongoCacheBackend(real, on_store=write_fresh_1)), 300.0
    )
    assert not await raced1.write(
        "c:cas-absent",
        b"stale",
        tokens=["t:cas-absent"],
        seen=seen1,
        ttl=60.0,
        now=None,
        renew=None,
    )
    entry1, current1 = await store.read("c:cas-absent", ["t:cas-absent"], now=None)
    assert entry1 is not None
    assert entry1.value == b"fresh"
    assert entry1.tokens == current1

    # 2. Key already exists: writer 1 sees token A, then writer 2 rotates and stores "fresh".
    await store.write("c:cas-present", b"old", tokens=["t:cas-present"], seen=None, ttl=60.0)
    _, seen2 = await store.read("c:cas-present", ["t:cas-present"], now=None)

    async def write_fresh_2() -> None:
        await store.write(
            "c:cas-present",
            b"fresh",
            tokens=["t:cas-present"],
            seen=None,
            ttl=60.0,
            now=None,
            renew="t:cas-present",
        )

    raced2 = MongoCache(
        cast("MongoBackend", _InterleavingMongoCacheBackend(real, on_store=write_fresh_2)), 300.0
    )
    assert not await raced2.write(
        "c:cas-present",
        b"stale",
        tokens=["t:cas-present"],
        seen=seen2,
        ttl=60.0,
        now=None,
        renew=None,
    )
    entry2, current2 = await store.read("c:cas-present", ["t:cas-present"], now=None)
    assert entry2 is not None
    assert entry2.value == b"fresh"
    assert entry2.tokens == current2

    # 3. Uncontended ttl=0 clears or succeeds; raced ttl=0 after rotation keeps the fresh entry.
    _, seen3 = await store.read("c:cas-zero", ["t:cas-zero"], now=None)
    assert await store.write("c:cas-zero", b"x", tokens=["t:cas-zero"], seen=seen3, ttl=0.0)
    await store.write("c:cas-zero", b"old", tokens=["t:cas-zero"], seen=None, ttl=60.0)
    assert await store.write("c:cas-zero", b"x", tokens=["t:cas-zero"], seen=seen3, ttl=0.0)
    cleared3, _ = await store.read("c:cas-zero", ["t:cas-zero"], now=None)
    assert cleared3 is None

    await store.write("c:cas-zero", b"old", tokens=["t:cas-zero"], seen=None, ttl=60.0)
    _, seen3 = await store.read("c:cas-zero", ["t:cas-zero"], now=None)

    async def write_fresh_3() -> None:
        await store.write(
            "c:cas-zero",
            b"fresh",
            tokens=["t:cas-zero"],
            seen=None,
            ttl=60.0,
            now=None,
            renew="t:cas-zero",
        )

    raced3 = MongoCache(
        cast("MongoBackend", _InterleavingMongoCacheBackend(real, on_store=write_fresh_3)), 300.0
    )
    assert not await raced3.write(
        "c:cas-zero", b"x", tokens=["t:cas-zero"], seen=seen3, ttl=0.0, now=None, renew=None
    )
    entry3, current3 = await store.read("c:cas-zero", ["t:cas-zero"], now=None)
    assert entry3 is not None
    assert entry3.value == b"fresh"
    assert entry3.tokens == current3


async def test_seen_write_retries_benign_cas_conflicts_and_gives_up_when_stuck(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    store = MongoStore(mongo_db)
    real = cast("MongoBackend", vars(store)["_backend"])

    _, seen = await store.read("c:cas-retry", ["t:cas-retry"], now=None)

    async def peer_same_token() -> None:
        await store.write("c:cas-retry", b"peer", tokens=["t:cas-retry"], seen=seen, ttl=60.0)

    raced = MongoCache(
        cast("MongoBackend", _InterleavingMongoCacheBackend(real, on_store=peer_same_token)), 300.0
    )
    assert await raced.write(
        "c:cas-retry", b"mine", tokens=["t:cas-retry"], seen=seen, ttl=60.0, now=None, renew=None
    )
    entry, _ = await store.read("c:cas-retry", ["t:cas-retry"], now=None)
    assert entry is not None
    assert entry.value == b"mine"

    _, seen_stuck = await store.read("c:cas-stuck", ["t:cas-stuck"], now=None)
    stuck = MongoCache(
        cast("MongoBackend", _InterleavingMongoCacheBackend(real, on_store=None, always_fail=True)),
        300.0,
    )
    assert not await stuck.write(
        "c:cas-stuck",
        b"never",
        tokens=["t:cas-stuck"],
        seen=seen_stuck,
        ttl=60.0,
        now=None,
        renew=None,
    )
