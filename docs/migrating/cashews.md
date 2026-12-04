# Migrating from `cashews`

Guide for migrating async caching from [cashews](https://github.com/Krukov/cashews) to `paceapi`.

See [Migrating to `paceapi`](index.md#general-differences-across-all-migrations) for shared defaults (no globals, Redis cutover, async-only functions).

## API mapping

| `cashews` | `paceapi` |
|---|---|
| `cache.setup("mem://")` / `cache.setup("redis://...")` | `cache = Cache()` / `cache = Cache(RedisStore(client))` |
| `cache.setup("mem://", prefix=...)` + secondary Redis | `Cache(TieredStore(RedisStore(client), local_ttl=...))` |
| `@cache(ttl="10m", key="user:{user_id}")` | `@users.cached("items", entity="user_id", key=("user_id",), ttl=600)` |
| `@cache(ttl="10m", lock=True)` | `@users.cached("items", ttl=600, lock=True)` (in-process single-flight is always on; `lock=True` adds best-effort cross-process locking) |
| `@cache.early(ttl="10m", early_ttl="3m")` | `@reports.cached("summary", ttl=600, refresh_after=420)` (note: `refresh_after` is elapsed age, not remaining TTL) |
| `@cache.soft_fail` / stale fallback | `stale=` (stale-while-revalidate) + automatic fail-open reads |
| `@cache.invalidate("user:{user_id}:page:*")` | `@users.invalidates("items", entity="user_id")` (O(1), no wildcard scan) |
| `await cache.delete_match("user:1:*")` | `await users.entity(1).invalidate()` (O(1)) |
| `@cache.rate_limit(...)` | [`Limiter`](../learn/rate-limiting/first-steps.md) |
| `@cache.circuit_breaker(...)` | Built-in `store_cooldown` on `Limiter`; [`LoadShedder`](../learn/traffic/load-shedding.md) / [`ConcurrencyLimit`](../learn/traffic/concurrency.md) for app protection |

## Migrated app example

Namespaces (replacing `cache.setup(...)`):

```python
--8<-- "examples/from_cashews.py:setup"
```

Locked cached function (replacing `@cache(..., lock=True)`):

```python
--8<-- "examples/from_cashews.py:locked"
```

Proactive background refresh (replacing `@cache.early(...)`):

```python
--8<-- "examples/from_cashews.py:early"
```

O(1) scoped invalidation (replacing wildcard `@cache.invalidate(...)`):

```python
--8<-- "examples/from_cashews.py:invalidate"
```

Full example: [`examples/from_cashews.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/from_cashews.py).

## Behavioral differences

- **`refresh_after=` vs. `early_ttl=`:** `cashews`'s `early_ttl="3m"` on a `10m` TTL refreshes when 3 minutes *remain*. `paceapi`'s `refresh_after=420` refreshes once 420 seconds (7 minutes) have *elapsed*.
- **No wildcard key templates:** Instead of format-string keys + `SCAN`/`delete_match`, `paceapi` structures entries by `(namespace, entity, resource)` so invalidating all pages for a user is a single O(1) write.
- **Explicit TTL units:** Pass numeric seconds (`ttl=600`) rather than duration strings (`"10m"`).
- **Typed Pydantic round-trips & deploy isolation:** Return type annotations preserve models and automatically fingerprint schemas; `release=` prevents rolling-deploy conflicts ([Deploys and schema changes](../learn/caching/deploys.md)).
- **Graceful shutdown for background refreshes:** Call `await cache.drain()` in your app lifespan shutdown hook ([Stampedes and stale values](../learn/caching/stampedes.md#stale-while-revalidate-and-proactive-refresh)).
- **No disk backend or hit-rate decorator (`@cache.hit`):** Built-in stores are memory, Redis/Valkey, MongoDB, Memcached, and `TieredStore`.
