# API reference

Core symbols are re-exported directly from `paceapi`: `Limiter`, `Meter`, `Cache`, `Namespace`, `ConcurrencyLimit`, `Slot`, `Deadline`, `LoadShedder`, `Rate`, unit constants, built-in keys, `Decision`, the three algorithms, both header styles, both serializers, `MemoryStore`, `TieredStore`, and exception classes. ASGI middleware lives in `paceapi.integrations.starlette`.

## Limiter

::: paceapi.ratelimit.limiter

::: paceapi.ratelimit.meter

::: paceapi.policies

## Cache

::: paceapi.cache.cache

::: paceapi.cache.namespace
    options:
      inherited_members: true
      merge_init_into_class: false
      show_bases: false

::: paceapi.cache.serializers

## Traffic

::: paceapi.traffic.concurrency

::: paceapi.traffic.deadline

::: paceapi.traffic.shed

::: paceapi.traffic.exceeded

## FastAPI

::: paceapi.integrations.fastapi

## Starlette

::: paceapi.integrations.starlette

## Keys

::: paceapi.keys

## Headers and 429 errors

::: paceapi.ratelimit.headers

::: paceapi.ratelimit.exceeded

## Rates

::: paceapi.rates

## Algorithms

::: paceapi.ratelimit.algorithms

## Stores

::: paceapi.stores.limiting

::: paceapi.stores.caching

::: paceapi.stores.memory

::: paceapi.stores.redis

::: paceapi.stores.mongodb

::: paceapi.stores.memcached

::: paceapi.stores.tiered

## Observability

::: paceapi.observe

::: paceapi.integrations.otel

## Clocks and testing

::: paceapi.clock

::: paceapi.testing

## Errors

::: paceapi.errors
