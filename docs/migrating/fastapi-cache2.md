# Migrating from fastapi-cache2

This page is for an app that caches its routes with
[fastapi-cache2](https://github.com/long2ice/fastapi-cache) and is moving to
paceapi. It says what each thing you wrote becomes, what behaves differently,
and what has no equivalent.

fastapi-cache2 is described here as its source had it on 2 December 2026, at
version 0.2.2. Where this page and fastapi-cache2's own documentation disagree,
fastapi-cache2's is right about fastapi-cache2.

## What each thing becomes

| With fastapi-cache2 | With paceapi |
|---|---|
| `FastAPICache.init(RedisBackend(redis), prefix="myapp")` when the app starts | `cache = Cache(RedisStore(redis), prefix="myapp")`, an object made where your app is. Nothing is global, and nothing has to run at startup |
| `InMemoryBackend()` | `Cache()`, with no store |
| `@cache(expire=60)` under the route decorator | `@pages.response("articles", ttl=60)` under the route decorator. See [Caching responses](../learn/caching/responses.md) |
| `@cache(expire=60)` on a function that is not an endpoint | `@pages.cached("rates", ttl=60)`, on an `async` function. One that is not is refused, where fastapi-cache2 runs it in a thread. See [Caching functions](../learn/caching/functions.md) |
| `expire=` on `init` | `ttl=` on the cache, or on a namespace |
| `namespace="articles"` | A namespace you make once, `cache.namespace("page")`, and the name each decorator is given |
| `key_builder=` | Usually nothing. `scope=` says whose a response is, `vary=` names the request headers it depends on, and `key=` names anything else. See below |
| `coder=JsonCoder` | Nothing. Values are kept as JSON, and a declared type comes back as that type |
| `coder=PickleCoder` | `serializer=PickleSerializer()` on the cache or on a namespace. Unpickling runs code, with either library: only with a store that nothing you do not trust can write to |
| A `Coder` of your own | A [`Serializer`][paceapi.cache.serializers.Serializer]: an object with a `name` and three methods, where a coder is a class with two |
| `await FastAPICache.clear(namespace="articles")` | `await pages.invalidate("articles")`, or `@pages.invalidates("articles")` on the route that writes. See [Invalidation](../learn/caching/invalidation.md) |
| `await FastAPICache.clear(key=...)` | `await pages.delete("name")`, for a value you `set` yourself |
| `cache_status_header="X-FastAPI-Cache"` | Nothing. Every response says what happened in `Cache-Status` |
| `enable=False` | `Cache(enabled=False)`, and `cache.disabled()` in tests |
| `FastAPICache.reset()` between tests | Nothing. Make another `Cache` |
| `injected_dependency_namespace=` | Nothing |

## The app afterwards

The cache is an object, and so is each namespace:

```python
--8<-- "examples/from_fastapi_cache.py:setup"
```

```python
--8<-- "examples/from_fastapi_cache.py:namespaces"
```

A cached route keeps its decorator in the same place:

```python
--8<-- "examples/from_fastapi_cache.py:route"
```

A route that answers each user differently says whose each response is, where
it used to need a key builder that read the user:

```python
--8<-- "examples/from_fastapi_cache.py:per_user"
```

Clearing goes on the route that writes, and reaches only what that write made
out of date:

```python
--8<-- "examples/from_fastapi_cache.py:clear"
```

A function that is not an endpoint has a decorator of its own:

```python
--8<-- "examples/from_fastapi_cache.py:function"
```

And a coder becomes a serializer, on the namespace that needs it:

```python
--8<-- "examples/from_fastapi_cache.py:coder"
```

## What behaves differently

- **The key is made from the request, not from the endpoint's arguments.**
  fastapi-cache2's default key is a hash of the function's name and the text of
  everything it was called with, a database session or a client included. An
  argument that prints differently on each request then never hits, and the
  usual cure is a key builder for each such route. paceapi's key is the
  method, the route, the path and query parameters and the headers in `vary=`.
  Nothing else reaches it unless `key=` names it.
- **A request that says who it is from is not sent a response kept for
  anyone.** On a route with no `scope=`, `key=` or `vary=` to tell callers
  apart, a request with an `Authorization` header or a cookie is answered by
  the endpoint, and nothing is kept for it. `shared=True` says that everyone
  who is let in is sent the same.
- **The browser is told nothing unless you say so.** fastapi-cache2 sends
  `Cache-Control: max-age=` with every response, so a browser keeps it for as
  long as the server does. paceapi sends it only with `client_ttl=`, which is
  apart from `ttl=`, and `private=True` adds `private`. Either way, a
  browser that was told it may keep a response does not ask again until that
  time is up, whatever is cleared on the server meanwhile: in the app above,
  a list that was just saved to can look unchanged for half a minute.
- **An `ETag` is the same in every process.** fastapi-cache2 makes its `ETag`
  with Python's `hash()`, which differs from one process to the next, so a
  client's `If-None-Match` matches only when the same worker answers. paceapi's
  is made from the content. `If-None-Match` is read as HTTP defines it: a list
  of tags, a weak comparison, and `*`.
- **A request's `Cache-Control` is parsed.** fastapi-cache2 compares the whole
  header to `no-cache` and to `no-store`, so `no-cache, no-store` matches
  neither. paceapi reads the directives.
- **A returned `Response` keeps its status and headers.** With fastapi-cache2's
  JSON coder, the body of a returned `JSONResponse` is kept, and a hit is
  answered with the route's default status and none of its headers. paceapi
  keeps the status, the headers and the bytes.
- **Some responses are not kept at all**: one that did not succeed, sets a
  cookie, is a `Response` that is streamed or was built with a background
  task, or says `no-store` itself.
- **A value is kept as the type its endpoint declares, or not at all.**
  fastapi-cache2 encodes whatever is returned. paceapi keeps a value only if
  it is exactly the declared type and reads back equal to itself: a
  dictionary returned where a model is declared is sent and not kept, and
  that is logged. Declare what you return, or pass `type=`.
- **Clearing is one small write.** fastapi-cache2's Redis backend clears a
  namespace with `KEYS` and a `DEL` for each key, inside one script, which
  holds the server up for as long as that takes. paceapi replaces one token,
  whatever the namespace holds. See
  [why it is one step](../learn/caching/invalidation.md#why-it-is-one-step).
- **A value that was being loaded while its namespace was cleared is not
  kept.** With fastapi-cache2 it is written after the clear, and served until
  it runs out.
- **Other methods can be kept.** fastapi-cache2 keeps `GET` only. paceapi keeps
  `GET` and `HEAD`, and any method named in `methods=`, with a `key=` for one
  that has a body.
- **A failing store is quieter.** For a read, both treat it as a miss.
  fastapi-cache2 logs a warning for each request that meets it, and paceapi
  logs once a minute while it lasts and tells the cache's observers each
  time. A change is not a read. In both, clearing or invalidating raises
  what the store raised. `@ns.invalidates` does it once the endpoint has
  returned, so the endpoint's own write stands and its caller is answered
  with the error, and knows that what is kept may be out of date.
- **The cache starts empty.** The two libraries keep their values under
  different names, so nothing carries over. What fastapi-cache2 kept with an
  `expire` runs out by itself. What it kept with none, which is what it does
  unless `init` or the decorator was given one, stays in Redis until it is
  deleted: once the old app is no longer running, delete the keys under the
  prefix you gave `FastAPICache.init`.

## What has no equivalent

- The Memcached and DynamoDB backends. paceapi keeps values in memory or in
  Redis or Valkey, and a store of your own can implement
  [`CacheStore`][paceapi.stores.caching.CacheStore].
- A name of your choosing for the status header. It is `Cache-Status`, as
  [RFC 9211](https://www.rfc-editor.org/rfc/rfc9211) has it.
- A key builder that is handed the request and the response. `key=` takes a
  function of the endpoint's arguments: give the endpoint what the key needs,
  as a dependency.

## What becomes possible

- Invalidation at four levels, down to one user's one resource, with nothing
  scanned. See [Invalidation](../learn/caching/invalidation.md).
- A release that keeps its own values, so that a deploy clears nothing. See
  [Deploys and schema changes](../learn/caching/deploys.md).
- A value made once however many requests, or processes, ask for it together,
  and one served while the next is made. See
  [Stampedes and stale values](../learn/caching/stampedes.md).
- Values that come back as the types they were: a model, a `Decimal`, a date.

The whole app is in
[`examples/from_fastapi_cache.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/from_fastapi_cache.py).
