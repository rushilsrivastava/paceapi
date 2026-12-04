"""The MongoDB store, as a cache keeps values in it, against real MongoDB servers."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

import pytest
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.collation import Collation

from paceapi.stores.caching import CacheStore, LockingStore
from paceapi.stores.mongodb import MongoStore
from tests.stores.cache_conformance import CacheStoreContract, SweepingStoreContract
from tests.stores.lock_conformance import LockingStoreContract

if TYPE_CHECKING:
    from paceapi.stores._mongo_ops import MongoBackend

pytestmark = pytest.mark.anyio


class TestMongoStoreCache(CacheStoreContract, SweepingStoreContract):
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
        return await real_delete_many(filter_doc, **kwargs)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType] - forwards pymongo kwargs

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


async def test_sweep_uses_simple_collation_on_non_simple_cache_collection(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    await mongo_db.create_collection("paceapi_cache", collation=Collation(locale="en"))
    store = MongoStore(mongo_db)
    await store.write("c:user:1", b"lower-1", tokens=["t"], seen=None, ttl=60.0, now=None)
    await store.write("c:user:2", b"lower-2", tokens=["t"], seen=None, ttl=60.0, now=None)
    await store.write("c:USER:1", b"upper-1", tokens=["t"], seen=None, ttl=60.0, now=None)

    assert await store.sweep("c:user:") == 2
    remaining, _ = await store.read("c:USER:1", ["t"], now=None)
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
