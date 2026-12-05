"""The MongoDB store's TTL indexes: created by default, or checked at startup."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import pytest
from pymongo import AsyncMongoClient, monitoring
from pymongo.asynchronous.database import AsyncDatabase
from starlette.applications import Starlette

from paceapi.rates import Rate
from paceapi.stores.limiting import Bucket
from paceapi.stores.mongodb import MongoStore
from tests.stores.conformance import FW

pytestmark = pytest.mark.anyio

COLLECTIONS = ("paceapi_limits", "paceapi_cache", "paceapi_tokens", "paceapi_locks")
ABOUT_INDEXES = {"createIndexes", "listIndexes", "listCollections"}


class Commands(monitoring.CommandListener):
    """The names of the commands a client sent to the server, in order."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    def started(self, event: monitoring.CommandStartedEvent) -> None:
        self.sent.append(event.command_name)

    def succeeded(self, event: monitoring.CommandSucceededEvent) -> None:
        pass

    def failed(self, event: monitoring.CommandFailedEvent) -> None:
        pass


@asynccontextmanager
async def watched(
    db: AsyncDatabase[dict[str, object]],
) -> AsyncGenerator[tuple[AsyncDatabase[dict[str, object]], Commands]]:
    """The same database through a client of its own, and the commands that client sends."""
    address = await db.client.address
    assert address is not None
    commands = Commands()
    client: AsyncMongoClient[dict[str, object]] = AsyncMongoClient(
        *address, serverSelectionTimeoutMS=2000, directConnection=True, event_listeners=[commands]
    )
    try:
        yield client[db.name], commands
    finally:
        await client.close()


async def ttl_indexes(db: AsyncDatabase[dict[str, object]]) -> dict[str, int]:
    """How many TTL indexes each of the store's collections has."""
    found: dict[str, int] = {}
    for name in COLLECTIONS:
        info = await db[name].index_information()
        found[name] = sum("expireAfterSeconds" in spec for spec in info.values())
    return found


async def use_every_call(store: MongoStore, prefix: str) -> None:
    """Make each kind of call a limiter or a cache makes, and check that it worked."""
    bucket = Bucket(f"{{{prefix}}}:a", FW, Rate(2, 60.0))
    taken = [(await store.apply([bucket], cost=1, force=False, now=0.0))[0] for _ in range(3)]
    assert [each.allowed for each in taken] == [True, True, False]
    key, token = f"{prefix}:k", f"{prefix}:t"
    assert await store.write(key, b"v", tokens=[token], seen=None, ttl=60.0)
    entry, _ = await store.read(key, [token])
    assert entry is not None
    await store.replace(token)
    await store.remove(key)
    entry, _ = await store.read(key, [token])
    assert entry is None
    assert await store.write(key, b"v", tokens=[token], seen=None, ttl=60.0)
    assert await store.sweep(f"{prefix}:") == 1
    held = await store.acquire(f"{prefix}:l", ttl=30.0)
    assert held is not None
    await store.release(f"{prefix}:l", held)


async def test_ensure_indexes_creates_ttl_indexes_and_is_idempotent(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    store = MongoStore(mongo_db)
    await asyncio.gather(store.ensure_indexes(), store.ensure_indexes())
    await store.ensure_indexes()
    for name in COLLECTIONS:
        info = await mongo_db[name].index_information()
        ttls = [spec for spec in info.values() if spec.get("expireAfterSeconds") == 0]
        assert len(ttls) == 1


@pytest.mark.parametrize("first", ["a limiter's call", "a cache's call"])
async def test_a_store_creates_its_indexes_on_its_first_call_and_only_then(
    mongo_db: AsyncDatabase[dict[str, object]], prefix: str, first: str
) -> None:
    async with watched(mongo_db) as (db, commands):
        store = MongoStore(db)  # never asked at startup
        if first == "a cache's call":
            await store.read(f"{prefix}:k", [f"{prefix}:t"])
        await use_every_call(store, prefix)
    assert await ttl_indexes(mongo_db) == dict.fromkeys(COLLECTIONS, 1)
    assert commands.sent.count("createIndexes") == len(COLLECTIONS)
    assert commands.sent.count("listCollections") == 1


async def test_create_indexes_false_refuses_a_database_without_the_ttl_indexes(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    store = MongoStore(mongo_db, create_indexes=False)
    all_four = "paceapi_limits, paceapi_cache, paceapi_tokens, paceapi_locks"
    missing = f"create_indexes=False, but no TTL index on 'expire_at' was found on: {all_four}"
    with pytest.raises(ValueError, match=missing):
        await store.ensure_indexes()
    with pytest.raises(ValueError, match=missing):  # having been refused is not having passed
        await store.ensure_indexes()
    assert await ttl_indexes(mongo_db) == dict.fromkeys(COLLECTIONS, 0)  # and it made none


async def test_create_indexes_false_names_only_the_collections_without_one(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    for name in ("paceapi_limits", "paceapi_tokens", "paceapi_locks"):
        await mongo_db[name].create_index([("expire_at", 1)], expireAfterSeconds=0)
    store = MongoStore(mongo_db, create_indexes=False)
    with pytest.raises(ValueError, match=r"was found on: paceapi_cache\. "):
        await store.ensure_indexes()


async def test_an_index_that_would_not_expire_every_document_on_time_does_not_count(
    mongo_db: AsyncDatabase[dict[str, object]],
) -> None:
    # MongoDB takes all of these, and with none of them does it delete a document
    # of the store's when its `expire_at` has passed.
    await mongo_db["paceapi_limits"].create_index([("expire_at", "hashed")], expireAfterSeconds=0)
    await mongo_db["paceapi_cache"].create_index([("expire_at", 1)])  # expires nothing
    await mongo_db["paceapi_cache"].create_index([("made_at", 1)], expireAfterSeconds=0)
    await mongo_db["paceapi_tokens"].create_index(
        [("expire_at", 1)], expireAfterSeconds=0, partialFilterExpression={"kept": False}
    )
    await mongo_db["paceapi_locks"].create_index([("expire_at", 1)], expireAfterSeconds=3600)
    store = MongoStore(mongo_db, create_indexes=False)
    all_four = "paceapi_limits, paceapi_cache, paceapi_tokens, paceapi_locks"
    with pytest.raises(ValueError, match=f"was found on: {all_four}"):
        await store.ensure_indexes()


async def test_create_indexes_false_uses_indexes_made_elsewhere_and_makes_none(
    mongo_db: AsyncDatabase[dict[str, object]], prefix: str
) -> None:
    await MongoStore(mongo_db).ensure_indexes()  # as a deploy step with more rights does
    before = [await mongo_db[name].index_information() for name in COLLECTIONS]
    store = MongoStore(mongo_db, create_indexes=False)
    await use_every_call(store, prefix)
    await asyncio.gather(store.ensure_indexes(), store.ensure_indexes())
    assert [await mongo_db[name].index_information() for name in COLLECTIONS] == before


async def test_a_missing_ttl_index_never_fails_a_call_only_the_check(
    mongo_db: AsyncDatabase[dict[str, object]], prefix: str
) -> None:
    # The app never asked at startup. A missing index only leaves expired documents
    # behind, so limits are still counted and values are still cached.
    store = MongoStore(mongo_db, create_indexes=False)
    await use_every_call(store, prefix)
    assert await ttl_indexes(mongo_db) == dict.fromkeys(COLLECTIONS, 0)
    # Having served calls does not count as having been checked.
    with pytest.raises(ValueError, match="no TTL index"):
        await store.ensure_indexes()


async def test_a_store_that_creates_no_indexes_asks_nothing_about_them_on_a_call(
    mongo_db: AsyncDatabase[dict[str, object]], prefix: str
) -> None:
    async with watched(mongo_db) as (db, commands):
        await use_every_call(MongoStore(db, create_indexes=False), prefix)
    assert "find" in commands.sent  # the store's calls were heard
    assert ABOUT_INDEXES.isdisjoint(commands.sent)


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


async def test_a_store_that_was_refused_works_once_the_indexes_are_there(
    mongo_db: AsyncDatabase[dict[str, object]], prefix: str
) -> None:
    store = MongoStore(mongo_db, create_indexes=False)
    with pytest.raises(ValueError, match="no TTL index"):
        await store.ensure_indexes()
    for name in COLLECTIONS:
        await mongo_db[name].create_index([("expire_at", -1)], expireAfterSeconds=0)
    await store.ensure_indexes()
    await use_every_call(store, prefix)
