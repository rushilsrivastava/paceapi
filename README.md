# paceapi

**Rate limiting, caching and traffic management for Starlette and FastAPI.**

[![CI](https://github.com/rushilsrivastava/paceapi/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/rushilsrivastava/paceapi/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/rushilsrivastava/paceapi/blob/main/LICENSE)
[![Typed: strict](https://img.shields.io/badge/typed-strict-blue.svg)](https://github.com/rushilsrivastava/paceapi/blob/main/pyproject.toml)

Async-native, strictly typed, and built on one dependency: Starlette.

> **Status: alpha.** Rate limiting, caching and traffic management are ready
> to try. The API may change without notice until `1.0`.

## Install

```bash
pip install "paceapi>=0.1.0a1"
```

Naming the alpha version lets pip and uv choose a pre-release. `0.1.0a1` is the
first release with rate limiting in it. Until it is published, install from the
repository: `pip install git+https://github.com/rushilsrivastava/paceapi`.

## Quickstart

```python
from fastapi import Depends, FastAPI

from paceapi import Limiter

limiter = Limiter()
app = FastAPI()


@app.get("/search", dependencies=[Depends(limiter.limit("5/minute"))])
async def search(q: str = "") -> dict[str, str]:
    return {"query": q}
```

Each caller gets five searches a minute, and the response says where they stand:

```http
HTTP/1.1 200 OK
X-RateLimit-Limit: 5
X-RateLimit-Remaining: 4
X-RateLimit-Reset: 93
```

The sixth request is turned away before your endpoint runs:

```http
HTTP/1.1 429 Too Many Requests
Retry-After: 45

{"detail": "Rate limit exceeded. Try again in 45 seconds."}
```

## Limit by user, not by address

An office shares one address, and a phone changes its own. A key is resolved as
a FastAPI dependency, so it can use the user your own authentication found:

```python
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException

from paceapi import Limiter

limiter = Limiter()
app = FastAPI()


async def current_user(authorization: Annotated[str | None, Header()] = None) -> str:
    if authorization is None:  # your real authentication goes here
        raise HTTPException(401, "Not signed in")
    return authorization.removeprefix("Bearer ")


async def user_key(user: Annotated[str, Depends(current_user)]) -> str:
    return f"user:{user}"


@app.get("/me/reports", dependencies=[Depends(limiter.limit("100/hour", key=user_key))])
async def reports(user: Annotated[str, Depends(current_user)]) -> dict[str, str]:
    return {"user": user}
```

FastAPI resolves `current_user` once per request and shares the result between
the limit and the endpoint. A request that fails authentication is turned away
before it is counted, so a stranger cannot use up anyone's allowance.

A limit counts for each route it is on. Put on a router, this one would give
each user a hundred an hour on every route: `scope="api"` makes it a hundred
an hour across them.

The [guide](https://rushilsrivastava.github.io/paceapi/learn/rate-limiting/first-steps/) goes on from here.

## What works today

- **Limits where FastAPI takes dependencies:** on a route, a router or the
  whole app.
- **Keys that know who is calling:** the caller's address, a header, or any
  dependency of your own. `first_of` falls back from one key to the next, so
  one limit can count signed-in callers by account and everyone else by
  address.
- **Addresses you can rely on:** `X-Forwarded-For` is believed only when it
  comes from a proxy you named, and IPv6 callers are grouped by `/64`.
- **A rate for each plan:** the rate can be a dependency as well, so free and
  paid customers get different limits from one line.
- **Several rates at once**, one allowance shared across routes, and requests
  that count for more than one.
- **Three algorithms:** sliding window, fixed window and token bucket.
- **Counts shared by every process:** a Redis store that checks and counts a
  limit in one round trip, tested against Redis 7, Redis 8 and Valkey 8. The
  default keeps counts in memory, which needs no setup.
- **A Redis outage that stays a Redis outage:** a slow store is given up on,
  one that keeps failing is left alone for a moment, and limits can carry on
  from memory until it is back.
- **Counting what matters:** a meter for costs known only afterwards, such as
  the tokens a reply used, limits that count only failed requests, and limits
  on each WebSocket message.
- **In your API's documentation:** a limited route can show its 429 in
  OpenAPI, with its headers. The IETF draft's `RateLimit` headers are there to
  try, marked experimental.
- **Watching it work:** an observer is told of every decision and every store
  failure, and one for OpenTelemetry is included.
- **Plain Starlette too:** middleware for a limit on the whole app, a
  decorator for one endpoint, and rate limit headers on every response.
- **Mistakes that show up early:** a rate that cannot be read fails when the
  app starts, and a key that names nobody fails the request, so a limit is
  never switched off without anyone noticing.
- **Tests without sleeping:** `limiter.disabled()` and a clock you control.

And for caching:

- **A place for every value:** a namespace, an entity within it, and a
  resource, as in `user` / `42` / `profile`. One user's one resource,
  everything of that user, a namespace or the whole cache is invalidated in
  one step, with nothing scanned.
- **Functions:** `@ns.cached` keeps what a function returns, by the arguments
  you name. A database session among them never reaches the key.
- **Responses:** `@ns.response` keeps what a route answers with, and looks
  for it only after authentication has run. `ETag` and 304, `Cache-Control`,
  `Vary` and `Cache-Status` are done for you.
- **Values with their types:** a model comes back as the model, a `Decimal`
  as a `Decimal`, and a model that changed no longer reads what the old one
  kept.
- **Deploys that clear nothing:** a release keeps its own values, so two
  releases side by side never read each other's.
- **A value made once:** with `@ns.cached` or `get_or_set`, a missing value
  is made once in a process however many requests ask for it together. A
  lock makes that one process among many, for as long as the others are
  willing to wait. A value that is running out can be served while the next
  is made.
- **In front of the whole app too:** a middleware keeps what is the same
  for everyone, and answers without the app being reached.
- **Shared by every process:** the same Redis store, tested against Redis 7,
  Redis 8, Valkey 8 and Redis Cluster. The default is memory, and a tiered
  store keeps a copy of what it reads from Redis in memory for a moment.
- **A store that fails costs a read nothing:** the value is made and
  returned as if it had not been cached. A change that could not be made is
  raised, since a lost invalidation would leave stale data behind.
- **Tests without sleeping:** `cache.disabled()` and a clock you control.

The [caching guide](https://rushilsrivastava.github.io/paceapi/learn/caching/first-steps/)
starts from the beginning.

And for traffic:

- **Concurrency limits:** only so many requests at work at once, for a route,
  for each caller or for the whole app. One more waits a moment for a place,
  and is then answered 503 and told when to come back.
- **Deadlines:** a request is given only so long before its response
  starts. When its time is up the work is cancelled and the caller is
  answered 504. Work that lets itself be stopped lets go of what it held. A
  response that has started is not cut short.
- **Load shedding:** when a process has more to do than it can, the requests
  that matter least are turned away first, by how many are in flight and by
  how late the event loop is running.
- **Coalescing:** requests for the same thing at the same moment are
  answered by one call to the app.

The [traffic guide](https://rushilsrivastava.github.io/paceapi/learn/traffic/concurrency/)
takes them one at a time, and
[Putting them together](https://rushilsrivastava.github.io/paceapi/learn/traffic/together/)
says in which order they go.

## Coming from slowapi

| With slowapi | With paceapi |
|---|---|
| `@limiter.limit("5/minute")`, on an endpoint that takes `request: Request` | `dependencies=[Depends(limiter.limit("5/minute"))]` |
| `key_func=` | `key=`, which can be a FastAPI dependency |
| `default_limits=[...]` | A limit on a router or on the app |
| `@limiter.shared_limit("10/minute", scope="reports")` | `limiter.limit("10/minute", scope="reports")` |
| `storage_uri="redis://..."` | `Limiter(RedisStore(client))` |

The [migration guide](https://rushilsrivastava.github.io/paceapi/migrating/slowapi/)
has the rest, and what behaves differently.

## Coming from fastapi-cache2

| With fastapi-cache2 | With paceapi |
|---|---|
| `FastAPICache.init(RedisBackend(redis))` at startup | `cache = Cache(RedisStore(redis))`, an object like any other |
| `@cache(expire=60)` on an endpoint | `@pages.response("articles", ttl=60)` |
| `@cache(expire=60)` on any other function | `@pages.cached("rates", ttl=60)` |
| `key_builder=` | `scope=` for whose it is, `vary=` for headers, `key=` for the rest |
| `FastAPICache.clear(namespace="articles")` | `pages.invalidate("articles")`, or `@pages.invalidates("articles")` on the route that writes |

The [migration guide](https://rushilsrivastava.github.io/paceapi/migrating/fastapi-cache2/)
has the rest, and what behaves differently.

## Design goals

- Async-native, with no blocking storage calls on the event loop.
- Strictly typed, and checked with both pyright and mypy.
- One required dependency: Starlette.
- Small, readable modules with protocol-based extension points.

## Requirements

- Python 3.12 or newer.
- Starlette 0.44 or newer, which is installed with paceapi.
- For the Redis store, redis-py 8 or newer, through
  `pip install "paceapi[redis]"`, and Redis 7 or newer or Valkey 8 or newer.
- FastAPI 0.115.7 or newer for the limits shown above. paceapi does not
  install FastAPI: it uses the one your app already has.

The test suite runs against the oldest and the newest of these on every change.

## Links

- [Documentation](https://rushilsrivastava.github.io/paceapi/)
- [Changelog](https://github.com/rushilsrivastava/paceapi/blob/main/CHANGELOG.md)
- [Contributing](https://github.com/rushilsrivastava/paceapi/blob/main/CONTRIBUTING.md)
- [Issue tracker](https://github.com/rushilsrivastava/paceapi/issues)

## License

[MIT](https://github.com/rushilsrivastava/paceapi/blob/main/LICENSE)
