# Quickstart

`Cache` organizes entries hierarchically so you can read, write, and invalidate values cleanly without key scanning.

## Namespaces, entities, and resources

```python
--8<-- "examples/cache_basics.py:cache"
```

Full example: [`examples/cache_basics.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/cache_basics.py).

Every cache entry is addressed by three levels:

- **Namespace** (`cache.namespace("user")`): a logical category. Calling `namespace("user")` twice returns handles to the same namespace.
- **Entity** (`users.entity(42)`): an optional entity ID within the namespace. Omit `entity()` for values that belong to no entity.
- **Resource** (`"profile"`): the specific value name.

`get_or_set` returns the cached value or runs the loader on a miss and stores its result. Concurrent misses for the same key inside one process share a single loader call.

Calling `await users.entity(42).invalidate()` invalidates every resource stored for user 42 in O(1) without knowing which keys exist (see [Invalidation](invalidation.md)).

## TTLs

Every cached entry requires a TTL (in seconds). Resolution order (most specific wins): call (`ttl=60`) → namespace → cache. Storing a value with no TTL configured raises an error so entries never live forever by accident.

Pass `ttl=` to `get_or_set` to override the namespace's TTL for one value:

```python
--8<-- "tests/examples/test_cache_options.py:get-or-set-ttl"
```

`set` takes `ttl=` the same way, for example when the value states how long it is valid:

```python
--8<-- "tests/examples/test_cache_options.py:set-ttl"
```

## Direct operations

- `await users.entity(42).get("profile", default=None)` — fetch an entry or default.
- `await users.entity(42).set("profile", profile)` — write or overwrite an entry.
- `await users.entity(42).delete("profile")` — delete an entry.

Reads always return deserialized copies, so mutating a returned object never mutates cached state.

## Typed values and serializers

By default, values are serialized as JSON. Pass `type=` to serialize and deserialize rich Python/Pydantic types:

```python
--8<-- "examples/cache_typed.py:typed"
```

Typed serialization uses Pydantic (`pydantic>=2.7.0`, bundled with FastAPI or via `pip install "paceapi[pydantic]"`), preserving models, `Decimal`, `datetime`, etc. Reads must pass the same `type=` used on write.

`get` takes the same `type=`:

```python
--8<-- "tests/examples/test_cache_options.py:get-type"
```

Pydantic models are automatically fingerprinted by JSON schema—when a model's fields change on deploy, old entries miss instead of failing deserialization (see [Deploys and schema changes](deploys.md)).

Other serialization options:

- **[`PickleSerializer`][paceapi.cache.serializers.PickleSerializer]:** pass on `Cache` or a namespace for arbitrary picklable Python objects. **Security:** unpickling executes arbitrary code—only use with a trusted store.
- **Custom [`Serializer`][paceapi.cache.serializers.Serializer]:** implement a name and byte encode/decode methods for formats like MessagePack or Protobuf.

A serializer passed to `Cache` is the default for every namespace:

```python
--8<-- "tests/examples/test_cache_options.py:serializer"
```

## Stores

### In-memory (default)

`Cache()` defaults to process-local memory (LRU-bounded at 10,000 entries). Ideal for development, tests, and single-process apps; not shared across workers.

### Redis / Valkey

Use [`RedisStore`][paceapi.stores.redis.RedisStore] (`pip install "paceapi[redis]"`) to share cached values and invalidations across processes:

```python
--8<-- "examples/cache_redis.py:store"
```

See [Rate limiting → Stores](../rate-limiting/stores.md#redis-and-valkey) for shared client ownership, connection-pool queueing, ACLs, and supported Redis/Valkey versions. Cache-specific notes:

- **Round trips:** Single-node Redis executes reads and writes in 1 Lua script round trip. Redis Cluster requires additional commands because cache/namespace/entity tokens may live on different hash slots.
- **Pool size:** A hit is 1 store call and a stored miss is 2 (a read, then a write). `RedisStore` runs at most half of the client's `max_connections` at once, never more than 64, and queues the rest, so size the pool at twice the store calls you expect in flight. redis-py's default of 100 connections allows 50 at once; a pool of 20 allows 10.
- **Sharing a store:** One `RedisStore` instance can be shared across both `Limiter` and `Cache`. Give distinct caches different `prefix=` values if sharing a Redis database.
- **`decode_responses=True`:** Clients created with `decode_responses=True` support JSON serialization but cannot store binary serializers like `PickleSerializer`.

### MongoDB

Use [`MongoStore`][paceapi.stores.mongodb.MongoStore] (`pip install "paceapi[mongodb]"`) to share cached values, O(1) invalidations, locks, and prefix `purge()` across processes using an existing MongoDB database:

```python
--8<-- "examples/mongodb_store.py:store"
```

Binary serializers (`PickleSerializer`, compressed payloads) work natively via BSON, `purge()` removes entries in batches using an indexed `_id` range scan, and TTL indexes clean up expired documents automatically.

### Memcached

Use [`MemcachedStore`][paceapi.stores.memcached.MemcachedStore] (`pip install "paceapi[memcached]"`) to share cached values, O(1) invalidations, and cross-process locks across processes:

```python
--8<-- "examples/memcached_store.py:store"
```

emcache creates its client in a running event loop, so [set the store at startup](#setting-the-store-at-startup).

Because `paceapi` invalidates via O(1) generation tokens, `invalidate()` works at every level (cache, namespace, entity, and resource). Memcached cannot enumerate keys by prefix, so `purge()` invalidates, removes nothing, and returns 0: the values expire by their TTL. The cache logs one warning the first time; call `invalidate()` instead. `purge_other_releases()` removes nothing either.

### Tiered store (L1 memory + L2 Redis)

Wrap a shared store in [`TieredStore`][paceapi.stores.tiered.TieredStore] to cache hot reads in process memory for `local_ttl` seconds:

```python
--8<-- "examples/cache_tiered.py:tiered"
```

Writes through the same `Cache` update L1 immediately. Writes or invalidations from *other* processes (or another `TieredStore` instance) may remain stale in L1 for up to `local_ttl` seconds—use `TieredStore` for read-heavy, slightly stale-tolerant data, not read-your-writes paths.

Note: L1 expiry uses the process monotonic clock, which pauses when a VM is suspended.

### Setting the store at startup

A cache is created when its module is imported, so that routes and functions can be decorated with it. If the store's client can only be created in a running app, create the cache without a store and assign [`cache.store`][paceapi.cache.cache.Cache.store] in the app's lifespan. [`limiter.store`][paceapi.ratelimit.limiter.Limiter.store] works the same way:

```python
--8<-- "examples/memcached_store.py:startup"
```

- **Before it is set:** The cache uses the store it was created with, by default a `MemoryStore` of its own.
- **When it is set:** Values are read from and written to the new store from the next call on. Values in the previous store stay there and are no longer read.
- **Refused values:** A class, or an object that is not a cache store, raises `TypeError`, and the cache keeps the store it had. So does a store without locks, once a function has been decorated with `lock=True` or `get_or_set(lock=True)` has been called.
- **At shutdown:** Put the previous store back before closing the client, as the example does. The cache outlives the app, as when a test starts the app more than once, and would otherwise keep a store whose client is closed.

## Store errors

- **Reads fail open:** On a store read failure or timeout (`store_timeout=1.0` default), `Cache` treats it as a miss and computes the value so requests succeed.
- **Writes and invalidations raise:** `set`, `delete`, `invalidate`, and `purge` propagate store errors so lost invalidations do not silently leave stale data behind.
- **Logging:** Failures are logged on the `paceapi` logger, each kind at most once per minute. A failure the cache covered for is logged at `WARNING`: a read served as a miss, a computed value that could not be stored, a lock that could not be taken, a background refresh. A failure raised to the caller (`set`, `delete`, `invalidate`, `purge`) is logged at `ERROR`.
- **Observability:** Every failure is also reported to [`CacheObserver`][paceapi.observe.CacheObserver] instances passed via `Cache(observers=[...])` (see [Observability](../observability.md#observing-caches)).

An observer implements `on_cache` and `on_cache_error`:

```python
--8<-- "tests/examples/test_cache_options.py:observers"
```

## Testing

Disable caching for unrelated tests with `cache.disabled()` (or `Cache(enabled=False)`):

```python
--8<-- "tests/examples/test_cache_examples.py:disabled"
```

Mutations (`set`, `delete`, `invalidate`) called while disabled do not reach the store. The cache records that one happened and, once re-enabled, invalidates everything cached before its next store call, so earlier entries cannot resurface. Other processes sharing the store are not told until then.

To start a test with nothing cached, assign a new store:

```python
--8<-- "tests/examples/test_cache_examples.py:fresh-store"
```

To switch caching off for a whole environment, pass `enabled=` when creating the cache:

```python
--8<-- "tests/examples/test_cache_options.py:enabled"
```

For deterministic TTL tests, inject [`FrozenClock`][paceapi.testing.FrozenClock]:

```python
--8<-- "tests/examples/test_cache_examples.py:clock"
```

For a cache that is created when its module is imported, assign [`cache.clock`][paceapi.cache.cache.Cache.clock], with a new store:

```python
--8<-- "tests/examples/test_cache_examples.py:clock-later"
```
