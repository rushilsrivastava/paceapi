# Migrating from slowapi

This page is for an app that limits its routes with
[slowapi](https://github.com/laurentS/slowapi) and is moving to paceapi. It
says what each thing you wrote becomes, what behaves differently, and what has
no equivalent.

slowapi is described here as its documentation and source had it on
1 December 2026, at version 0.1.10. Where this page and slowapi's own
documentation disagree, slowapi's is right about slowapi.

## What each thing becomes

| With slowapi | With paceapi |
|---|---|
| `Limiter(key_func=get_remote_address)` | `Limiter()`. Each limit names its own key, and the caller's address is the default |
| `app.state.limiter = limiter` and `app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)` | Nothing. A limit is a dependency, and its 429 is an `HTTPException` that FastAPI already sends |
| `@limiter.limit("5/minute")` below the route decorator, on an endpoint that takes `request: Request` | `dependencies=[Depends(limiter.limit("5/minute"))]` on the route. The endpoint's signature is left alone |
| `key_func=` | `key=`. See [Keys](../learn/rate-limiting/keys.md) |
| `default_limits=[...]` | A limit in the `dependencies` of a router or of the app |
| `application_limits=[...]` | [`PaceMiddleware`](../learn/rate-limiting/starlette.md) with a `limit`, which is one allowance for the whole app |
| `@limiter.shared_limit("10/minute", scope="reports")` | `limiter.limit("10/minute", scope="reports")` on each route that shares it |
| `@limiter.exempt` | No decorator. Leave the route off the router that carries the limit |
| `exempt_when=` | A key that returns `None`, with `on_missing_key="skip"` |
| `cost=` | `cost=`, a number or a dependency. See [Several limits](../learn/rate-limiting/several-limits.md) |
| A function in place of the limit string | A rate that is a dependency, which can depend on the signed-in user |
| `per_method=True` | Nothing. A route's own allowance is already kept for each method |
| `headers_enabled=True`, and `response: Response` on the endpoint | On by default. `Limiter(headers=None)` turns them off |
| `storage_uri="redis://..."` | `Limiter(RedisStore(client))`, with a client your app makes. See [Stores](../learn/rate-limiting/stores.md) |
| `strategy=` | `algorithm=`. See [Algorithms](../concepts/algorithms.md) |
| `swallow_errors=True` | `on_store_error="allow"`, which is the default. See [Failure modes](../learn/rate-limiting/failure-modes.md) |
| `in_memory_fallback_enabled=True` | `fallback=MemoryStore()` |
| `key_prefix=` | `prefix=` |
| `enabled=False` | `Limiter(enabled=False)`, and `limiter.disabled()` in tests |
| `error_message=` | An exception handler for `RateLimitExceeded`. See [Headers and errors](../learn/rate-limiting/headers-and-errors.md#the-429-response) |

## The app afterwards

A default for every route becomes a limit on a router:

```python
--8<-- "examples/from_slowapi.py:default"
```

A limit on one route is a dependency of that route:

```python
--8<-- "examples/from_slowapi.py:route"
```

A shared limit is one limit with a `scope`, given to each route that shares it:

```python
--8<-- "examples/from_slowapi.py:shared"
```

And an exempt route is one that is not on the router:

```python
--8<-- "examples/from_slowapi.py:exempt"
```

## What behaves differently

- **A route's own limit adds to the default.** In slowapi a route's limit
  replaces the default limits unless you pass `override_defaults=False`. In
  paceapi every limit that applies has to be met, the router's and the route's.
- **The default algorithm is a sliding window.** slowapi's default strategy is
  a fixed window. Pass `algorithm=FixedWindow()` to keep what you had.
- **The 429 has another body.** slowapi's handler answers
  `{"error": "Rate limit exceeded: ..."}`. paceapi's 429 is
  `{"detail": "Rate limit exceeded. Try again in 60 seconds."}`. A client that
  reads the body needs to know, or your app needs a handler that keeps the old
  one.
- **`Retry-After` is always a number of seconds.** There is no
  `retry_after="http-date"`.
- **A forwarded address is believed only from a proxy you name.** slowapi's
  `get_remote_address` is the address of the connection, and so is paceapi's
  `client_ip` until you tell it which proxies to trust. See
  [Keys](../learn/rate-limiting/keys.md).
- **A key that names nobody is an error.** A key that returns `None` fails the
  request, so that a limit is never switched off unnoticed, unless the limit
  says `on_missing_key="skip"`.
- **Counts start again.** The two libraries store their counts under different
  names, so on the day you switch every caller has a full allowance.

## What has no equivalent

- `@limiter.exempt` and `methods=[...]`: put a limit only where it applies.
- Settings read from the environment or a `.env` file. A limiter is set up in
  code.
- `retry_after="http-date"`.
- Storage in memcached. paceapi counts in memory, or in Redis or Valkey, and a
  store of your own can implement
  [`LimiterStore`][paceapi.stores.limiting.LimiterStore].

## What becomes possible

slowapi's documentation says that WebSocket endpoints are not supported yet,
and that an endpoint has to take `request` for a limit to work. In paceapi a
limit is a FastAPI dependency, so:

- a key can depend on the signed-in user, resolved once and shared with the
  endpoint. See [Limiting by user](../learn/rate-limiting/by-user.md);
- a WebSocket route can be limited, by connection and by message. See
  [Limits on a WebSocket](../recipes/websockets.md);
- a limit can count only the requests that failed, or a cost known only
  afterwards. See [Counting what matters](../learn/rate-limiting/counting.md).

The whole app is in
[`examples/from_slowapi.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/from_slowapi.py).
