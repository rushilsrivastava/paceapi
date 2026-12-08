# Invalidation

Invalidate cached data at the exact granularity that changed—from a single resource to the entire cache—in one constant-time write.

## Invalidation levels

```python
--8<-- "examples/cache_invalidation.py:levels"
```

Full example: [`examples/cache_invalidation.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/cache_invalidation.py).

| Call | Scope invalidated |
|---|---|
| `await users.entity(42).invalidate("orders")` | One resource for one entity |
| `await users.entity(42).invalidate()` | All resources for that entity |
| `await users.invalidate()` | All entries in the namespace (with or without an entity) |
| `await cache.invalidate()` | Entire cache |

Note: `await users.invalidate("defaults")` invalidates the `"defaults"` resource kept on the namespace without an entity, not every entity's `"defaults"` resource.

Every invalidation is a single O(1) store write—no keys are scanned or deleted. Superseded entries become unreadable immediately and expire naturally via TTL.

## Declarative invalidation

Attach [`@ns.invalidates`][paceapi.cache.namespace.Namespace.invalidates] to write functions or endpoints:

```python
--8<-- "examples/cache_responses.py:responses"
```

The wrapped function runs first; invalidation runs only if it succeeds without raising. Pass `entity=` to target an entity, and omit the resource name to invalidate the entire entity.

Invalidation applies to the copy in the cache. A browser that already has a cached response keeps using it until its `max-age` runs out: set [`client_ttl=0`](responses.md#client-ttl) on responses that must not be served after they are invalidated.

## Invalidate after commit

An invalidation is only correct once other requests can read the write. In apps where a `yield` dependency commits the database session *after* the endpoint returns, `@ns.invalidates` on the endpoint runs before the commit: a concurrent read in that gap misses, loads the pre-commit value, and caches it for the full TTL.

Invalidate where the commit happens instead:

```python
--8<-- "examples/cache_after_commit.py:session"
```

```python
--8<-- "examples/cache_after_commit.py:write"
```

`@ns.invalidates` is correct as-is on a function that both writes and commits before returning.

The example shows where to invalidate, not where to commit. A commit in a dependency's exit code runs after the endpoint has returned. In recent FastAPI versions the response has already been sent by then, unless the dependency is declared with `scope="function"`, so a failed commit reaches no caller. Commit before returning where the caller must learn of a failed write.

Full example: [`examples/cache_after_commit.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/cache_after_commit.py).

## Write-through (`set` and `delete`)

```python
--8<-- "examples/cache_invalidation.py:set"
```

`set()` and `delete()` rotate the resource's invalidation token as well, ensuring entries for that resource written by other app releases are also invalidated.

Write-through with `set()` is only safe with a single writer per resource: two concurrent writers can complete their `set()` calls in the opposite order from their database writes, leaving the older value cached. Where concurrent writes are possible, `invalidate()` and let the next read reload.

## Preventing stale write-backs

If request A starts computing a value, request B mutates the underlying data and invalidates, and request A finishes afterwards, request A's stale result is returned to caller A but **not** written to the cache. The store atomically checks that no parent token changed during the load.

## Reclaiming memory with `purge()`

```python
--8<-- "examples/cache_invalidation.py:purge"
```

`purge()` invalidates and then incrementally removes keys on a cache, namespace, or entity (using cursor scanning on Redis so the server is never blocked). Because `invalidate()` already prevents stale reads, `purge()` is only needed when you want to free store memory before TTL expiry.

On a store that cannot remove values by prefix (`MemcachedStore`, or a `TieredStore` over one), `purge()` invalidates, removes nothing, and returns 0. The cache logs one warning the first time, on the `paceapi` logger.

## How O(1) invalidation works

Each level (cache, namespace, entity, resource) stores a small random generation token. Every cached entry records the tokens active when it was written; reads verify current tokens and treat any mismatch as a miss. Rotating one token invalidates arbitrarily many entries atomically without maintaining key sets.

## Durability and consistency caveats

- **Redis failover / snapshot restore:** If an asynchronous replica promotes before receiving a token write (or Redis restores an older snapshot), previous tokens can reappear until entries expire. Keep TTLs short for sensitive data.
- **Token eviction under `maxmemory`:** Evicting a token is fail-safe—a new random token is generated on next access, turning old entries into misses rather than stale hits.
- **Process-local stores:** `MemoryStore` invalidations apply only to the current process; [`TieredStore`](first-steps.md#tiered-store-l1-memory-l2-redis) peer processes may serve L1 copies for up to `local_ttl` seconds; browsers reuse a response until its `max-age` expires, unless the route sets [`client_ttl=0`](responses.md#client-ttl).

## Incident recovery

Call `await cache.invalidate()` during an incident: one write makes every entry previously cached under this cache's `prefix` a miss. Call it on an enabled cache, once for each prefix sharing the store: a [disabled cache](first-steps.md#testing) writes nothing to the store. Copies outside the store outlive it (see the [caveats](#durability-and-consistency-caveats) above): `TieredStore` peers serve L1 copies for up to `local_ttl` seconds, a `MemoryStore` is invalidated only in the calling process, and browsers reuse responses until their `max-age` expires. For normal deployments, use [`release=` isolation](deploys.md) instead of invalidating.
