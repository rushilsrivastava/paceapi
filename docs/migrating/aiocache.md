# Migrating from `aiocache`

Guide for migrating async caching from [aiocache](https://github.com/aio-libs/aiocache) to `paceapi`.

See [Migrating to `paceapi`](index.md#general-differences-across-all-migrations) for shared defaults (no globals, Redis cutover, fail-open reads).

## API mapping

| `aiocache` | `paceapi` |
|---|---|
| `caches.set_config(...)` / `caches.set_default_cache(...)` | `cache = Cache(RedisStore(client))` (explicit instance) |
| `Cache.MEMORY` | `Cache()` (default `MemoryStore`) |
| `Cache.REDIS` + `endpoint=` / `port=` | `Cache(RedisStore(client))` with your own `redis.asyncio` client |
| `@cached(ttl=60, namespace="products", serializer=JsonSerializer())` | `@products.cached("detail", entity="sku", key=("sku",))` |
| `serializer=PickleSerializer()` | `serializer=PickleSerializer()` on `Cache` or `Namespace` (trusted stores only) |
| Custom `BaseSerializer` | [`Serializer`][paceapi.cache.serializers.Serializer] protocol |
| `key_builder=` | `entity=` + `key=` (explicit parameter names or key callable) |
| `plugins=[HitMissRatioPlugin(), TimingPlugin()]` | `Cache(observers=[...])` ([Observability](../learn/observability.md#observing-caches)) |
| `await cache.get(k)` / `set(k, v)` / `delete(k)` | `await ns.entity(id).get(r)` / `set(r, v)` / `delete(r)` (or `get_or_set`) |
| `await cache.clear(namespace="products")` | `await products.invalidate()` (O(1)) |

## Migrated app example

Namespace setup:

```python
--8<-- "examples/from_aiocache.py:setup"
```

Typed cached function (preserving Pydantic models and `Decimal` without pickle):

```python
--8<-- "examples/from_aiocache.py:cached"
```

Direct invalidation by entity or namespace:

```python
--8<-- "examples/from_aiocache.py:manual"
```

Full example: [`examples/from_aiocache.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/from_aiocache.py).

## Behavioral differences

- **Typed JSON instead of pickle for rich types:** `aiocache`'s `JsonSerializer` returns plain dicts/strings, pushing users toward `PickleSerializer` for models or `Decimal`. `paceapi` round-trips Pydantic models, `Decimal`, and dates safely over JSON with automatic schema fingerprinting.
- **Single-flight deduplication by default:** Concurrent calls for the same uncached key inside a process execute once (in `aiocache`, concurrent misses each invoke the function unless you add external locking). Add `lock=True` for best-effort cross-process coordination.
- **Explicit key arguments:** Non-serializable parameters (e.g., DB sessions) raise loudly instead of relying on `str()` repr; declare `key=(...)` to select key parameters explicitly.
- **O(1) invalidation:** `invalidate()` rotates a single generation token instead of scanning/clearing namespace keys.
- **HTTP response caching included:** For FastAPI/Starlette routes, [`@ns.response`](../learn/caching/responses.md) handles auth ordering, `ETag`/`304`, `Cache-Control`, `Vary`, and `Cache-Status` automatically.
- **No `multi_cached`:** Built-in stores are memory, Redis/Valkey (standalone and cluster), MongoDB, Memcached (`MemcachedStore`), and `TieredStore`.
