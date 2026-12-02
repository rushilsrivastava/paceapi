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
| `@limiter.limit("5/minute")` below the route decorator, on an endpoint that takes `request: Request` | `dependencies=[Depends(limiter.limit("5/minute"))]` on the route. The endpoint's signature is left alone. Left as a decorator, it is a `TypeError` when the module is imported: `RateLimit.__call__() takes 1 positional argument but 2 were given` |
| `key_func=` | `key=`. A function of your own says what it takes, as in `def key(request: Request)`: a parameter with no type, or a lambda, is refused when the limit is made. See [Keys](../learn/rate-limiting/keys.md) |
| `default_limits=[...]`, with `SlowAPIMiddleware` | A limit in the `dependencies` of a router or of the app |
| `SlowAPIMiddleware`, `SlowAPIASGIMiddleware` | Nothing. A limit in `dependencies` needs no middleware |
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
  a fixed window. Pass `algorithm=FixedWindow()` to keep what you had. paceapi's
  sliding window keeps two counters and not a record of every request, so it
  is not the twin of every strategy slowapi can use.
- **A limit counts a route, not each path that is requested.** By default
  slowapi counts each URL by itself, so `/items/1` and `/items/2` have a limit
  each. In paceapi a route is one bucket, whatever its path parameters hold.
- **Several rates are separate arguments.** `"5/minute;100/hour"` in one
  string becomes `limiter.limit("5/minute", "100/hour")`. The units are
  seconds, minutes, hours and days: a rate by the month or the year is written
  as a number of days.
- **A request is counted before it is validated.** slowapi's decorator counts
  the requests that reach the endpoint. A paceapi limit is a dependency, and
  also counts a request whose body then turns out to be invalid.
- **The 429 has another body.** slowapi's handler answers
  `{"error": "Rate limit exceeded: ..."}`. paceapi's 429 is
  `{"detail": "Rate limit exceeded. Try again in 60 seconds."}`. A client that
  reads the body needs to know, or your app needs a handler that keeps the old
  one.
- **The headers differ.** `X-RateLimit-Reset` is a number of seconds from now,
  where slowapi sends a time of day. `Retry-After` is on a 429 only, and is
  always a number of seconds: there is no `retry_after="http-date"`.
- **A store that fails lets requests through.** In slowapi an error from the
  storage is an error for the request. paceapi's default is to let the request
  through and log the failure. `on_store_error="raise"` is the nearest to what
  you had. See [Failure modes](../learn/rate-limiting/failure-modes.md).
- **A forwarded address is believed only from a proxy you name.** slowapi's
  `get_remote_address` is the address of the connection, and so is paceapi's
  `client_ip` until you tell it which proxies to trust. IPv6 callers are
  counted by their `/64`, not by each address. See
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

slowapi's documentation says that WebSocket endpoints are not supported yet.
In paceapi a limit is a FastAPI dependency, which works on a WebSocket route
as on any other, and a few more things follow from that:

- a WebSocket route can be limited, by connection and by message. See
  [Limits on a WebSocket](../recipes/websockets.md);
- a key can be a dependency too, such as the one that returns the signed-in
  user, resolved once and shared with the endpoint. See
  [Limiting by user](../learn/rate-limiting/by-user.md);
- a limit can count only the requests that failed, or a cost known only
  afterwards. See [Counting what matters](../learn/rate-limiting/counting.md).

The whole app is in
[`examples/from_slowapi.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/from_slowapi.py).
