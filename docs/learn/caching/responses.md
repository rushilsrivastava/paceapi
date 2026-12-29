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

- HTTP method, declared route template, and the declared host of every `Host` route the request's host matches
- Path parameters, and the [query parameters the route declares](#query-parameters) (order-independent)
- Request headers listed in `vary=`
- For a signed-in request, the values of the credential headers and the Starlette user's identity and scopes, unless the route is `shared=True`. For a caller that [`Cache(caller=)`](#one-copy-per-user) names, the name and the scopes instead
- Additional dependency values explicitly named via `key=`

A `Host` route is found through the `routes` of the app's routers and mounts. One inside an ASGI wrapper of your own is not found: give the routes under it resource names of their own.

`key=` takes the names of endpoint arguments, or a function of them:

```python
--8<-- "tests/examples/test_cache_options.py:response-key"
```

## Query parameters

On a FastAPI route, the key holds only the query parameters that the endpoint and its dependencies declare, under the name a request gives each one (its alias, if it has one). Every other parameter is left out of the key: `?utm_source=mail` is served the response cached for the URL without it, and a caller cannot add entries to the store by adding parameters.

A Pydantic model of query parameters (`filters: Annotated[Filters, Query()]`) declares the names of its fields. The key holds the parameters a request gives under a field's name or one of its aliases, and under the parameter's own name (`filters`).

Taking the `Request` or an `HTTPConnection` changes nothing. A dependency that takes it to reach `request.app.state`, or a library that keeps it for later, leaves the key as it is.

A parameter that is read without being declared is not in the key, and every value of it is served the same cached response. That covers `request.query_params.get("sort")` in an endpoint or a dependency, and a parameter read in a middleware. Declare it on the endpoint or on a dependency. Where the names are not known ahead of time, add the query string with `key=`:

```python
--8<-- "tests/examples/test_cache_options.py:response-key-query"
```

On a route with `key=`, a response that is not `private` is sent no `max-age` unless [`client_ttl=`](#client-ttl) is set.

A security scheme is read by what it says: `APIKeyQuery`, or a class made from it, reads the parameter it names, and the other schemes in `fastapi.security` read no part of the query. A query parameter that only the cache's `caller=` key or a limit listed in `dependencies=[...]` declares is not in the key: neither changes what the endpoint returns.

The whole query string is in the key where paceapi cannot tell what is declared:

- A model of query parameters can read parameters that its fields do not name. It sets `extra="allow"` or `extra="forbid"`, or it runs code of its own on the query before its fields are checked: an `__init__`, a model validator with `mode="before"` or `mode="wrap"`, a `root_validator` or its own `__get_pydantic_core_schema__`. A `RootModel` is one too. A model with `extra="forbid"` answers `422` to a request that carries any other parameter, and that response is not cached.
- A model's parameter has a validator or other metadata beside `Query()`, as in `Annotated[Filters, BeforeValidator(rename), Query()]`.
- A model is not built yet: it sets `defer_build=True` or names a type that is defined after it, and nothing has built it since. `Filters.model_rebuild()` builds it.
- A query parameter's type has a model beside another type (`Filters | None`).
- A query parameter, or a field of a model of them, has a `validation_alias` that is not a string.
- The app runs on Pydantic 1 and the route declares a query parameter.
- The route is a plain Starlette route, or the response is cached by [`ResponseCacheMiddleware`](#app-wide-response-cache-middleware).

## Resource names

The first argument is the resource the responses are cached under: the name that `ns.invalidate("name")` and `@ns.invalidates("name")` take. Without it, the resource is the endpoint's name:

```python
--8<-- "tests/examples/test_cache_options.py:response-unnamed"
```

- **Renaming the endpoint renames the resource:** Pass the resource explicitly on a route that is invalidated by name, or change the `invalidate` calls with the rename.
- **Same name, same resource:** Two endpoints with the same name in one namespace are invalidated together. Their responses are cached separately when their routes differ, because the declared route is part of the cache key.
- **The name is the function's `__name__`:** An endpoint wrapped by a decorator that does not use `functools.wraps` has the wrapper's name. Pass the resource explicitly there.
- **Endpoints without a name of their own:** A lambda, a `functools.partial` and a method of a class-based view (every view's is `get`) have to be given a resource. Without one, decoration raises `TypeError`.
- **Parentheses are required:** `@ns.response` without them raises `TypeError` at decoration time.

`@ns.cached` and `ResponseCacheMiddleware` always take a resource.

## Per-caller and shared responses

A cached response is never sent to a caller it was not made for. A request is signed in when it carries a credential header (`Authorization` or `Cookie`, unless the cache names others) or when Starlette's `AuthenticationMiddleware` has authenticated it. On a FastAPI route, a header that one of the route's [security schemes](#fastapi-security-schemes) reads is a credential header too.

- **Not signed in:** Requests share one cached copy.
- **Signed in, caller unknown (default):** The request is not cached. The endpoint runs, and a warning is logged once per route.
- **Signed in, caller known:** The request gets its own cached copy. The cache knows the caller in three cases:
    - **`Cache(credentials=[...])`:** You name the request headers your callers sign in with. Copies are keyed on a digest of those headers' values. This relies on the headers identifying the user (see the warning below).
    - **Starlette authentication:** `AuthenticationMiddleware` has authenticated the request and the user's `identity` is a string, an integer or a UUID. No `credentials=` is needed. The identity and the request's scopes (`request.auth.scopes`) are part of the key, in addition to the credential headers. For a caller that `Cache(caller=)` names, the name takes the identity's place.
    - **`Cache(caller=key)`:** Your own key returns who the request is from. Copies are keyed on that name instead of the credential headers' values, so one user has one copy across tokens and cookies. See [One copy per user](#one-copy-per-user).
- **`shared=True`:** One copy for every caller the route's dependencies admit. Use it when the response is the same for everyone.
- **`Cache-Control: private`:** Sent on every response the endpoint returns to a signed-in request, on either kind of route and whether or not it was cached, so shared proxies and CDNs do not store it. An endpoint's own `Cache-Control: public` is removed from such a response (logged once per route). Two paths are not covered and are sent as they are: an `HTTPException` the endpoint raises, and a request whose method is not in `methods=`.
- **`entity=`:** Names what the response is about (a parameter name or a callable over endpoint parameters) and enables `users.entity(id).invalidate()`. It does not affect who may be sent the response. If `entity=` evaluates to `None` or to blank text (a path parameter of `%20`, an empty query parameter), the decorator bypasses the cache and the endpoint answers. This bypass applies only to decorators. Validate the ID from the request before calling `users.entity(id).invalidate()` directly because `entity()` raises `ValueError` for an empty or whitespace-only string. A parameter named by `entity=` must be annotated `str`, `int`, or `UUID`; pass a callable for anything else (`entity=lambda user: user.id`).

To cache a copy per caller, name the headers your callers sign in with when you create the cache:

```python
--8<-- "examples/cache_responses.py:cache"
```

List every header a caller can sign in with. A request that carries none of them is treated as not signed in and shares the anonymous copy, so leaving `Cookie` out of the list makes a request that carries only a cookie anonymous. An API that also takes keys in another header lists that header too:

```python
--8<-- "tests/examples/test_cache_options.py:credentials"
```

With Starlette's `AuthenticationMiddleware`, the cache reads `request.user.identity` and needs no `credentials=`. Starlette's `BaseUser` does not define `identity`, so give your user class an `identity` property that returns a string, an integer or a UUID. A user without one is not cached. The identity must be unique across the whole app: if IDs repeat between tenants, include the tenant in it.

```python
--8<-- "tests/examples/test_cache_options.py:authenticated-user"
```

A `shared=True` route whose response is the same for every signed-in user:

```python
--8<-- "tests/examples/test_cache_options.py:response-shared"
```

Trade-offs of per-caller copies:

- **One copy per credential, not per user:** A rotated token starts with an empty cache, and old copies expire by TTL. `users.entity(id).invalidate()` still invalidates all of them. [`Cache(caller=)`](#one-copy-per-user) caches per user instead.
- **Cookies:** The whole `Cookie` header is part of the key, so a changed cookie (analytics IDs, consent choices) starts a new copy. Browsers send cookies to most public sites: mark public routes `shared=True`, or they are cached per browser. Test clients send no cookies by default and will not reveal this.

!!! warning "The credential headers must identify the user"

    With `Cache(credentials=[...])`, copies are told apart by the values of those headers, not by who your app decides the user is. Two users who arrive with the same values share a copy:

    - **A gateway's own token:** If every request carries the same `Authorization` (a gateway or service token) and the user is named in another header, list that header: `Cache(credentials=["Authorization", "X-User-Id"])`.
    - **A session ID kept across logins:** If a session cookie keeps its value when a different user signs in, rotate it at login. `key=` separates the copies in this cache only: a browser both users share sends the same `Cookie` for each, and can reuse the first user's response until its `max-age` runs out.
    - **No credential header at all:** A caller identified only by a client TLS certificate or a peer address looks anonymous and shares the anonymous copy. Leave such routes uncached.

    Starlette's `AuthenticationMiddleware` covers all three in this cache: the user it authenticates is part of the key, whatever headers the request carries. A cache with [`caller=`](#one-copy-per-user) is the exception: for a request the key names, the name is used and the authenticated user is not. A browser's cache is separate, and tells requests apart only by the headers in `Vary`. A response to a signed-in request that carries no credential header is therefore sent `Cache-Control: private, no-store`, and a session cookie that keeps its value across logins still has to be rotated at login.

    On plain Starlette, authenticate in a decorator above `@ns.response`. An endpoint that checks the caller in its own body is not run on a hit.

### One copy per user

`Cache(caller=...)` takes a [key](../rate-limiting/keys.md) that returns who a request is from, as text. A route cached with `@ns.response` then stores one copy for each name the key returns, whichever token or cookie the request carries. A user who signs in again, or whose token is refreshed, is still sent their cached copy.

```python
--8<-- "tests/examples/test_cache_options.py:caller"
```

- **The key decides who shares a copy:** Every request the key returns the same text for is sent the same cached response, without the endpoint running. The token or cookie the request carries is not part of the cache key, and neither is the user Starlette's `AuthenticationMiddleware` authenticated.
- **A key called with the request:** A key with one parameter annotated `Request` or `HTTPConnection` is called with the request, on FastAPI and on plain Starlette. `RequestHeader("X-User-Id")` is such a key.
- **A key FastAPI resolves:** Any other key becomes a FastAPI dependency of every route this cache caches without `shared=True`, and FastAPI fills in its parameters as it does for any dependency (`Depends`, `Header()`, a security scheme). It can use the app's own sign-in dependency, which FastAPI resolves once per request as it does for any shared dependency. A security scheme the key depends on applies to each of those routes, and the header it reads is a credential header there. Such a key cannot be used on a plain Starlette endpoint.
- **A key that could be either is rejected** when a route is decorated. That is a key whose first parameter might be the request and does not say so: it has no annotation (as in a lambda), its annotation cannot be read at that point (a name imported under `TYPE_CHECKING`, or defined later), or it is followed by parameters with defaults. Called the wrong way, such a key would name callers by the wrong value. `client_ip`, a key that falls back to it such as `first_of(..., client_ip)`, and `authenticated_user` are rejected when the cache is created: an address is shared by many callers, and `authenticated_user` falls back to a display name.
- **`None` means not signed in:** For a request the key returns `None` or blank text for, the cache behaves as it does without `caller=`: the request shares the anonymous copy unless it carries a credential header. Return `None` only for a request that is not signed in.
- **The key runs on every request** to those routes, including methods the route does not cache and while the cache is disabled. If the key, or a dependency it uses, raises `HTTPException(401)` for a visitor, those routes reject visitors. Use a sign-in dependency that returns `None` for a visitor, as above, when visitors may read some of them.
- **`shared=True` routes do not call the key.** Neither do `ResponseCacheMiddleware` and `CoalescingMiddleware`, which tell callers apart by their own `entity=` and `credentials=`: a caller the key knows by something else is anonymous to them.
- **`entity=` is still what invalidation goes by:** `users.entity(id).invalidate()` invalidates the copies of routes that name that entity. The caller's name is not an entity.

!!! warning "The name must come from what your app has verified"

    The cache sends a named caller their copy without running the endpoint, so the checks in the endpoint's body do not run on a hit. Return a name taken from the session or token your sign-in has verified, as the example does.

    - **A value the client chooses is not a name:** A key that reads a query or path parameter, or a request header the client can set, lets one client ask for another's cached responses. `RequestHeader` is safe only for a header your own gateway sets and removes from incoming requests.
    - **Unique across the app:** If user IDs repeat between tenants, include the tenant in the name.

If one user can hold credentials that are not allowed the same, such as a full session and a read-only API token, return what the credential may do along with the user. Otherwise the token is sent what was cached for the full session.

```python
--8<-- "tests/examples/test_cache_options.py:caller-permissions"
```

With Starlette's `AuthenticationMiddleware`, the request's scopes (`request.auth.scopes`) are part of the cache key along with the name, so a user's requests with different scopes are cached separately without the key saying so. A request whose scopes are not strings is not cached.

Two things change for a caller the key names:

- **Browsers:** A browser's cache tells requests apart only by the headers in `Vary`, and cannot see the key. If the request carries no credential header, the response is sent `Cache-Control: private, no-store`. The credential headers are those in `credentials=` (`Authorization` and `Cookie` when it is not set) and any a security scheme of the route reads. If your callers sign in with another header, list it in `credentials=` along with the others. A header that a proxy adds, such as `X-Forwarded-User`, is not one the browser sends, so `Vary` on it does not separate users in a browser's cache. Keep the header the browser sends, usually `Cookie`, in `credentials=` as well.
- **`Vary` on a credential header:** A response that sets `Vary: Cookie` or `Vary: Authorization` itself is not cached unless the route lists that header in `vary=`. The caller's name does not cover the header's value.

### FastAPI security schemes

A security scheme from `fastapi.security` (`APIKeyHeader`, `APIKeyCookie`, `HTTPBearer`, `HTTPBasic`, `OAuth2PasswordBearer`, ...) reads a caller's credentials from a request header. paceapi finds the schemes among a route's dependencies, including those of its routers and of the app, those put in place with `dependency_overrides` and those wrapped with `functools.partial` or `functools.wraps`, and treats the header each one reads as a credential header on that route, whether or not `credentials=` lists it:

- **Listed in `credentials=`:** each caller gets a cached copy, as above.
- **Not listed:** a request that carries the header is not cached. The endpoint runs, the response is sent `Cache-Control: private` with the header in `Vary`, and a warning names the header once per route. A request without the header (on a route where the scheme is optional) is cached as usual. The exception is a request that Starlette's `AuthenticationMiddleware` has authenticated as a user with an `identity`: it is cached per user as [above](#per-caller-and-shared-responses), and the header's value is part of the key.

```python
--8<-- "tests/examples/test_cache_options.py:security-scheme"
```

An `APIKeyHeader` scheme reads the header it names, an `APIKeyCookie` scheme reads `Cookie`, and every other scheme in `fastapi.security` reads `Authorization`. A key in the query string (`APIKeyQuery`) is already part of the cache key. A scheme class of your own is assumed to read `Authorization`. A header that such a class reads instead, or that a dependency of your own reads (`x_token: Annotated[str, Header()]`), is not detected: list it in `credentials=`.

## What is cached

A cached response is its status code, headers, and body bytes. A hit sends them again unchanged: nothing is validated or serialized.

- Returning a `Response` caches that response.
- Returning a Python value or model from a FastAPI endpoint caches the response FastAPI builds from it: validated and serialized with the route's `response_model=` and `response_model_*` settings, with the route's status code and response class. The endpoint's return annotation does not matter, and a value FastAPI cannot serialize is the same error as without the decorator.

```python
--8<-- "tests/examples/test_cache_options.py:response-model"
```

Headers a dependency sets on the `Response` parameter before the endpoint runs, such as rate limit headers, are sent with every response and are not stored. Headers the endpoint sets on it are stored with the response and replace a dependency's header of the same name. Headers that describe one request are never stored, whoever set them: rate limit headers, `Retry-After`, `Date`, `Age` and `Server`.

A stored response has no schema fingerprint. After a response model changes, entries stored before the change are served in the old shape until their TTL ends, unless the cache has a [`release=`](deploys.md) or you raise the namespace's `schema=`.

Responses are **not** cached if they:

- Return a non-2xx or partial (`206`) status
- Set `Set-Cookie`
- Return a `StreamingResponse`, a `FileResponse`, or a `Response` with an attached `background` task (also when the route's `response_class=` is one whose body is not in memory)
- Emit `Cache-Control: no-store` or `no-cache`
- Emit `Cache-Control: private`, unless the copy is one caller's own (a signed-in request on a route without `shared=True`)
- Emit a `Vary` header referencing a request header absent from `vary=` (credential headers count on routes without `shared=True`, except for a caller that `Cache(caller=)` names)
- Answer a request that was signed in or out while the endpoint ran, on a route without `shared=True`. Authenticate in a dependency, or in a decorator above `@ns.response`, so the caller is known before the cache is read

A response that sets a cookie, has a body that is not in memory, has a background task, or has a `Vary` header that `vary=` does not list is logged at `WARNING` on the `paceapi` logger, once per route and reason, with the endpoint's name and what to change. A status that is not cached and the endpoint's own `no-store`, `no-cache`, `private` or `Vary: *` are not logged.

Note: FastAPI `BackgroundTasks` parameters are not executed on cache hits—avoid attaching required per-request side effects to cached routes.

Responses are cached for the namespace's TTL unless the route passes `ttl=`:

```python
--8<-- "tests/examples/test_cache_options.py:response-ttl"
```

## Client TTL

A cached response tells its recipient to keep it for as long as the cache will: `Cache-Control: max-age` is the seconds the response has left in the cache. A response to a signed-in request is also `private`, so only the caller's browser keeps it; any other may be kept by a CDN or proxy on the way. `client_ttl=` replaces the default with a fixed number of seconds. Set it on the `Cache`, on a namespace or on a route; the route's value overrides the namespace's, which overrides the cache's:

```python
--8<-- "tests/examples/test_cache_options.py:client-ttl"
```

- **Invalidation does not reach a client's copy:** A browser or CDN that has a response reuses it until `max-age` runs out, whatever is invalidated on the server. Where a caller must see a change at once, set `client_ttl=0`.
- **`client_ttl=0`:** Sends `max-age=0`. The client asks again every time, and is answered with `304 Not Modified` and no body while its copy is current.
- **For every route:** `Cache(client_ttl=0)` sets it for the whole app.
- **Responses that are not `private`, on a route with `key=` or an `entity=` that is not a path parameter:** No `max-age` is sent unless `client_ttl=` is set, on the route, the namespace or the cache. Such a response may be stored by a CDN or proxy, which tells responses apart by the URL and the headers in `Vary`. It cannot see what `key=` reads, or an entity that comes from a header, the query or a dependency, and would serve one caller the response made for another. A response to a signed-in request is `private`, is kept only by that caller's browser, and is sent `max-age` on every route.
- **Routes guarded by a header the cache does not know:** A response to a request that is not signed in is sent without `private`, so a CDN may store it and serve it without your app being asked. If a dependency of your own checks a header that is not a credential header (`x_token: Annotated[str, Header()]`), list it in `credentials=`: requests that carry it are then signed in. See [FastAPI security schemes](#fastapi-security-schemes).
- **A `Cache-Control` set by the endpoint:** Is sent as it is, and `client_ttl` does not apply.

## HTTP headers

- **`ETag`:** Generated from content; matching `If-None-Match` requests receive `304 Not Modified` with an empty body.
- **`Cache-Control`:** A cached response is sent with `max-age` set to the seconds it has left in the cache, so a browser's or a CDN's copy expires when the cache's does. `client_ttl=` sets a fixed `max-age` instead, and a response that is not `private` is sent none by default on a route with `key=` or an `entity=` that is not a path parameter: see [Client TTL](#client-ttl). Responses to signed-in requests add `private`. A `Cache-Control` set by the endpoint is preserved, with `private` added and `public` removed for signed-in requests. A signed-in request that carries no credential header is sent `private, no-store`, added to the endpoint's own `Cache-Control` if it set one, unless the route is `shared=True`: a browser's cache could not tell that caller from the next.
    - A response that is not cached is sent without `max-age`. One that was made and could not be stored, because the store failed or an invalidation arrived while the endpoint ran, is sent `max-age=0` in place of the seconds it has left; a `client_ttl=` is sent as given. `ResponseCacheMiddleware` passes a request through when the store cannot be read, and that response is sent without `max-age`.
- **`Vary`:** Appends `vary=` headers to any existing `Vary` header, plus the credential headers on routes without `shared=True` and on any response to a signed-in request.
- **`Cache-Status`** ([RFC 9211](https://www.rfc-editor.org/rfc/rfc9211)):

| `Cache-Status` | Meaning |
|---|---|
| `paceapi; hit; ttl=41` | Served from cache with 41s remaining |
| `paceapi; fwd=miss; stored` | Computed by endpoint and stored |
| `paceapi; fwd=miss` | Computed by endpoint, not cacheable |
| `paceapi; fwd=request; stored` | Recomputed due to client `no-cache` and stored |
| `paceapi; fwd=bypass` | Cache skipped (e.g., client `no-store`, `entity=` evaluated to `None` or blank text, or a signed-in request whose caller the cache does not know) |

## Client cache directives

- `Cache-Control: no-cache` forces endpoint execution and refreshes the cached entry.
- `Cache-Control: no-store` bypasses reading and writing the cache.

Because clients can trigger recomputation with `no-cache`, pair expensive cached routes with a [rate limit](../rate-limiting/first-steps.md).

## Concurrent misses

`@ns.response` does not coalesce concurrent misses. Requests that arrive together for a response that is not cached yet each run the endpoint and each store the result: 16 simultaneous requests for one cold key run it 16 times. (`get_or_set` and `@ns.cached` load once per process; see [Stampedes and stale values](stampedes.md).)

To collapse such a burst, add [`CoalescingMiddleware`](../traffic/coalescing.md) to the app. It coalesces `GET` requests: one runs the endpoint and its response is stored, the requests waiting on it are sent the same response (its `Cache-Status: paceapi; fwd=miss; stored` included), and the next request is a hit.

- **Which responses are shared:** Only a response the cache would store, with a `Content-Length` of at most `max_body` (1 MiB by default). Otherwise each waiting request reaches the route itself: it is answered from the cache if the first response was stored by then, as one longer than `max_body` is, and runs the endpoint if the first request failed or was cancelled ([Which responses are shared](../traffic/coalescing.md#which-responses-are-shared)).
- **Which callers coalesce:** Requests coalesce only when their credential headers (`Authorization` and `Cookie` by default) carry the same values. Requests with the same values are treated as one caller and sent one response; requests that carry no credentials coalesce with each other. A user signed in by Starlette's `AuthenticationMiddleware` is told apart as well: put it outside `CoalescingMiddleware`, and a user's requests coalesce only with that user's own ([Signed-in users](../traffic/coalescing.md#signed-in-users)). Callers that a dependency identifies from another header are not told apart: pass every such header in `CoalescingMiddleware(credentials=[...])`, the ones in `Cache(credentials=[...])` included, and do not coalesce a route whose callers are told apart by something outside the headers, such as a client certificate ([Request matching rules](../traffic/coalescing.md#request-matching-rules)).
- **Process-local:** Each worker coalesces its own requests, so a burst spread over four workers runs the endpoint up to four times for each group of matching requests.
- **Placement:** Waiting requests do not reach the app, so route dependencies and route-level rate limits run once per coalesced burst. See [Trade-offs](../traffic/coalescing.md#trade-offs), and [Middleware order](../traffic/together.md) for where it sits among rate limits, deadlines and concurrency limits.

## Non-GET methods

`GET` and `HEAD` are cached by default. Pass `methods=` to cache other methods; methods with request bodies also require `key=` to specify which body fields form the key.

```python
--8<-- "tests/examples/test_cache_options.py:response-methods"
```

## App-wide response cache middleware

For public responses that should bypass routing and dependencies entirely, use [`ResponseCacheMiddleware`][paceapi.integrations.starlette.ResponseCacheMiddleware]:

```python
--8<-- "examples/cache_middleware.py:middleware"
```

Full example: [`examples/cache_middleware.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/cache_middleware.py).

Key differences from `@ns.response`:

- **Runs before the app:** Requests with `Authorization` or `Cookie` bypass the middleware by default. So does a request Starlette's `AuthenticationMiddleware` has authenticated, when that middleware is added after this one and so runs first. If it runs inside this middleware instead, the response to a request it authenticated is not stored, but that request can still be served a response cached for anonymous requests. `credentials=` defaults to the cache's; pass a full replacement list to override it for this middleware. For a fully public site whose only cookies are ones your pages never read, pass `credentials=[]`; otherwise every browser carrying any cookie bypasses the cache.
- **Bypassed routes skip route dependencies:** Place rate limits that must count cache hits *outside* `ResponseCacheMiddleware` (see [Middleware order](../traffic/together.md#with-a-response-cache)).
- **FastAPI security schemes:** The middleware looks a request up before it is matched to a route, so it cannot know in advance which header a route's [security scheme](#fastapi-security-schemes) reads. Without `entity=`, it stores nothing for a route whose scheme reads a header that is not in `credentials=`, and logs one warning that names the route and the header. List the header: requests that carry it then bypass the middleware, and the rest are cached. Two cases are not detected: a middleware between this one and the route that copies the ASGI scope hides the route, and a frontend served with `app.frontend()` directly on the app has no route to read (one served by an included router is detected).
- **Keying & methods:** Keys on scheme, host, path, query, and `vary=`. Caches `GET` only (`HEAD` passes through). Adds `vary=` and `credentials=` headers to response `Vary`.
- **Buffering:** Buffers cacheable responses up to `max_body` (1 MiB default). Event streams, uncacheable statuses/headers, and bodies exceeding `max_body` stream through unbuffered. Non-SSE streaming responses and responses with background tasks under `max_body` *are* cached (background tasks do not rerun on hits).
- **Middleware that adds `Vary`:** Place `CORSMiddleware` (`Vary: Origin`) and `GZipMiddleware` (`Vary: Accept-Encoding`) *outside* `ResponseCacheMiddleware`, or include their headers in `vary=`.
- **Optional `entity=`:** Accepts a connection key function for per-caller middleware caching. Because the app does not run on hits, `entity=` must only read unforgeable credentials (and revoked tokens remain cached until TTL expiry). Per-caller entries are invalidated via `pages.entity(key).invalidate("public")` or `pages.invalidate()`.
- **Client TTL:** `max-age` is sent as for `@ns.response`: see [Client TTL](#client-ttl). A route behind the middleware that caches its own responses leaves `max-age` to the middleware for a response the middleware buffers, unless the route sets `client_ttl=`.

Pass `ttl=` to cache the middleware's responses for a different time than the namespace's TTL:

```python
--8<-- "tests/examples/test_cache_options.py:middleware-ttl"
```

If callers are identified by another header, pass the complete list in `credentials=`:

```python
--8<-- "tests/examples/test_cache_options.py:middleware-credentials"
```

List request headers that change the response in `vary=`:

```python
--8<-- "tests/examples/test_cache_options.py:middleware-vary"
```

Set the largest body that is buffered and cached, in bytes, with `max_body=`:

```python
--8<-- "tests/examples/test_cache_options.py:middleware-max-body"
```

With `entity=`, each caller the key identifies gets cached responses of their own:

```python
--8<-- "tests/examples/test_cache_options.py:middleware-entity"
```

Rule of thumb: use `@ns.response` for authenticated routes (runs after auth, per caller with `credentials=`) and `ResponseCacheMiddleware` for public pages.
