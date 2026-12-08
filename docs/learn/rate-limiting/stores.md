# Stores

Rate limit counters live in a store. `paceapi` ships with an in-memory store for single-process setups, plus shared stores for Redis/Valkey (standalone and cluster), MongoDB, and Memcached.

## In-memory store (default)

`Limiter()` defaults to [`MemoryStore`][paceapi.stores.memory.MemoryStore]: zero configuration, suitable for development, tests, and single-process apps.

- **Process-local:** Counters are not shared across workers (4 workers = up to 4x effective limit) and reset on restart.
- **Bounded memory:** Holds up to 100,000 buckets by default, evicting the least recently updated buckets to prevent unbounded growth from arbitrary keys.

## Redis and Valkey

Install the `redis` extra (`redis>=8.0.0`):

```bash
pip install "paceapi[redis]"
```

Pass a [`RedisStore`][paceapi.stores.redis.RedisStore] wrapping your async `redis.asyncio` client:

```python
--8<-- "examples/redis_store.py:store"
```

Full example: [`examples/redis_store.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/redis_store.py).

Key properties (shared by both `Limiter` and `Cache` unless noted):

- **Caller-owned client:** `RedisStore` never closes your client; share one client across limiters, caches, and app code.
- **Atomic single round trip:** All three built-in algorithms execute via a single Lua script per limit check, even for multi-rate limits.
- **Server-side clock:** Uses Redis `TIME` so workers stay consistent regardless of host clock skew.
- **Automatic TTL expiration:** Keys expire once their window passes.
- **Pool backpressure:** Caps in-flight Redis calls at half of the client's `max_connections` and queues excess burst callers (queue time is excluded from `store_timeout`). Share one `RedisStore` instance across limiters sharing the same client.
- **Tested servers:** Tested in CI against Redis 7, Redis 8, Valkey 8, and Redis Cluster.

### Key prefixes and clusters

Give each app that shares a Redis instance its own `prefix`:

```python
--8<-- "tests/examples/test_rate_limit_options.py:prefix"
```

- **Shared Redis instance:** Default prefix is `pace`. Give separate apps distinct prefixes: `Limiter(store, prefix="billing")`.
- **Redis Cluster:** Pass `redis.asyncio.RedisCluster`. Keys for a single limit use hash tags so they land on the same slot automatically. CI runs against a single-node cluster that owns every slot, which validates key layout and scripts but not redis-py's behavior during slot migration.
- **Sentinel and replicas:** Untested. A limiter writes on every check, so always point it at the primary: replica reads lag, and replica writes fail.
- **Async clients only:** `RedisStore` raises `TypeError` at construction for a URL string or a synchronous `redis.Redis` client.
- **Shared connection pools:** Because `RedisStore` uses up to half of `max_connections`, either use a dedicated client or `redis.asyncio.BlockingConnectionPool` if your app can saturate the other half.
- **Minimum Redis ACL commands:** A limiter needs `EVAL`, `EVALSHA`, `GET`, `MGET`, `SET`, `DEL`, and `TIME`. A cache on the same store also needs `HSET`, `HMGET`, `PEXPIRE`, and `PTTL`, plus `SCAN` and `UNLINK` for `purge()` and `purge_other_releases()`. A `redis.asyncio.RedisCluster` client also needs `CLUSTER` and `COMMAND` to initialize.

### Memory limits (`maxmemory-policy`)

Counters expire automatically, so active memory tracks distinct callers per window. If Redis reaches `maxmemory`:

- With an eviction policy, Redis may evict active counters early (temporarily loosening limits).
- With `noeviction` (Redis default), writes fail and trigger the limiter's [failure mode](failure-modes.md).

### Custom algorithms with `RedisStore`

Built-in algorithms run inside Redis Lua scripts (1 round trip). Custom `Algorithm` implementations run their step in Python between a Lua read script and a compare-and-swap write script (2 round trips per check), and need the same `EVAL` and `EVALSHA` permissions. Under high cross-process contention on the same key, exhausted retries fail closed (deny) and log a rate-limited warning; forced charges keep retrying while the caller waits.

## MongoDB

Install the `mongodb` extra (`pymongo>=4.13.0`, using PyMongo's native `AsyncMongoClient`):

```bash
pip install "paceapi[mongodb]"
```

Pass a [`MongoStore`][paceapi.stores.mongodb.MongoStore] wrapping an `AsyncDatabase`:

```python
--8<-- "examples/mongodb_store.py:store"
```

Full example: [`examples/mongodb_store.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/mongodb_store.py).

- **Caller-owned client:** Pass `client["mydb"]`; `MongoStore` never closes your client and can be shared across limiters and caches. Requires an acknowledged write concern (`w != 0`) and `ReadPreference.PRIMARY` (secondary reads lag behind rate-limit updates and cache invalidations), rejecting other settings at construction time. On replica sets, explicitly set `w="majority"` if writes must survive an un-replicated primary failover (MongoDB may default to `w=1` on replica sets with arbiters); `w=1` trades failover rollback durability for lower latency.
- **PyMongo's async API only:** Raises `TypeError` at construction for anything that is not a PyMongo `AsyncDatabase`: a URL, a client, a collection, a synchronous `Database`, or a Motor database. The store reads its own documents with PyMongo's default codec options, so a client's `tz_aware`, `datetime_conversion`, or `document_class` does not affect it.
- **Standalone or replica set:** Rates for one limit share a `{hash_tag}` and are stored in one document updated via single-document compare-and-swap, so multi-rate limits are atomic on standalone MongoDB, replica sets, and Atlas alike.
- **One busy key:** Each count is a read and a conditional write, retried after a short random pause when another worker's write landed in between. A key that dozens of workers update at the same moment spends its time retrying: a request that has kept losing for half a second is answered as over the limit, and a warning is logged at most once a minute. Half a second is half of the default `store_timeout`; with a shorter one, the timeout comes first and `on_store_error` applies. A forced charge keeps trying for as long as its caller waits. Keep a key that hot in Redis, where a built-in algorithm takes one round trip.
- **Server clock & collation:** Uses MongoDB's server clock (`$$NOW`). All four collections must use MongoDB's default simple collation so `_id` lookups and prefix sweeps stay exact and index-backed; `ensure_indexes()` rejects pre-created collections with non-simple default collations.
- **TTL indexes:** Creates an `expireAfterSeconds=0` TTL index on `expire_at` in `paceapi_limits`, `paceapi_cache`, `paceapi_tokens`, and `paceapi_locks` lazily on first use, or when you call `await store.ensure_indexes()` during app startup. Reads check exact logical expiry directly without waiting for MongoDB's 60-second TTL monitor.
- **Pool backpressure:** Caps in-flight calls at half of `maxPoolSize` (at most 64) and implements `QueueingStore`.
- **Tested servers:** Tested in CI against MongoDB 7 and MongoDB 8.

### Without permission to create indexes

If your app's database user may not create indexes, create the four TTL indexes in a deploy step, with a user that may:

```javascript
for (const name of ["paceapi_limits", "paceapi_cache", "paceapi_tokens", "paceapi_locks"]) {
  db.getCollection(name).createIndex({ expire_at: 1 }, { expireAfterSeconds: 0 });
}
```

Then pass `create_indexes=False`, and call `ensure_indexes()` at startup:

```python
--8<-- "tests/stores/test_mongodb_indexes.py:startup-check"
```

- **Creates nothing:** With `create_indexes=False`, `ensure_indexes()` checks that each collection has that index (on `expire_at` alone, `expireAfterSeconds` of 0, no partial filter), and raises `ValueError` naming those without one. The app then does not start.
- **Only that call checks:** A missing index never fails a request. Limits are still counted and values are still cached; MongoDB keeps that collection's expired documents until the index exists.
- **Permissions:** The check needs the `listCollections` and `listIndexes` actions, which MongoDB's `read` role includes.

## Memcached

Install the `memcached` extra (`emcache>=1.4.0`):

```bash
pip install "paceapi[memcached]"
```

Pass a [`MemcachedStore`][paceapi.stores.memcached.MemcachedStore] wrapping an `emcache.Client`:

```python
--8<-- "examples/memcached_store.py:store"
```

Full example: [`examples/memcached_store.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/memcached_store.py).

- **Caller-owned client:** Create your `emcache.Client` at app startup and close it on shutdown; share one `MemcachedStore` across limiters and caches. emcache creates its client in a running event loop, so [set the store at startup](#setting-the-store-at-startup). A client from another library, such as pymemcache, raises `TypeError` at construction.
- **Atomic multi-rate limits:** Rates for one limit share a `{hash_tag}` and live in one Memcached item updated via single-key `gets`/`cas`, so every built-in and custom algorithm is atomic across workers.
- **One busy key:** As with MongoDB, each count is a read and a conditional write, retried when another worker got there first, and a request that has kept losing for half a second is answered as over the limit.
- **Host clock & key limits:** Memcached has no microsecond server clock, so workers use `time.time()` (keep hosts NTP-synced). Keys longer than 248 bytes or containing spaces/non-ASCII characters are hashed safely within Memcached's 250-byte cap.
- **Pool size:** Runs at most half of the client's `max_connections` at once, never more than 64, and queues the rest (implements `QueueingStore`). emcache's default of 2 connections allows one call at a time, so pass `max_connections` as above: 32 allows 16 at once. A cache read that waits in that queue for longer than `store_timeout` is a miss, and the value is computed again.
- **Tested server:** Tested in CI against Memcached 1.6.

## Setting the store at startup

A limiter is created when its module is imported, so that routes can be decorated with it. If the store's client can only be created in a running app, create the limiter without a store and assign [`limiter.store`][paceapi.ratelimit.limiter.Limiter.store] in the app's lifespan. [`cache.store`][paceapi.cache.cache.Cache.store] works the same way:

```python
--8<-- "examples/memcached_store.py:startup"
```

- **Before it is set:** The limiter counts in the store it was created with, by default a `MemoryStore` of its own.
- **When it is set:** The new store is called from the next request on. Counts in the previous store stay there and are no longer read, and its failures are forgotten. `fallback=` is unchanged.
- **Refused values:** A class, or an object that is not a store, raises `TypeError`, and the limiter keeps the store it had.
- **At shutdown:** Put the previous store back before closing the client, as the example does. The limiter outlives the app, as when a test starts the app more than once, and would otherwise keep a store whose client is closed.

In tests, assign a new store to start with nothing counted: see [Testing](testing.md#a-fresh-store-for-each-test).

## Custom stores

Implement [`LimiterStore`][paceapi.stores.limiting.LimiterStore] (`apply()`), reusing [`evaluate`][paceapi.stores.limiting.evaluate] for shared evaluation logic.

If your store queues callers (e.g., around a connection pool), also implement [`QueueingStore`][paceapi.stores.limiting.QueueingStore] (`turn()`). `Limiter` acquires `turn()` before starting `store_timeout` so pool queueing is not misclassified as a server timeout. Wrapper stores should forward `turn()` to their inner store.
