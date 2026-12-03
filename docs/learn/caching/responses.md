# Caching responses

`@ns.response` caches HTTP endpoint responses with built-in `ETag`/`304`, `Cache-Control`, `Vary`, and `Cache-Status` support.

```python
--8<-- "examples/cache_responses.py:responses"
```

Full example: [`examples/cache_responses.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/cache_responses.py).

## Runs after authentication

Place `@ns.response` below the route decorator (`@app.get(...)`). FastAPI runs all route dependencies (including authentication) before invoking the endpoint, so cached responses are never served to unauthenticated callers.

On plain Starlette endpoints without FastAPI dependencies, place any auth decorator above `@ns.response`.

## Cache key composition

Response keys are derived from the HTTP request, not arbitrary endpoint parameters (so DB sessions or clients never pollute keys):

- HTTP method and declared route template
- Path parameters and normalized query parameters (order-independent)
- Request headers listed in `vary=`
- Additional dependency values explicitly named via `key=`

## Public vs. per-user responses

Prevent cross-user cache leaks explicitly:

- **`entity=`**: partitions cached responses per entity (parameter name or callable over endpoint parameters, e.g. authenticated user ID) and enables `users.entity(id).invalidate()`. If `entity=` evaluates to `None`, the cache is bypassed.
- **`private=True`**: emits `Cache-Control: private` so shared proxies/CDNs do not store the response. Requires `entity=`, `key=`, or `vary=` containing `Authorization` or `Cookie`.
- **`shared=True`**: explicitly opts in to serving one shared cached response to authenticated callers.

Without `entity=`, `key=`, `shared=True`, or `vary=` covering credentials, any request carrying an `Authorization` header or `Cookie` bypasses the cache (logged once per route with guidance).

Browsers send cookies to most public sites (analytics IDs, consent choices), so a public route without `shared=True` serves almost nothing from cache in production. Test clients send no cookies by default and will not reveal this.

!!! warning "Using `key=` with authenticated routes"

    Because `key=` is assumed to partition callers, routes with `key=` will cache requests carrying credentials. If `key=` does not include caller identity (e.g., only a currency or page), also pass `entity=` (for per-user caching) or `shared=True` (if sharing is intentional).

    The same applies to a `entity=` that names a resource rather than a caller (a product or tenant ID, used so one page can be invalidated on its own): credentialed requests are cached under that entity, so any per-caller content in the response is served to the next caller. Include caller identity in the scope, or keep per-caller content out of the cached response.

## What is cached

- Returning a `Response` caches its status code, headers, and raw body bytes.
- Returning a Python value/model caches the typed value; FastAPI renders the HTTP response on each hit. Values must match the declared return annotation strictly (or pass `type=` when using `response_model=` without an annotation); mismatches are served uncached and logged.

Responses are **not** cached if they:

- Return a non-2xx or partial (`206`) status
- Set `Set-Cookie`
- Return a `StreamingResponse` or a `Response` with an attached `background` task
- Emit `Cache-Control: no-store` or `no-cache`
- Emit `Cache-Control: private` without a `entity=`
- Emit a `Vary` header referencing a request header absent from `vary=`

Note: FastAPI `BackgroundTasks` parameters are not executed on cache hits—avoid attaching required per-request side effects to cached routes.

## HTTP headers

- **`ETag`:** Generated from content; matching `If-None-Match` requests receive `304 Not Modified` with an empty body.
- **`Cache-Control`:** Controlled independently from server `ttl=` via `client_ttl=` and `private=True`. Any `Cache-Control` already set by the endpoint is preserved (with `private` appended if `private=True`).
    - When setting `client_ttl=` on per-user responses, include the auth header in `vary=` (e.g., `vary=["Authorization"]`) so shared browsers partition entries by user. Headers in `vary=` are also part of the server-side cache key: a rotated token starts with an empty cache, and `vary=["Cookie"]` misses whenever any cookie changes.
    - Server invalidations cannot purge browser caches; only set `client_ttl=` to staleness you can tolerate.
- **`Vary`:** Appends `vary=` headers to any existing `Vary` header.
- **`Cache-Status`** ([RFC 9211](https://www.rfc-editor.org/rfc/rfc9211)):

| `Cache-Status` | Meaning |
|---|---|
| `paceapi; hit; ttl=41` | Served from cache with 41s remaining |
| `paceapi; fwd=miss; stored` | Computed by endpoint and stored |
| `paceapi; fwd=miss` | Computed by endpoint, not cacheable |
| `paceapi; fwd=request; stored` | Recomputed due to client `no-cache` and stored |
| `paceapi; fwd=bypass` | Cache skipped (e.g., credentialed public route or client `no-store`) |

## Client cache directives

- `Cache-Control: no-cache` forces endpoint execution and refreshes the cached entry.
- `Cache-Control: no-store` bypasses reading and writing the cache.

Because clients can trigger recomputation with `no-cache`, pair expensive cached routes with a [rate limit](../rate-limiting/first-steps.md).

## Non-GET methods

`GET` and `HEAD` are cached by default. Pass `methods=` to cache other methods; methods with request bodies also require `key=` to specify which body fields form the key.

## App-wide response cache middleware

For public responses that should bypass routing and dependencies entirely, use [`ResponseCacheMiddleware`][paceapi.integrations.starlette.ResponseCacheMiddleware]:

```python
--8<-- "examples/cache_middleware.py:middleware"
```

Full example: [`examples/cache_middleware.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/cache_middleware.py).

Key differences from `@ns.response`:

- **Runs before the app:** Requests with `Authorization` or `Cookie` bypass the middleware by default. Customize `credentials=` (full replacement list) if your app authenticates via another header such as `X-API-Key`. For a fully public site whose only cookies are ones your pages never read, pass `credentials=[]`; otherwise every browser carrying any cookie bypasses the cache.
- **Bypassed routes skip route dependencies:** Place rate limits that must count cache hits *outside* `ResponseCacheMiddleware` (see [Middleware order](../traffic/together.md#with-a-response-cache)).
- **Keying & methods:** Keys on scheme, host, path, query, and `vary=`. Caches `GET` only (`HEAD` passes through). Adds `vary=` and `credentials=` headers to response `Vary`.
- **Buffering:** Buffers cacheable responses up to `max_body` (1 MiB default). Event streams, uncacheable statuses/headers, and bodies exceeding `max_body` stream through unbuffered. Non-SSE streaming responses and responses with background tasks under `max_body` *are* cached (background tasks do not rerun on hits).
- **Middleware that adds `Vary`:** Place `CORSMiddleware` (`Vary: Origin`) and `GZipMiddleware` (`Vary: Accept-Encoding`) *outside* `ResponseCacheMiddleware`, or include their headers in `vary=`.
- **Optional `entity=`:** Accepts a connection key function for per-caller middleware caching. Because the app does not run on hits, `entity=` must only read unforgeable credentials (and revoked tokens remain cached until TTL expiry). Scoped entries are invalidated via `pages.entity(key).invalidate("public")` or `pages.invalidate()`.

Rule of thumb: use `@ns.response` for authenticated/per-user routes (safe by default, runs after auth) and `ResponseCacheMiddleware` for public pages.
