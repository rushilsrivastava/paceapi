# paceapi

**Rate limiting, caching, and traffic management for Starlette and FastAPI.**

[![CI](https://github.com/rushilsrivastava/paceapi/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/rushilsrivastava/paceapi/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://github.com/rushilsrivastava/paceapi/blob/main/pyproject.toml)
[![Typed: strict](https://img.shields.io/badge/typed-strict-blue.svg)](https://github.com/rushilsrivastava/paceapi/blob/main/pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/rushilsrivastava/paceapi/blob/main/LICENSE)

Async-native, strictly typed (pyright, mypy, and ty), zero global state, and one required dependency: **Starlette**. It is [opinionated](https://rushilsrivastava.github.io/paceapi/concepts/defaults/): safe defaults, and configuration mistakes raised at startup.

> **Status: alpha.** Rate limiting, caching, and traffic management are ready to try. Public APIs may change until `1.0`.

## Why paceapi?

- **FastAPI-native dependencies & ASGI middleware:** attach limits to routes, routers, or whole apps without modifying endpoint signatures or relying on global singletons.
- **Production-ready stores:** in-memory, Redis/Valkey (standalone and cluster, single-round-trip Lua scripts), MongoDB (`pymongo` `AsyncMongoClient`), and Memcached (`emcache`), with timeouts, circuit-breaker cooldowns, and in-memory fallback.
- **One library for traffic protection:** rate limiting, structured caching with O(1) invalidation, concurrency limits, request deadlines, load shedding, and request coalescing—all composable in one stack.

## Installation

```bash
pip install paceapi
```

With [uv](https://docs.astral.sh/uv/):

```bash
uv add paceapi
```

### Optional extras

| Extra | Installs | Purpose |
|---|---|---|
| `paceapi[redis]` | `redis>=8.0.0` | Shared `RedisStore` for standalone Redis/Valkey and Redis Cluster |
| `paceapi[mongodb]` | `pymongo>=4.13.0` | Shared `MongoStore` for MongoDB (`AsyncMongoClient`) |
| `paceapi[memcached]` | `emcache>=1.4.0` | Shared `MemcachedStore` for Memcached |
| `paceapi[pydantic]` | `pydantic>=2.7.0` | Typed cache serialization and automatic schema fingerprinting |
| `paceapi[otel]` | `opentelemetry-api>=1.20.0` | `OTelObserver` metrics and span attributes for rate limits |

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

Requests within the limit include standard rate limit headers:

```http
HTTP/1.1 200 OK
X-RateLimit-Limit: 5
X-RateLimit-Remaining: 4
X-RateLimit-Reset: 60
```

Once exceeded, the route is short-circuited before the endpoint runs:

```http
HTTP/1.1 429 Too Many Requests
Retry-After: 45

{"detail": "Rate limit exceeded. Try again in 45 seconds."}
```

## Core capabilities

### 1. Dependency-injected rate limiting

Keys, rates, and costs are resolved as normal FastAPI dependencies. FastAPI deduplicates shared dependencies per request, and unauthenticated callers are rejected before any rate limit is consumed:

```python
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException

from paceapi import Limiter

limiter = Limiter()
app = FastAPI()


async def current_user(authorization: Annotated[str | None, Header()] = None) -> str:
    if authorization is None:
        raise HTTPException(401, "Not signed in")
    return authorization.removeprefix("Bearer ")


async def user_key(user: Annotated[str, Depends(current_user)]) -> str:
    return f"user:{user}"


@app.get("/me/reports", dependencies=[Depends(limiter.limit("100/hour", key=user_key))])
async def reports(user: Annotated[str, Depends(current_user)]) -> dict[str, str]:
    return {"user": user}
```

- **Algorithms:** sliding window (default), fixed window, and token bucket.
- **Keys & proxies:** `ClientIP` (trusted proxy validation + IPv6 `/64` grouping), `RequestHeader` (hashed keys), `first_of`, `combine`, and custom dependencies.
- **Advanced counting:** multi-rate limits, shared `scope` quotas, dynamic per-request costs, post-execution `Meter` budgets (e.g. LLM tokens), failure-only counting (`count="failures"`), and WebSocket message limits.
- **Resilience & observability:** `store_timeout`, circuit-breaker `store_cooldown`, `fallback` store, `on_store_error`, OpenAPI 429 helpers, experimental IETF `RateLimit` headers, and `OTelObserver`.
- **Full guide:** [Rate limiting](https://rushilsrivastava.github.io/paceapi/learn/rate-limiting/first-steps/)

### 2. Structured caching with O(1) invalidation

Organize cached values by `namespace`, `entity`, and `resource`. Invalidate a single resource, an entire entity, a namespace, or the whole cache in one constant-time write—no key scanning:

```python
from fastapi import FastAPI
from pydantic import BaseModel

from paceapi import Cache

cache = Cache(ttl=300)
# A PUT invalidates the server's copy. Have browsers revalidate on every GET.
users = cache.namespace("user", client_ttl=0)
app = FastAPI()


class Profile(BaseModel):
    name: str


DB: dict[int, Profile] = {1: Profile(name="Ada")}


@app.get("/users/{user_id}")
@users.response("profile", entity="user_id", shared=True)
async def get_profile(user_id: int) -> Profile:
    return DB[user_id]


@app.put("/users/{user_id}")
@users.invalidates("profile", entity="user_id")
async def update_profile(user_id: int, profile: Profile) -> Profile:
    DB[user_id] = profile
    return profile
```

- **Function & response decorators:** `@ns.cached` for async functions (explicit key selection so DB sessions never leak into keys) and `@ns.response` for endpoints (runs after auth, caches a signed-in caller's response only as that caller's own, handles `ETag`/`304`, `Cache-Control`, `Vary`, and `Cache-Status`).
- **Response middleware:** `ResponseCacheMiddleware` caches public responses before requests reach the app.
- **Typed values & safe deploys:** Pydantic round-trip serialization with schema fingerprinting and `release=` isolation so rolling deploys never serve incompatible cached data.
- **Stampede protection:** in-process single-flight deduplication, best-effort distributed locks (`lock=True`, bounded by `lock_wait` and `lock_ttl`), `stale=` / `refresh_after=` background refresh, and TTL `jitter=`.
- **Stores:** in-memory, `RedisStore`, `MongoStore`, `MemcachedStore`, and `TieredStore` (process-local L1 in front of a shared store).
- **Full guide:** [Caching](https://rushilsrivastava.github.io/paceapi/learn/caching/first-steps/)

### 3. Traffic management

Protect workers from overload with composable ASGI middleware and route decorators:

```python
from fastapi import FastAPI
from starlette.requests import HTTPConnection

from paceapi import ConcurrencyLimit, Deadline, LoadShedder
from paceapi.integrations.starlette import (
    CoalescingMiddleware,
    ConcurrencyLimitMiddleware,
    DeadlineMiddleware,
    LoadSheddingMiddleware,
)

shedder = LoadShedder({"anonymous": 0.5, "free": 0.8}, max_in_flight=200, max_lag=0.25)
deadline = Deadline(30)
concurrency = ConcurrencyLimit(50, wait=0.5)


PLANS = {"key-free": "free", "key-paid": "paid"}  # stand-in for your API-key lookup


def priority(conn: HTTPConnection) -> str | None:
    if conn.url.path == "/healthz":
        return None
    # Classify by a credential you verify. A class named by the caller is never shed.
    return PLANS.get(conn.headers.get("x-api-key", ""), "anonymous")


app = FastAPI()
# Added inner-to-outer: requests pass through shedding -> deadline -> coalescing -> concurrency
app.add_middleware(ConcurrencyLimitMiddleware, limit=concurrency)
app.add_middleware(CoalescingMiddleware)
app.add_middleware(DeadlineMiddleware, deadline=deadline)
app.add_middleware(LoadSheddingMiddleware, shedder=shedder, priority=priority)


@app.get("/healthz")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/reports/{month}")
async def report(month: str) -> dict[str, str]:
    return {"month": month}
```

- **Concurrency limits:** cap in-flight requests per app, route (`@limit.held()`), or caller, with bounded queueing and `503 Retry-After`.
- **Deadlines:** enforce timeouts per route (`@deadline.enforced()`) or app-wide (`DeadlineMiddleware`), cancelling slow work and returning `504`.
- **Load shedding:** shed lower-priority traffic early based on in-flight requests and event-loop lag.
- **Request coalescing:** deduplicate concurrent identical `GET` requests into a single downstream execution.
- **Full guide:** [Traffic management](https://rushilsrivastava.github.io/paceapi/learn/traffic/concurrency/) · [Middleware ordering](https://rushilsrivastava.github.io/paceapi/learn/traffic/together/)

## Migrating

Switching from an existing rate-limiting or caching library? See the [Migration guides](https://rushilsrivastava.github.io/paceapi/migrating/) for API mappings, behavioral differences, and runnable examples covering [`slowapi`](https://rushilsrivastava.github.io/paceapi/migrating/slowapi/), [`fastapi-limiter`](https://rushilsrivastava.github.io/paceapi/migrating/fastapi-limiter/), [`limits`](https://rushilsrivastava.github.io/paceapi/migrating/limits/), [`fastapi-cache2`](https://rushilsrivastava.github.io/paceapi/migrating/fastapi-cache2/), [`cashews`](https://rushilsrivastava.github.io/paceapi/migrating/cashews/), and [`aiocache`](https://rushilsrivastava.github.io/paceapi/migrating/aiocache/).

## Requirements

- **Python:** 3.12+
- **Starlette:** 0.44+ (installed automatically)
- **FastAPI:** 0.115.7+ (optional, uses your app's installation)
- **Redis / Valkey (optional):** `redis>=8.0.0` with Redis 7+, Valkey 8+, or Redis Cluster
- **MongoDB (optional):** `pymongo>=4.13.0` with MongoDB 7+
- **Memcached (optional):** `emcache>=1.4.0` with Memcached 1.6+

CI tests both the minimum supported versions and the latest releases on every commit.

## Links

- [Documentation](https://rushilsrivastava.github.io/paceapi/)
- [Practical recipes](https://rushilsrivastava.github.io/paceapi/recipes/production-api/)
- [API reference](https://rushilsrivastava.github.io/paceapi/reference/)
- [Changelog](https://github.com/rushilsrivastava/paceapi/blob/main/CHANGELOG.md)
- [Contributing](https://github.com/rushilsrivastava/paceapi/blob/main/CONTRIBUTING.md)
- [Issues](https://github.com/rushilsrivastava/paceapi/issues)

## License

[MIT](https://github.com/rushilsrivastava/paceapi/blob/main/LICENSE)
