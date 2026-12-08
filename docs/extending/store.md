# Custom stores

`paceapi` ships `MemoryStore`, `RedisStore`, `MongoStore`, and `MemcachedStore`. To keep rate limit state or cached values elsewhere (for example a database you already operate), implement the store protocol structurally—no base class required.

## Limiter stores

A [`LimiterStore`][paceapi.stores.limiting.LimiterStore] has a single method, `apply()`, which charges one cost against several buckets atomically. This example keeps bucket state in SQLite:

```python
--8<-- "examples/store_sqlite.py:store"
```

```python
--8<-- "examples/store_sqlite.py:limiter"
```

Full example: [`examples/store_sqlite.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/store_sqlite.py).

Stores hold state; they never make decisions. Each [`Bucket`][paceapi.stores.limiting.Bucket] carries its own [algorithm](algorithm.md), and [`evaluate`][paceapi.stores.limiting.evaluate] runs the algorithms over the states you load, so every algorithm works with every store. State is a short tuple of numbers: serialize it however you like (JSON here) as long as it round-trips exactly.

### Contract

- **Atomic and all-or-nothing:** One `apply()` may span several buckets (a per-second and a per-day rate). Persist the new states only if every bucket admitted the cost or the cost was forced; `evaluate` returns `None` for the states otherwise. Reading and writing must be a single atomic step, or two concurrent requests are both counted as the first. The example takes SQLite's write lock (`BEGIN IMMEDIATE`) before reading.
- **TTL from `reset_after`:** Keep each state until `now + reset_after` and no longer, or the store grows without bound. `reset_after == 0` means there is nothing to keep: delete any stored state.
- **Empty state is still state:** An algorithm may return an empty tuple, which must be passed back on the next call. It is not the same as `None`.
- **Clock source:** `now` is the time to evaluate at; `None` means the store's own clock. A store shared across machines should read one time source, as `RedisStore` uses the server's `TIME`.
- **Cancellation-safe:** `Limiter` cancels a call that exceeds `store_timeout`. A cancelled call must leave the store usable; it may or may not have been counted.
- **Negative cost:** `evaluate` raises `ValueError`. Quota is never refunded.

### Stores that queue callers

If your store bounds in-flight calls (for example around a connection pool), also implement [`QueueingStore`][paceapi.stores.limiting.QueueingStore] (`turn()`), so `Limiter` waits for a slot before starting `store_timeout`. Without it, queueing is indistinguishable from a slow server and a burst looks like an outage.

The SQLite example is such a store and omits `turn()` for brevity: every call waits on SQLite's single write lock, so a burst that takes longer than `store_timeout` to drain is handled as a store failure (allowed by default).

### Contract tests

[`tests/stores/conformance.py`](https://github.com/rushilsrivastava/paceapi/blob/main/tests/stores/conformance.py) is the suite the built-in stores pass. Copy it next to your tests, subclass `LimiterStoreContract`, and provide a `store` fixture:

```python
--8<-- "tests/examples/test_extending.py:contract"
```

The suite does not exercise cancellation. Test that separately: cancel a call mid-flight and verify the next one succeeds.

## Cache stores

A [`CacheStore`][paceapi.stores.caching.CacheStore] has four methods (`read`, `write`, `remove`, and `replace`). It stores values under keys and *tokens* under names. A token is a random value meaning "nothing under this name has been invalidated since"; every entry records the tokens it was written under and is stale once any of them changes. This is what makes [invalidation a single write](../learn/caching/invalidation.md#how-o1-invalidation-works).

- **`read` is a consistent snapshot:** Return the value and the current tokens as of one moment. A store that cannot read them together reads the tokens first, as `RedisStore` does on a cluster for tokens in another slot. A value written in between then looks stale (a harmless miss), and a read that overlaps an invalidation can return the value from just before it. A read that starts after an invalidation must return the new token. The store does not compare tokens itself: it returns an entry with the tokens it was written under, and the cache treats a mismatch as a miss.
- **`write(seen=...)` is compare-and-set:** Keep the value only if every token still has the value the writer saw. This is what stops a value computed during an invalidation from being cached afterwards.
- **Missing tokens are created on demand,** with a value never used before. A store may evict a token at any time: entries written under it become misses, never stale hits.
- **`ttl <= 0` stores nothing** and removes any existing entry.
- **`renew=` rotates one token** in the same step as a write or a removal. It cannot be combined with `seen=`.

Optional store capabilities:

- Implement [`SweepingStore`][paceapi.stores.caching.SweepingStore] (`sweep`) to support `purge()` (removing entries under a prefix incrementally so other operations are not blocked). Stores without prefix enumeration, like `MemcachedStore`, omit it: `purge()` then invalidates, removes nothing, and returns 0.
- Implement [`SelectiveSweepingStore`][paceapi.stores.caching.SelectiveSweepingStore] (`sweep_if`) to support `purge_other_releases()`: it removes the entries under a prefix whose keys a function picks. Pass the function each key exactly as `write` received it. Without it, `purge_other_releases()` removes nothing and returns 0.
- Implement [`LockingStore`][paceapi.stores.caching.LockingStore] (`acquire` and `release`) to support [cross-process locks](../learn/caching/stampedes.md#best-effort-cross-process-locks-locktrue).

Contract tests: [`tests/stores/cache_conformance.py`](https://github.com/rushilsrivastava/paceapi/blob/main/tests/stores/cache_conformance.py) (`CacheStoreContract`, `SweepingStoreContract` and `SelectiveSweepingStoreContract`—provide a `store` fixture and a `forget` method that evicts a token) and [`tests/stores/lock_conformance.py`](https://github.com/rushilsrivastava/paceapi/blob/main/tests/stores/lock_conformance.py) (provide a `locks` fixture). [`paceapi/stores/_memory_cache.py`](https://github.com/rushilsrivastava/paceapi/blob/main/src/paceapi/stores/_memory_cache.py) is the minimal reference implementation.
