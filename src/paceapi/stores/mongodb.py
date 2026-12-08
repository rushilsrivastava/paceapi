"""A store that keeps rate-limit counts and cached values in MongoDB.

This module requires PyMongo 4.13 or newer, which the `mongodb` extra installs:
`pip install "paceapi[mongodb]"`. No other module in paceapi imports it.
"""

import asyncio
import weakref
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Final, cast, final

from paceapi.stores._common import group_of, kind_of, pool_room, seconds_of, utc_seconds
from paceapi.stores._mongo_ops import MongoCache, MongoLimiter
from paceapi.stores.caching import Entry
from paceapi.stores.limiting import Bucket, Decision, LimiterStore

try:
    import pymongo
except ModuleNotFoundError as _error:
    if _error.name != "pymongo":  # pymongo is installed, and something it needs is not
        raise
    _needs_pymongo = "MongoStore needs pymongo. Install it with: pip install 'paceapi[mongodb]'"
    raise ImportError(_needs_pymongo) from None

_OLDEST_PYMONGO: Final = (4, 13)
"""The oldest PyMongo version with the stable native AsyncMongoClient API."""

if (int(pymongo.version_tuple[0]), int(pymongo.version_tuple[1])) < _OLDEST_PYMONGO:
    _too_old = (
        f"MongoStore needs pymongo {_OLDEST_PYMONGO[0]}.{_OLDEST_PYMONGO[1]} or newer, "
        f"and found {pymongo.__version__}. Upgrade it with: pip install -U 'paceapi[mongodb]'"
    )
    raise ImportError(_too_old)

from bson.codec_options import CodecOptions  # noqa: E402 - version checked before the imports below
from pymongo import ReadPreference, ReturnDocument  # noqa: E402
from pymongo.asynchronous.collection import AsyncCollection  # noqa: E402
from pymongo.asynchronous.database import AsyncDatabase  # noqa: E402
from pymongo.collation import Collation  # noqa: E402
from pymongo.errors import DuplicateKeyError  # noqa: E402

_LIMITS: Final = "paceapi_limits"
_CACHE: Final = "paceapi_cache"
_TOKENS: Final = "paceapi_tokens"
_LOCKS: Final = "paceapi_locks"
_SIMPLE_COLLATION: Final = Collation(locale="simple")
"""Code-point collation so exact keys and prefix bounds match on custom-collation collections."""
_PLAIN_DECODING: Final[CodecOptions[dict[str, object]]] = CodecOptions()
"""PyMongo's default codec options: documents as `dict`, dates as naive UTC `datetime`."""


@final
class _MongoBackend:
    """Thin adapter from a PyMongo `AsyncDatabase` to the operations `MongoStore` runs."""

    def __init__(
        self, database: AsyncDatabase[Mapping[str, object]], *, create_indexes: bool = True
    ) -> None:
        self._db = database
        self._limits: AsyncCollection[Mapping[str, object]] = database[_LIMITS]
        self._cache: AsyncCollection[Mapping[str, object]] = database[_CACHE]
        self._tokens: AsyncCollection[Mapping[str, object]] = database[_TOKENS]
        self._locks: AsyncCollection[Mapping[str, object]] = database[_LOCKS]
        self._auto_index = create_indexes
        self._indexed = False
        self._index_lock = asyncio.Lock()

    async def prepare(self) -> None:
        if self._auto_index:
            await self.ensure_indexes()

    async def ensure_indexes(self) -> None:
        if self._indexed:
            return
        async with self._index_lock:
            await self._set_up()

    async def _set_up(self) -> None:
        if self._indexed:
            return
        await self._check_collations()
        collections = (self._limits, self._cache, self._tokens, self._locks)
        if self._auto_index:
            for collection in collections:
                await collection.create_index([("expire_at", 1)], expireAfterSeconds=0)
        else:
            without = [each.name for each in collections if not await _has_ttl_index(each)]
            if without:
                msg = (
                    "create_indexes=False, but no TTL index on 'expire_at' was found on: "
                    f"{', '.join(without)}. MongoDB would never delete expired documents "
                    "there. Create the index with expireAfterSeconds=0, or leave "
                    "create_indexes at its default so that the store creates it."
                )
                raise ValueError(msg)
        self._indexed = True

    async def _check_collations(self) -> None:
        cursor = await self._db.list_collections(
            filter={"name": {"$in": [_LIMITS, _CACHE, _TOKENS, _LOCKS]}}
        )
        async for info in cursor:
            options = cast("Mapping[str, object]", info.get("options", {}))
            collation = cast("Mapping[str, object] | None", options.get("collation"))
            if collation is not None:
                name = info.get("name")
                locale = collation.get("locale")
                msg = (
                    f"MongoDB collection {name!r} has a non-simple default collation "
                    f"({locale!r}). MongoStore requires MongoDB's default simple collation so "
                    "_id lookups and prefix sweeps stay exact and index-backed."
                )
                raise ValueError(msg)

    async def server_time(self) -> float:
        hello = await self._db.command("hello")
        return utc_seconds(cast("datetime", hello["localTime"]))

    async def read_limit(
        self, group: str, *, need_clock: bool
    ) -> tuple[dict[str, object] | None, float | None]:
        return await self._read_doc(_LIMITS, self._limits, group, need_clock=need_clock)

    async def insert_limit(
        self, group: str, ver: str, buckets: dict[str, list[float]], expire_at: datetime
    ) -> bool:
        try:
            await self._limits.insert_one(
                {"_id": group, "ver": ver, "buckets": buckets, "expire_at": expire_at}
            )
        except DuplicateKeyError:
            return False
        return True

    async def replace_limit(
        self,
        group: str,
        expected_ver: object,
        next_ver: str,
        buckets: dict[str, list[float]],
        expire_at: datetime,
    ) -> bool:
        result = await self._limits.replace_one(
            {"_id": group, "ver": expected_ver},
            {"_id": group, "ver": next_ver, "buckets": buckets, "expire_at": expire_at},
            collation=_SIMPLE_COLLATION,
        )
        return result.modified_count == 1

    async def delete_limit(self, group: str, expected_ver: object) -> bool:
        result = await self._limits.delete_one(
            {"_id": group, "ver": expected_ver}, collation=_SIMPLE_COLLATION
        )
        return result.deleted_count == 1

    async def get_tokens(self, names: Sequence[str]) -> dict[str, tuple[str, float]]:
        cursor = self._tokens.find({"_id": {"$in": list(names)}}, collation=_SIMPLE_COLLATION)
        found: dict[str, tuple[str, float]] = {}
        async for doc in cursor:
            name = doc.get("_id")
            value = doc.get("value")
            expire_at = doc.get("expire_at")
            if isinstance(name, str) and isinstance(value, str) and isinstance(expire_at, datetime):
                found[name] = (value, utc_seconds(expire_at))
        return found

    async def create_token(self, name: str, value: str, expire_at: datetime) -> str:
        try:
            await self._tokens.insert_one({"_id": name, "value": value, "expire_at": expire_at})
        except DuplicateKeyError:
            doc = await self._tokens.find_one_and_update(
                {"_id": name},
                {"$setOnInsert": {"value": value, "expire_at": expire_at}},
                upsert=True,
                return_document=ReturnDocument.AFTER,
                collation=_SIMPLE_COLLATION,
            )
            found = cast("Mapping[str, object]", doc).get("value")
            if isinstance(found, str):
                return found
            await self.replace_token(name, value, expire_at)
        return value

    async def rotate_expired_token(
        self, name: str, cutoff: datetime, value: str, expire_at: datetime
    ) -> str:
        updated = await self._tokens.find_one_and_update(
            {"_id": name, "expire_at": {"$lte": cutoff}},
            {"$set": {"value": value, "expire_at": expire_at}},
            return_document=ReturnDocument.AFTER,
            collation=_SIMPLE_COLLATION,
        )
        if updated is not None:
            return cast("str", updated["value"])
        return await self.create_token(name, value, expire_at)

    async def replace_token(self, name: str, value: str, expire_at: datetime) -> None:
        await self._tokens.replace_one(
            {"_id": name},
            {"_id": name, "value": value, "expire_at": expire_at},
            upsert=True,
            collation=_SIMPLE_COLLATION,
        )

    async def extend_tokens(self, names: Sequence[str], expire_at: datetime) -> None:
        await self._tokens.update_many(
            {"_id": {"$in": list(names)}},
            {"$max": {"expire_at": expire_at}},
            collation=_SIMPLE_COLLATION,
        )

    async def read_entry(
        self, key: str, *, need_clock: bool
    ) -> tuple[dict[str, object] | None, float | None]:
        return await self._read_doc(_CACHE, self._cache, key, need_clock=need_clock)

    async def write_entry(self, key: str, doc: dict[str, object]) -> None:
        await self._cache.replace_one({"_id": key}, doc, upsert=True, collation=_SIMPLE_COLLATION)

    async def insert_entry(self, doc: dict[str, object]) -> bool:
        try:
            await self._cache.insert_one(doc)
        except DuplicateKeyError:
            return False
        return True

    async def replace_entry(self, key: str, expected_ver: object, doc: dict[str, object]) -> bool:
        result = await self._cache.replace_one(
            {"_id": key, "ver": expected_ver}, doc, collation=_SIMPLE_COLLATION
        )
        return result.modified_count == 1

    async def delete_entry(self, key: str) -> None:
        await self._cache.delete_one({"_id": key}, collation=_SIMPLE_COLLATION)

    async def delete_entry_if_ver(self, key: str, expected_ver: object) -> bool:
        result = await self._cache.delete_one(
            {"_id": key, "ver": expected_ver}, collation=_SIMPLE_COLLATION
        )
        return result.deleted_count == 1

    async def sweep_batch(
        self,
        lower: str,
        upper: str | None,
        *,
        after: str | None,
        limit: int,
        gone: Callable[[str], bool] | None = None,
    ) -> tuple[int, str | None]:
        bounds: dict[str, object] = {}
        if after is not None:
            bounds["$gt"] = after
        elif lower:
            bounds["$gte"] = lower
        if upper is not None:
            bounds["$lt"] = upper
        query: dict[str, object] = {"_id": bounds} if bounds else {}
        cursor = (
            self._cache.find(query, projection={"_id": 1}, collation=_SIMPLE_COLLATION)
            .sort("_id", 1)
            .limit(limit)
        )
        ids = [cast("str", doc["_id"]) async for doc in cursor]
        next_after = ids[-1] if len(ids) == limit else None
        if gone is not None:
            ids = [each for each in ids if gone(each)]
        if not ids:
            return 0, next_after
        result = await self._cache.delete_many({"_id": {"$in": ids}}, collation=_SIMPLE_COLLATION)
        return result.deleted_count, next_after

    async def acquire_lock(
        self,
        name: str,
        proof: str,
        moment: float,
        expires_at: float,
        expire_at: datetime,
    ) -> bool:
        try:
            await self._locks.find_one_and_update(
                {"_id": name, "expires_at": {"$lte": moment}},
                {"$set": {"held": proof, "expires_at": expires_at, "expire_at": expire_at}},
                upsert=True,
                collation=_SIMPLE_COLLATION,
            )
        except DuplicateKeyError:
            return False
        return True

    async def release_lock(self, name: str, held: str) -> None:
        await self._locks.delete_one({"_id": name, "held": held}, collation=_SIMPLE_COLLATION)

    async def _read_doc(
        self,
        collection_name: str,
        collection: AsyncCollection[Mapping[str, object]],
        doc_id: str,
        *,
        need_clock: bool,
    ) -> tuple[dict[str, object] | None, float | None]:
        if not need_clock:
            doc = await collection.find_one({"_id": doc_id}, collation=_SIMPLE_COLLATION)
            return (dict(doc) if doc is not None else None), None
        pipeline: list[Mapping[str, object]] = [
            {"$documents": {"$literal": [{"_id": doc_id}]}},
            {
                "$lookup": {
                    "from": collection_name,
                    "localField": "_id",
                    "foreignField": "_id",
                    "as": "doc",
                }
            },
            {"$project": {"now": "$$NOW", "doc": {"$first": "$doc"}}},
        ]
        cursor = await self._db.aggregate(pipeline, collation=_SIMPLE_COLLATION)
        row = await anext(cursor)
        server_now = utc_seconds(cast("datetime", row["now"]))
        raw_doc = row.get("doc")
        return (
            dict(cast("Mapping[str, object]", raw_doc)) if raw_doc is not None else None
        ), server_now


@final
class MongoStore:
    """Store rate-limit counts, cached values, and locks in MongoDB.

    ```python
    from pymongo import AsyncMongoClient

    from paceapi import Cache, Limiter
    from paceapi.stores.mongodb import MongoStore

    client = AsyncMongoClient("mongodb://localhost:27017")
    store = MongoStore(client["myapp"])
    limiter = Limiter(store)
    cache = Cache(store, ttl=300)
    ```

    - **Standalone or replica set:** Rate-limit buckets sharing a `{hash_tag}`
      (which `Limiter` adds automatically) are stored together in one document
      and updated with single-document compare-and-swap, so multi-rate limits
      are atomic without requiring a replica set.
    - **All algorithms:** Every built-in and custom algorithm works identically.
    - **Server clock:** Without an explicit clock, MongoDB's own `$$NOW` /
      server time is used across workers.
    - **Exact expiry + TTL cleanup:** Reads check logical `expires_at` directly
      for sub-second accuracy, while TTL indexes (`expireAfterSeconds=0`) on
      `paceapi_limits`, `paceapi_cache`, `paceapi_tokens`, and `paceapi_locks`
      reclaim expired documents automatically. Call
      [`ensure_indexes`][paceapi.stores.mongodb.MongoStore.ensure_indexes] at
      app startup to create them eagerly, or let the first store call create
      them lazily. All four collections must use MongoDB's default simple
      collation so `_id` lookups and prefix sweeps stay exact and
      index-backed; `ensure_indexes` refuses a collection created with
      another default collation.
    - **Indexes created separately:** If your database user may not create
      indexes, create the four TTL indexes in a deploy step and pass
      `create_indexes=False`. The store then creates nothing, and
      [`ensure_indexes`][paceapi.stores.mongodb.MongoStore.ensure_indexes]
      checks instead: it raises `ValueError` naming the collections without
      a TTL index. Call it at app startup. Nothing else checks, so a missing
      index never fails a request: MongoDB only keeps that collection's
      expired documents.
    - **Bounded in-flight calls:** Caps concurrency at half of the client's
      `maxPoolSize` (at most 64) and implements
      [`QueueingStore`][paceapi.stores.limiting.QueueingStore].

    Args:
        database: A PyMongo `AsyncDatabase` (such as `client["myapp"]`) owned
            by your app. The store uses its client, write concern and read
            preference as given, and never closes the client. It reads its
            own documents with PyMongo's default codec options, whatever the
            client's or the database's are.
        token_ttl: Seconds a cache invalidation token lives when no value is
            written under it. Stored values extend their tokens to outlive them.
        create_indexes: Whether the store creates its four TTL indexes. Pass
            `False` when they are created separately and the app's MongoDB
            user may not create indexes. The store then creates nothing, and
            [`ensure_indexes`][paceapi.stores.mongodb.MongoStore.ensure_indexes]
            checks that each collection has a TTL index on `expire_at` alone,
            with `expireAfterSeconds` of 0 and no partial filter. Nothing
            else checks, so call it at app startup. The check needs
            the `listCollections` and `listIndexes` actions, which MongoDB's
            `read` role includes.

    Raises:
        TypeError: If `database` is not a PyMongo `AsyncDatabase` (it is a
            URL, a client, a collection, a synchronous database, or a
            database from another library), or if `create_indexes` is not
            a `bool`.
        ValueError: If `token_ttl` is not positive and finite, if `database`
            uses an unacknowledged write concern (`w=0`), or if its
            `read_preference` is not `ReadPreference.PRIMARY`.
    """

    def __init__[Doc: Mapping[str, object]](
        self,
        database: AsyncDatabase[Doc],
        *,
        token_ttl: float = 300.0,
        create_indexes: bool = True,
    ) -> None:
        db = _own_handle(database)
        self._backend = _MongoBackend(db, create_indexes=_a_bool("create_indexes", create_indexes))
        self._limiter = MongoLimiter(self._backend)
        self._cache = MongoCache(self._backend, seconds_of("token_ttl", token_ttl))
        self._room = asyncio.Semaphore(_most_at_once(database))
        self._turns: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

    async def ensure_indexes(self) -> None:
        """Check the store's collections, and create or check their TTL indexes.

        Call it at app startup, so that a database that is not set up for
        the store stops the app there.

        - **By default:** It creates the TTL index of each collection.
          Without it, the store does the same on its first call, where an
          error is reported as a store failure: a limiter then applies its
          `on_store_error`, and a cache treats its reads as misses.
        - **With `create_indexes=False`:** It creates nothing, and checks
          that each collection has a TTL index. Only this call checks. The
          store's other calls work without the indexes, and MongoDB keeps
          a collection's expired documents until its index exists.

        Safe to call repeatedly.

        Raises:
            ValueError: If any of `paceapi_limits`, `paceapi_cache`,
                `paceapi_tokens`, or `paceapi_locks` already exists with a
                non-simple default collation, or, with
                `create_indexes=False`, has no TTL index on `expire_at`.
        """
        async with self._room:
            await self._backend.ensure_indexes()

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None = None
    ) -> list[Decision]:
        """Apply one cost to several buckets as a single atomic step.

        See [`LimiterStore`][paceapi.stores.limiting.LimiterStore] for the
        contract.
        """
        async with self.turn(buckets) as ready:
            return await ready.apply(buckets, cost=cost, force=force, now=now)

    @asynccontextmanager
    async def turn(self, buckets: Sequence[Bucket]) -> AsyncGenerator[LimiterStore]:
        """Queue for one step on a set of buckets.

        See [`QueueingStore`][paceapi.stores.limiting.QueueingStore].
        """
        if not buckets:
            async with self._room:
                yield self._limiter
            return
        group, _ = group_of(buckets)
        turn = self._turns.get(group)
        if turn is None:
            turn = self._turns[group] = asyncio.Lock()
        async with turn, self._room:
            yield self._limiter

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None = None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        """Read a cached value and the current tokens that determine whether it is fresh."""
        async with self._room:
            return await self._cache.read(key, tokens, now)

    async def write(  # noqa: PLR0913 - mirrors CacheStore.write
        self,
        key: str,
        value: bytes,
        *,
        tokens: Sequence[str],
        seen: Sequence[str] | None = None,
        ttl: float,
        now: float | None = None,
        renew: str | None = None,
    ) -> bool:
        """Store a cached value, unless the tokens it was computed under have changed."""
        async with self._room:
            return await self._cache.write(
                key, value, tokens=tokens, seen=seen, ttl=ttl, now=now, renew=renew
            )

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        """Remove a cached value, if present."""
        async with self._room:
            await self._cache.remove(key, renew)

    async def replace(self, token: str) -> None:
        """Rotate a token, which makes every value written under it stale."""
        async with self._room:
            await self._cache.replace(token)

    async def sweep(self, prefix: str) -> int:
        """Remove every cached value whose key starts with `prefix`, in batches of 500."""
        async with self._room:
            return await self._cache.sweep(prefix)

    async def sweep_if(self, prefix: str, gone: Callable[[str], bool]) -> int:
        """Remove every cached value whose key starts with `prefix` and that `gone` picks."""
        async with self._room:
            return await self._cache.sweep(prefix, gone)

    async def acquire(self, name: str, *, ttl: float) -> str | None:
        """Acquire a cache lock, if no process holds it."""
        async with self._room:
            return await self._cache.acquire(name, ttl)

    async def release(self, name: str, held: str) -> None:
        """Release a lock, if `held` still matches its current holder."""
        async with self._room:
            await self._cache.release(name, held)


def _own_handle(database: object) -> AsyncDatabase[Mapping[str, object]]:
    """The handle a store works through: the database it was given, decoded its own way.

    Raises:
        TypeError: If `database` is not a PyMongo `AsyncDatabase`.
        ValueError: If its writes are unacknowledged, or its reads are not from the primary.
    """
    if not isinstance(database, AsyncDatabase):
        msg = (
            "MongoStore takes a pymongo AsyncDatabase, such as AsyncMongoClient(...)['myapp']; "
            f"got {kind_of(database)}."
        )
        raise TypeError(msg)
    own = cast(
        "AsyncDatabase[Mapping[str, object]]",
        cast("AsyncDatabase[Mapping[str, object]]", database).with_options(
            codec_options=_PLAIN_DECODING
        ),
    )
    if not own.write_concern.acknowledged:
        msg = (
            "MongoStore requires an acknowledged write concern (w != 0) so rate-limit CAS "
            "and cache invalidations are confirmed."
        )
        raise ValueError(msg)
    if own.read_preference != ReadPreference.PRIMARY:
        msg = (
            "MongoStore requires ReadPreference.PRIMARY; secondary reads can lag behind "
            "rate-limit updates and cache invalidations. Pass "
            "client.get_database(..., read_preference=ReadPreference.PRIMARY)."
        )
        raise ValueError(msg)
    return own


async def _has_ttl_index(collection: AsyncCollection[Mapping[str, object]]) -> bool:
    """Whether MongoDB deletes each of the collection's documents when its `expire_at` has passed.

    That takes an ascending or descending index on `expire_at` alone, with
    `expireAfterSeconds` of 0 and no partial filter. MongoDB accepts the option on
    a hashed index and never expires by it, and a partial index expires only the
    documents its filter matches, which none of the store's do.
    """
    indexes = cast("Mapping[str, Mapping[str, object]]", await collection.index_information())
    return any(
        index.get("key") in ([("expire_at", 1)], [("expire_at", -1)])
        and index.get("expireAfterSeconds") == 0
        and "partialFilterExpression" not in index
        for index in indexes.values()
    )


def _a_bool(name: str, value: object) -> bool:
    if not isinstance(value, bool):
        msg = f"{name} must be a bool; got {value!r}."
        raise TypeError(msg)
    return value


def _most_at_once(database: object) -> int:
    client: object = getattr(database, "client", None)
    options: object = getattr(client, "options", None)
    pool_options: object = getattr(options, "pool_options", None)
    return pool_room(getattr(pool_options, "max_pool_size", None))
