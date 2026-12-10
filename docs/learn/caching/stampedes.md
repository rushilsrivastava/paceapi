# Stampedes and stale values

Prevent thundering herds on cache misses and serve warm responses without blocking callers on slow recomputations.

## In-process single-flight (always on)

`get_or_set` and `@ns.cached` coalesce concurrent misses for the same key within a process into a single loader execution. If the store cannot be read, or the cache is disabled, every caller runs the loader itself. `@ns.response` and `ResponseCacheMiddleware` are not single-flight: see [Response caching and stampedes](#response-caching-and-stampedes).

The loader that runs is the first caller's, in a task of its own. If that caller is cancelled (its client disconnects, a deadline fires), the loader is cancelled with it, and the caller does not continue until the loader has stopped. One of the waiting callers runs its own loader for the rest, without waiting for the first to stop. A loader therefore does not run past the request that started it, and can use that request's resources, such as a database session, unless the function also has [`stale=` or `refresh_after=`](#stale-while-revalidate-and-proactive-refresh). A waiting caller that is cancelled leaves the loader running for the others. If the loader raises, nothing is cached and the exception propagates to all waiters.

A loader that takes longer than its callers wait is cancelled with each of them, so its value is never cached. Give such a route a longer deadline, or compute the value outside a request.

## Best-effort cross-process locks (`lock=True`)

Across multiple workers, enable `lock=True` on a shared store (`RedisStore`) to coordinate recomputation:

```python
--8<-- "examples/cache_lock.py:lock"
```

`get_or_set` takes `lock=True` as well:

```python
--8<-- "tests/examples/test_cache_options.py:get-or-set-lock"
```

One worker acquires the store lock and computes the value while other workers wait for the value to appear. Cross-process locking is **best-effort coordination, not an exactly-once guarantee**:

- **Lock expiry (`lock_ttl=30`s):** Auto-expires if the holder crashes; set higher than expected computation time.
- **Bounded wait (`lock_wait=5`s):** Waiters fall back to computing the value themselves after `lock_wait`, so a slow loader (e.g., 10s with default `lock_wait=5`) may still run in multiple workers.
- **Fail-open on store error:** If lock acquisition fails, the caller computes the value immediately.

Set `lock_ttl=` and `lock_wait=` on the `Cache`:

```python
--8<-- "tests/examples/test_cache_options.py:lock-times"
```

`lock=True` adds 3 store round trips to a miss for the worker that takes the lock. A worker that waits polls instead (one read and one lock attempt every 20–200 ms) until the value appears or `lock_wait` passes. Reserve it for expensive computations.

Note on Redis `token_ttl`: on a miss, `RedisStore` creates generation tokens with `token_ttl=300`s (5 minutes). If a loader takes longer than `token_ttl`, its tokens expire before write-back and the result won't be stored—increase `RedisStore(client, token_ttl=...)` for multi-minute computations.

## Stale-while-revalidate and proactive refresh

Serve cached values immediately while refreshing in the background:

```python
--8<-- "examples/cache_stale.py:stale"
```

- **`stale=`:** For `stale` seconds after TTL expiry, return the expired value immediately and trigger one background refresh.
- **`refresh_after=`:** Once an entry's age exceeds `refresh_after` (while still within `ttl`), return it immediately and refresh in the background. Leave more than one loader duration between `refresh_after` and `ttl` so active entries stay warm.
- Combine with `lock=True` to coordinate background refreshes across workers (except behind [`TieredStore`](first-steps.md#tiered-store-l1-memory-l2-redis), where each worker with an L1 copy may refresh once).

**Important constraints:**

- Background refreshes run after the HTTP response returns, so the decorated function must not depend on request-scoped resources (like a closed DB session dependency).
- Background refresh errors are logged at `WARNING` and emitted to observers; the existing value continues serving while valid, and refresh retries after a brief backoff.
- Await `cache.drain()` during application shutdown so in-flight background refreshes complete cleanly:

```python
--8<-- "examples/cache_stale.py:drain"
```

## TTL jitter

Avoid synchronized expiration spikes by passing `jitter=` (fraction of TTL, e.g., `Cache(jitter=0.1)` or per namespace). A 600s TTL with `jitter=0.1` stores computed values for a random duration between 540s and 600s. Explicit `set()` calls keep their exact TTL; with `refresh_after=`, jitter applies to the refresh threshold instead of the TTL.

Set a default on the cache and override it for one namespace:

```python
--8<-- "tests/examples/test_cache_options.py:jitter"
```

## Response caching and stampedes

`@ns.response` does not coalesce concurrent misses directly (see [Concurrent misses](responses.md#concurrent-misses)). Either move expensive work into an `@ns.cached` helper, or place [`CoalescingMiddleware`](../traffic/coalescing.md) outside `ResponseCacheMiddleware` (see [Middleware order](../traffic/together.md#with-a-response-cache)).
