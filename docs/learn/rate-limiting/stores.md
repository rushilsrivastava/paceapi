# Stores

Rate limit counters live in a store. `paceapi` ships with an in-memory store for single-process setups and a Redis/Valkey store for multi-worker deployments.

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
- **Minimum Redis ACL commands:** A limiter needs `EVAL`, `EVALSHA`, `GET`, `MGET`, `SET`, `DEL`, and `TIME`. A cache on the same store also needs `HSET`, `HMGET`, `PEXPIRE`, and `PTTL`, plus `SCAN` and `UNLINK` for `purge()`. A `redis.asyncio.RedisCluster` client also needs `CLUSTER` and `COMMAND` to initialize.

### Memory limits (`maxmemory-policy`)

Counters expire automatically, so active memory tracks distinct callers per window. If Redis reaches `maxmemory`:

- With an eviction policy, Redis may evict active counters early (temporarily loosening limits).
- With `noeviction` (Redis default), writes fail and trigger the limiter's [failure mode](failure-modes.md).

### Custom algorithms with `RedisStore`

Built-in algorithms run inside Redis Lua scripts (1 round trip). Custom `Algorithm` implementations run their step in Python between a Lua read script and a compare-and-swap write script (2 round trips per check), and need the same `EVAL` and `EVALSHA` permissions. Under high cross-process contention on the same key, exhausted retries fail closed (deny) and log a rate-limited warning; forced charges keep retrying while the caller waits.

## Custom stores

Implement [`LimiterStore`][paceapi.stores.limiting.LimiterStore] (`apply()`), reusing [`evaluate`][paceapi.stores.limiting.evaluate] for shared evaluation logic.

If your store queues callers (e.g., around a connection pool), also implement [`QueueingStore`][paceapi.stores.limiting.QueueingStore] (`turn()`). `Limiter` acquires `turn()` before starting `store_timeout` so pool queueing is not misclassified as a server timeout. Wrapper stores should forward `turn()` to their inner store.
