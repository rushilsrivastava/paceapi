# Migrating from `fastapi-cache2`

Guide for migrating FastAPI caching from [fastapi-cache2](https://github.com/long2ice/fastapi-cache) (v0.2.2) to `paceapi`.

See [Migrating to `paceapi`](index.md#general-differences-across-all-migrations) for shared defaults (no globals, Redis cutover, fail-open reads).

## API mapping

| `fastapi-cache2` | `paceapi` |
|---|---|
| `FastAPICache.init(RedisBackend(redis), prefix="myapp")` | `cache = Cache(RedisStore(redis), prefix="myapp")` (no global singleton or startup init) |
| `InMemoryBackend()` | `Cache()` (default in-memory store) |
| `@cache(expire=60)` on a route | `@pages.response("articles", ttl=60)` ([Caching responses](../learn/caching/responses.md)) |
| `@cache(expire=60)` on a helper function | `@pages.cached("rates", ttl=60)` (`async def` only; [Caching functions](../learn/caching/functions.md)) |
| `expire=` on `init` | `ttl=` on `Cache` or `Namespace` |
| `namespace="articles"` | `pages = cache.namespace("page")` + resource name on decorators |
| `key_builder=` | `entity=`, `vary=`, and `key=` |
| `coder=JsonCoder` | Nothing on a route: `@ns.response` caches the response as sent. `@ns.cached` values default to JSON with Pydantic typed round-trips |
| `coder=PickleCoder` | Nothing on a route. For `@ns.cached` values, `serializer=PickleSerializer()` (trusted stores only) |
| Custom `Coder` class | Nothing on a route. For `@ns.cached` values, a [`Serializer`][paceapi.cache.serializers.Serializer] instance |
| `await FastAPICache.clear(namespace="articles")` | `await pages.invalidate("articles")` or `@pages.invalidates("articles")` ([Invalidation](../learn/caching/invalidation.md)) |
| `await FastAPICache.clear(key=...)` | `await pages.delete("name")` |
| `cache_status_header="X-FastAPI-Cache"` | Standard `Cache-Status` header (RFC 9211) |
| `enable=False` | `Cache(enabled=False)` and `cache.disabled()` in tests |
| `FastAPICache.reset()` in tests | Instantiate a fresh `Cache()` per test |
| `injected_dependency_namespace=` | Not needed |

## Migrated app example

Cache and namespaces:

```python
--8<-- "examples/from_fastapi_cache.py:setup"
```

```python
--8<-- "examples/from_fastapi_cache.py:namespaces"
```

Public cached route:

```python
--8<-- "examples/from_fastapi_cache.py:route"
```

Per-user cached route:

```python
--8<-- "examples/from_fastapi_cache.py:per_user"
```

Declarative invalidation on write:

```python
--8<-- "examples/from_fastapi_cache.py:clear"
```

Cached async helper function:

```python
--8<-- "examples/from_fastapi_cache.py:function"
```

Custom / pickle serializer on a namespace:

```python
--8<-- "examples/from_fastapi_cache.py:coder"
```

Full example: [`examples/from_fastapi_cache.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/from_fastapi_cache.py).

## Behavioral differences

- **Request-based response keys:** `@ns.response` keys on method, route template, path params, the query params the route declares, and `vary=`—not `str()` of all endpoint arguments—so DB sessions never cause cache misses. As in fastapi-cache2, a query parameter the route does not declare makes no new entry: see [Query parameters](../learn/caching/responses.md#query-parameters).
- **Signed-in requests:** Requests with `Authorization` or `Cookie` are not cached on `@ns.response` routes until the cache is created with `credentials=[...]` or `caller=key`. With `credentials=`, each token or cookie value gets its own cached copy. With `caller=`, each user the key names gets one. Both are sent as `Cache-Control: private`. Pass `shared=True` where every caller gets the same response.
- **Client TTL:** As in fastapi-cache2, a cached response is sent with `Cache-Control: max-age` set to the seconds it has left in the cache. `client_ttl=` sets a fixed value on the `Cache`, a namespace or a route. Set `client_ttl=0` where a caller must see a change at once: invalidation does not reach a browser's copy. Unlike fastapi-cache2, a response that is not `private` is sent no `max-age` on a route with `key=`, or with an `entity=` that is not a path parameter, unless `client_ttl=` is set: see [Client TTL](../learn/caching/responses.md#client-ttl).
- **Deterministic `ETag` & full HTTP parsing:** `ETag` is content-hashed (consistent across workers, unlike Python `hash()`). `If-None-Match` supports tag lists, weak tags, and `*`; request `Cache-Control` parses multi-directive headers properly.
- **Preserved `Response` status & headers:** Returned `JSONResponse`/`Response` instances preserve status codes and headers on cache hits. Non-2xx, `Set-Cookie`, streamed, background-task, and `no-store` responses are not cached.
- **Responses cached as sent:** `@ns.response` stores the response FastAPI builds, with `response_model=` applied, and a hit serializes nothing. A namespace's `serializer=` applies to `@ns.cached`, `get` and `set` values, which must match their declared return type (or `type=`).
- **O(1) invalidation:** Replaces a single generation token instead of running blocking `KEYS` + `DEL` Lua loops, and prevents in-flight stale loads from overwriting fresh invalidations.
- **Additional HTTP methods:** Supports `GET`, `HEAD`, and custom `methods=` (with `key=` for body-bearing methods).
- **Store error handling:** Reads fail open with rate-limited `WARNING` logging (once/minute) and observer events; invalidations/writes raise store errors.
- **Clean keyspace on cutover:** Old `fastapi-cache2` keys without an expiry remain in Redis until you delete their prefix after migration.

## Not supported

- DynamoDB backend (built-in stores are memory, Redis/Valkey, MongoDB, and Memcached; implement [`CacheStore`][paceapi.stores.caching.CacheStore] for custom backends).
- Custom cache-status header names (always RFC 9211 `Cache-Status`).
- Key builders taking `(request, response)` (pass endpoint/dependency parameters to `key=`).

## New capabilities unlocked

- [Four-level O(1) invalidation](../learn/caching/invalidation.md)
- [Release isolation & automatic schema fingerprinting](../learn/caching/deploys.md)
- [Single-flight, distributed locks, and stale-while-revalidate](../learn/caching/stampedes.md)
- Typed round-trip deserialization for Pydantic models, `Decimal`, dates, and more
