"""Static expectations about the public API, enforced by pyright, mypy, and ty.

Each `assert_type` fails type-checking if the API's types drift. The functions
also run under pytest, so every example here is real, working code.
"""

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, assert_type

import emcache
import pytest
import redis.asyncio
from fastapi import APIRouter, FastAPI
from opentelemetry.sdk.metrics import MeterProvider
from pymongo import AsyncMongoClient
from starlette.applications import Starlette
from starlette.endpoints import HTTPEndpoint
from starlette.middleware import Middleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.types import Receive, Scope, Send

import paceapi
from paceapi import (
    MINUTE,
    SECOND,
    Cache,
    ClientIP,
    Decision,
    FixedWindow,
    Limiter,
    MemoryStore,
    Rate,
    RateLimitExceeded,
    RequestHeader,
    SlidingWindow,
    TokenBucket,
    client_ip,
    combine,
    first_of,
)
from paceapi.cache.namespace import Namespace
from paceapi.cache.serializers import JSONSerializer, PickleSerializer, Serializer
from paceapi.clock import Clock
from paceapi.integrations.fastapi import too_many_requests
from paceapi.integrations.otel import OTelObserver
from paceapi.integrations.starlette import (
    CoalescingMiddleware,
    LoadSheddingMiddleware,
    RateLimitMiddleware,
    ResponseCacheMiddleware,
)
from paceapi.keys import ConnectionKey, Key
from paceapi.observe import (
    CacheErrorEvent,
    CacheErrorSource,
    CacheEvent,
    CacheObserver,
    DecisionEvent,
    LimiterObserver,
    StoreErrorEvent,
)
from paceapi.ratelimit.headers import (
    HeaderStyle,
    IETFRateLimitHeaders,
    XRateLimitHeaders,
)
from paceapi.ratelimit.limiter import MeterDependency, RateLimitDependency
from paceapi.rates import as_rate
from paceapi.stores.caching import (
    CacheStore,
    Entry,
    LockingStore,
    SelectiveSweepingStore,
    SweepingStore,
)
from paceapi.stores.limiting import (
    Algorithm,
    Bucket,
    BucketState,
    LimiterStore,
    QueueingStore,
    evaluate,
)
from paceapi.stores.memcached import MemcachedStore
from paceapi.stores.mongodb import MongoStore
from paceapi.stores.redis import RedisStore
from paceapi.testing import FrozenClock


def test_version_is_a_str() -> None:
    assert_type(paceapi.__version__, str)


def test_rates_have_the_documented_types() -> None:
    rate = Rate.parse("1/second")
    assert_type(rate, Rate)
    assert_type(rate.limit, int)
    assert_type(rate.period, float)
    assert_type(as_rate("5/minute"), Rate)
    assert_type(as_rate(rate), Rate)
    assert_type(MINUTE, float)
    assert_type(SECOND, float)


def test_decisions_have_the_documented_types() -> None:
    decision = Decision(
        allowed=True, rate=Rate(1, SECOND), remaining=0, reset_after=0.0, retry_after=0.0
    )
    assert_type(decision.allowed, bool)
    assert_type(decision.rate, Rate)
    assert_type(decision.limit, int)
    assert_type(decision.remaining, int)
    assert_type(decision.reset_after, float)
    assert_type(decision.retry_after, float)


def test_buckets_and_evaluate_have_the_documented_types() -> None:
    bucket = Bucket("k", FixedWindow(), Rate(5, MINUTE))
    assert_type(bucket.key, str)
    assert_type(bucket.algorithm, Algorithm)
    assert_type(bucket.rate, Rate)
    result = evaluate([bucket], [None], cost=1, force=False, now=0.0)
    assert_type(result, tuple[list[BucketState] | None, list[Decision]])


def test_a_frozen_clock_has_the_documented_types() -> None:
    clock = FrozenClock(start=5.0)
    assert_type(clock.now(), float)
    assert_type(clock.advance(1.0), None)


def test_events_have_the_documented_types() -> None:
    decision = Decision(
        allowed=True, rate=Rate(1, SECOND), remaining=0, reset_after=0.0, retry_after=0.0
    )
    happened = DecisionEvent("user:1", "search", 1, decision)
    assert_type(happened.key, str)
    assert_type(happened.scope, str | None)
    assert_type(happened.cost, int)
    assert_type(happened.decision, Decision)
    assert_type(happened.forced, bool)
    assert_type(happened.store_seconds, float | None)
    assert_type(DecisionEvent("user:1", "search", 1, decision, forced=True), DecisionEvent)
    failed = StoreErrorEvent(RuntimeError("down"), "allow")
    assert_type(failed.error, Exception)
    assert_type(failed.outcome, Literal["allow", "deny", "raise", "fallback"])
    assert_type(failed.asked, bool)
    assert_type(failed.store_seconds, float | None)
    assert_type(StoreErrorEvent(RuntimeError("down"), "allow", asked=False), StoreErrorEvent)


def _name_of(algorithm: Algorithm) -> str:
    return algorithm.name


def _as_store(store: LimiterStore) -> LimiterStore:
    return store


def _as_cache_store(store: CacheStore) -> CacheStore:
    return store


def _as_clock(clock: Clock) -> Clock:
    return clock


def _as_observer(observer: LimiterObserver) -> LimiterObserver:
    return observer


def test_the_built_in_parts_satisfy_the_protocols() -> None:
    names = [_name_of(algorithm) for algorithm in (FixedWindow(), SlidingWindow(), TokenBucket())]
    assert names == ["fixed-window", "sliding-window", "token-bucket"]
    store = MemoryStore(max_entries=10)
    assert_type(len(store), int)
    assert _as_store(store) is store
    assert_type(_as_clock(FrozenClock()).now(), float)


class NamedAlgorithm:
    """An algorithm whose name is chosen per instance, as a third party might write."""

    def __init__(self, name: str) -> None:
        self.name = name

    def step(
        self, state: BucketState | None, rate: Rate, now: float, cost: int, *, force: bool
    ) -> tuple[BucketState, Decision]:
        raise NotImplementedError


class Counter:
    """An observer as a third party might write one."""

    def __init__(self) -> None:
        self.decisions = 0

    def on_decision(self, event: DecisionEvent) -> None:
        self.decisions += 1

    def on_store_error(self, event: StoreErrorEvent) -> None:
        raise NotImplementedError


@pytest.mark.anyio
async def test_the_memory_store_keeps_a_caches_values_as_well() -> None:
    store = MemoryStore(max_entries=10, max_cached=10)
    assert _as_cache_store(store) is store
    assert _as_store(store) is store
    assert_type(await store.write("key", b"value", tokens=["t"], ttl=60.0), bool)
    assert_type(await store.write("key", b"value", tokens=["t"], ttl=60.0, renew="t"), bool)
    assert_type(await store.remove("other", renew="t"), None)
    entry, tokens = await store.read("key", ["t"])
    assert_type(entry, Entry | None)
    assert_type(tokens, tuple[str, ...])
    assert entry is not None
    assert_type(entry.value, bytes)
    assert_type(entry.tokens, tuple[str, ...])
    assert_type(entry.expires_in, float)
    assert_type(await store.sweep("k"), int)
    assert_type(await store.sweep_if("k", lambda key: key.endswith("1")), int)
    picking: SelectiveSweepingStore = store
    assert picking is store
    locks: LockingStore = store
    held = await locks.acquire("lock", ttl=30.0)
    assert_type(held, str | None)
    assert held is not None
    assert_type(await locks.release("lock", held), None)


@pytest.mark.anyio
async def test_a_cache_has_the_documented_types() -> None:
    cache = Cache(MemoryStore(), ttl=60, client_ttl=0, clock=FrozenClock(), prefix="types")
    assert_type(cache, Cache)
    users = cache.namespace("user", ttl=30, client_ttl=30.0)
    assert_type(users, Namespace)
    assert_type(users.entity(42), Namespace)
    assert_type(users.entity("42"), Namespace)
    assert_type(users.entity(uuid.UUID(int=42)), Namespace)
    assert_type(await users.set("count", 3, ttl=10), None)
    assert_type(await users.get("count"), object)
    assert_type(await users.get("count", default=0), object)
    assert_type(await users.delete("count"), None)

    async def make() -> int:
        return 3

    assert_type(await users.get_or_set("count", make, ttl=10), object)
    assert_type(await users.invalidate("count"), None)
    assert_type(await users.entity(42).invalidate(), None)
    assert_type(await users.purge(), int)
    assert_type(await cache.invalidate(), None)
    assert_type(await cache.purge(), int)
    assert_type(await cache.purge_other_releases(), int)


class _CacheWatcher:
    """A cache observer, written against nothing but the protocol's shape."""

    def on_cache(self, event: CacheEvent) -> None: ...

    def on_cache_error(self, event: CacheErrorEvent) -> None: ...


def _as_cache_observer(observer: CacheObserver) -> CacheObserver:
    return observer


def test_cache_events_have_the_documented_types() -> None:
    happened = CacheEvent("user", "42", "profile", "hit")
    assert_type(happened.namespace, str | None)
    assert_type(happened.entity, str | None)
    assert_type(happened.resource, str | None)
    assert_type(
        happened.outcome,
        Literal["hit", "miss", "stale", "set", "delete", "invalidate", "purge", "skip", "wait"],
    )
    failed = CacheErrorEvent(None, None, None, "purge", "store", ConnectionError("down"))
    assert_type(
        failed.operation,
        Literal["get", "set", "delete", "invalidate", "purge", "refresh", "lock"],
    )
    assert_type(failed.source, Literal["store", "serializer", "function"])
    source: CacheErrorSource = failed.source
    assert source == "store"
    # Every event says what failed: there is no default to take for the store.
    with pytest.raises(TypeError):
        CacheErrorEvent(None, None, None, "purge", ConnectionError("down"))  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[invalid-argument-type, missing-argument]
    assert_type(failed.error, Exception)
    watcher = _as_cache_observer(_CacheWatcher())
    assert_type(Cache(observers=[watcher]), Cache)


def test_third_party_parts_satisfy_the_protocols() -> None:
    assert _name_of(NamedAlgorithm("custom")) == "custom"
    assert isinstance(_as_observer(Counter()), Counter)


def test_a_limiter_takes_the_documented_options_for_a_store_in_trouble() -> None:
    limiter = Limiter(
        MemoryStore(),
        fallback=MemoryStore(),
        store_timeout=0.25,
        store_cooldown=None,
        on_store_error="deny",
    )
    assert_type(limiter, Limiter)
    assert_type(Limiter(store_timeout=None, store_cooldown=2).enabled, bool)


def test_the_error_for_a_store_left_alone_is_one_of_paceapis() -> None:
    error = paceapi.StoreUnavailableError("left alone")
    assert_type(error, paceapi.StoreUnavailableError)
    assert isinstance(error, paceapi.PaceError)


def test_the_redis_store_has_the_documented_types() -> None:
    client = redis.asyncio.from_url("redis://localhost:1")  # never connected to
    store = RedisStore(client)
    assert_type(store, RedisStore)
    # The same store keeps a cache's values, for a release of the app if it is given one.
    assert _as_cache_store(RedisStore(client, token_ttl=86400)) is not store
    cache = Cache(store, release="1f3a", store_timeout=0.5)
    assert_type(cache, Cache)
    assert_type(cache.namespace("geo", persistent=True), Namespace)
    assert_type(Cache(store_timeout=None), Cache)
    assert _as_store(store) is store
    assert_type(Limiter(store).enabled, bool)


async def a_redis_store_call_returns_decisions(store: RedisStore) -> None:
    bucket = Bucket("k", SlidingWindow(), Rate(5, MINUTE))
    assert_type(await store.apply([bucket], cost=1, force=False), list[Decision])
    assert_type(await store.apply([bucket], cost=1, force=False, now=0.0), list[Decision])
    assert_type(await store.sweep_if("c:", lambda key: key.endswith("1")), int)
    picking: SelectiveSweepingStore = store
    assert picking is store
    async with store.turn([bucket]) as ready:
        assert_type(ready, LimiterStore)
        assert_type(await ready.apply([bucket], cost=1, force=False, now=None), list[Decision])


def test_a_store_with_a_line_says_so_and_one_without_does_not() -> None:
    queueing: QueueingStore = RedisStore(redis.asyncio.from_url("redis://localhost:1"))
    assert isinstance(queueing, QueueingStore)
    assert not isinstance(MemoryStore(), QueueingStore)


def test_the_mongo_store_has_the_documented_types() -> None:
    client: AsyncMongoClient[dict[str, object]] = AsyncMongoClient(
        "mongodb://localhost:1", connect=False
    )
    store = MongoStore(client["app"], token_ttl=600, create_indexes=False)
    assert_type(store, MongoStore)
    assert _as_store(store) is store
    assert _as_cache_store(store) is store
    sweeping: SweepingStore = store
    picking: SelectiveSweepingStore = store
    locking: LockingStore = store
    queueing: QueueingStore = store
    assert picking is store
    assert isinstance(queueing, QueueingStore)
    assert sweeping is store
    assert locking is store
    assert_type(Limiter(store).enabled, bool)
    assert_type(Cache(store, ttl=60).enabled, bool)


async def a_mongo_store_call_returns_documented_types(store: MongoStore) -> None:
    bucket = Bucket("k", SlidingWindow(), Rate(5, MINUTE))
    assert_type(await store.ensure_indexes(), None)
    assert_type(await store.apply([bucket], cost=1, force=False), list[Decision])
    assert_type(await store.sweep("c:"), int)
    assert_type(await store.sweep_if("c:", lambda key: key.endswith("1")), int)
    async with store.turn([bucket]) as ready:
        assert_type(ready, LimiterStore)


async def a_memcached_store_call_returns_documented_types(client: emcache.Client) -> None:
    store = MemcachedStore(client, token_ttl=600)
    assert_type(store, MemcachedStore)
    assert _as_store(store) is store
    assert _as_cache_store(store) is store
    locking: LockingStore = store
    queueing: QueueingStore = store
    assert isinstance(queueing, QueueingStore)
    assert locking is store
    assert_type(Limiter(store).enabled, bool)
    assert_type(Cache(store, ttl=60).enabled, bool)
    bucket = Bucket("k", SlidingWindow(), Rate(5, MINUTE))
    assert_type(await store.apply([bucket], cost=1, force=False), list[Decision])
    async with store.turn([bucket]) as ready:
        assert_type(ready, LimiterStore)


async def limiter_and_store_calls_return_decisions(limiter: Limiter, store: MemoryStore) -> None:
    assert_type(await limiter.hit("k", "1/second", Rate(5, MINUTE)), Decision)
    bucket = Bucket("k", SlidingWindow(), Rate(5, MINUTE))
    assert_type(await store.apply([bucket], cost=1, force=False), list[Decision])
    assert_type(await store.apply([bucket], cost=1, force=False, now=0.0), list[Decision])


def _as_key(key: Key) -> Key:
    return key


def _as_connection_key(key: ConnectionKey) -> ConnectionKey:
    return key


async def _user_key() -> str | None:
    return "user:1"


def _plan_rate() -> Rate:
    return Rate(5, MINUTE)


async def _plan_rates() -> list[str]:
    return ["5/minute", "100/hour"]


def _batch_size() -> int:
    return 3


@pytest.mark.anyio
async def test_keys_have_the_documented_types() -> None:
    connection = HTTPConnection({"type": "http", "headers": [], "client": ("203.0.113.7", 1)})
    assert_type(client_ip, ClientIP)
    assert_type(await client_ip(connection), str | None)
    proxied = ClientIP(trusted_proxies=["10.0.0.0/8"], ipv6_prefix=56, trust_unix_socket=True)
    assert_type(await proxied(connection), str | None)
    tenant = RequestHeader("X-Tenant")
    assert_type(tenant, RequestHeader)
    assert_type(tenant.name, str)
    assert_type(await tenant(connection), str | None)
    assert _as_connection_key(tenant) is tenant
    assert _as_connection_key(client_ip) is client_ip
    for key in (client_ip, tenant, _user_key):
        assert _as_key(key) is key
    assert callable(_as_key(first_of(_user_key, client_ip)))
    assert callable(_as_key(combine(_user_key, client_ip)))
    assert _as_connection_key(paceapi.authenticated_user) is paceapi.authenticated_user
    assert_type(await paceapi.authenticated_user(connection), str | None)


def test_limits_have_the_documented_types() -> None:
    limiter = Limiter()
    assert_type(limiter.limit("1/minute"), RateLimitDependency)
    assert_type(limiter.limit("1/second", Rate(5, MINUTE), key=_user_key), RateLimitDependency)
    assert_type(limiter.limit(_plan_rate, key=client_ip, cost=_batch_size), RateLimitDependency)
    assert_type(limiter.limit(_plan_rates, scope="plan", cost=2), RateLimitDependency)
    assert_type(limiter.limit("1/minute", on_missing_key="skip"), RateLimitDependency)
    assert_type(limiter.header_style, HeaderStyle | None)
    assert_type(Limiter(header_style=None).header_style, HeaderStyle | None)
    assert_type(limiter.enabled, bool)
    limiter.enabled = False  # set as an attribute is, though it is a property
    with limiter.disabled() as nothing:
        assert_type(nothing, None)


class RemainingOnly:
    """A header style as a third party might write one."""

    def headers(self, decision: Decision) -> Mapping[str, str]:
        return {"RateLimit-Remaining": str(decision.remaining)}


def _as_style(style: HeaderStyle) -> HeaderStyle:
    return style


def test_header_styles_have_the_documented_types() -> None:
    decision = Decision(
        allowed=True, rate=Rate(5, MINUTE), remaining=4, reset_after=60.0, retry_after=0.0
    )
    assert_type(XRateLimitHeaders(), XRateLimitHeaders)
    assert_type(XRateLimitHeaders().headers(decision), Mapping[str, str])
    assert_type(IETFRateLimitHeaders(), IETFRateLimitHeaders)
    assert_type(IETFRateLimitHeaders().headers(decision), Mapping[str, str])
    assert_type(Limiter(header_style=IETFRateLimitHeaders()).header_style, HeaderStyle | None)
    style = _as_style(RemainingOnly())
    assert style.headers(decision) == {"RateLimit-Remaining": "4"}
    assert_type(Limiter(header_style=style).header_style, HeaderStyle | None)


def test_the_opentelemetry_observer_has_the_documented_types() -> None:
    decision = Decision(
        allowed=True, rate=Rate(5, MINUTE), remaining=4, reset_after=60.0, retry_after=0.0
    )
    observer = OTelObserver(meter_provider=MeterProvider())
    assert_type(observer, OTelObserver)
    assert_type(OTelObserver(), OTelObserver)
    assert_type(OTelObserver(rate=False), OTelObserver)
    assert_type(observer.on_decision(DecisionEvent("user:1", "search", 1, decision)), None)
    assert_type(observer.on_store_error(StoreErrorEvent(RuntimeError("down"), "allow")), None)
    assert_type(Limiter(observers=[_as_observer(observer)]), Limiter)


def test_the_fastapi_integration_has_the_documented_types() -> None:
    limiter = Limiter()
    built = limiter.limit("5/minute", key=client_ip, cost=1, scope=None, on_missing_key="raise")
    assert_type(built, RateLimitDependency)
    assert_type(paceapi.Slot(None), paceapi.Slot)
    assert_type(paceapi.XRateLimitHeaders(), paceapi.XRateLimitHeaders)
    assert_type(paceapi.IETFRateLimitHeaders(), paceapi.IETFRateLimitHeaders)
    assert_type(paceapi.JSONSerializer(), paceapi.JSONSerializer)
    assert_type(paceapi.PickleSerializer(), paceapi.PickleSerializer)
    assert_type(paceapi.Cache().namespace("user"), paceapi.Namespace)


def test_the_documented_429_is_what_fastapi_takes_as_responses() -> None:
    limiter = Limiter()
    documented = too_many_requests(limiter, Limiter(header_style=None))
    assert_type(documented, dict[int | str, dict[str, object]])
    # FastAPI's own `responses` arguments take it as it is, and merged with others.
    app = FastAPI(responses=documented)
    router = APIRouter(responses={**documented, 404: {"description": "Not found"}})

    @router.get("/", responses=too_many_requests(limiter))
    async def index() -> dict[str, str]:
        return {}

    app.include_router(router, responses=documented)
    assert list(documented) == [429]


def test_the_429_error_has_the_documented_types() -> None:
    decision = Decision(
        allowed=False, rate=Rate(1, SECOND), remaining=0, reset_after=1.0, retry_after=1.0
    )
    error = RateLimitExceeded(decision, headers={"X-RateLimit-Limit": "1"})
    assert_type(error.decision, Decision)
    assert_type(error.status_code, int)


def test_a_limit_can_be_told_to_count_only_failures() -> None:
    limiter = Limiter()
    assert_type(limiter.limit("5/minute", count="failures"), RateLimitDependency)
    assert_type(
        limiter.limit("5/minute", count="failures", failures={401, 403}), RateLimitDependency
    )
    assert_type(limiter.limit("5/minute", count="all", failures=None), RateLimitDependency)


async def a_meter_counts_and_answers_with_decisions(limiter: Limiter) -> None:
    budget = limiter.meter(
        "100/day", "5/second", key=client_ip, scope="chat", on_missing_key="skip"
    )
    assert_type(budget, MeterDependency)
    assert_type(limiter.meter(_plan_rate), MeterDependency)
    meter = paceapi.Meter(limiter, "user:1", ["100/day", Rate(5, SECOND)], scope="chat")
    assert_type(meter, paceapi.Meter)
    assert_type(await meter.hit(), Decision)
    assert_type(await meter.hit(2), Decision)
    assert_type(await meter.charge(40), Decision)
    assert_type(paceapi.Meter(limiter, None, "100/day"), paceapi.Meter)


async def _an_app(scope: Scope, receive: Receive, send: Send) -> None:
    raise NotImplementedError


async def _returns_no_response(request: Request) -> dict[str, str]:
    return {}


def test_the_starlette_middleware_takes_the_documented_options() -> None:
    limiter = Limiter()
    caller = first_of(paceapi.authenticated_user, client_ip)
    one = RateLimitMiddleware(_an_app, limiter=limiter)
    only_failures = RateLimitMiddleware(
        _an_app, limiter=limiter, rates="5/minute", count="failures", failures={401, 403}
    )
    assert_type(only_failures, RateLimitMiddleware)
    assert_type(one, RateLimitMiddleware)
    several = RateLimitMiddleware(
        _an_app,
        limiter=limiter,
        rates=["5/second", Rate(100, MINUTE)],
        key=caller,
        cost=2,
        scope="everything",
        on_missing_key="skip",
    )
    assert_type(several, RateLimitMiddleware)
    assert_type(
        RateLimitMiddleware(_an_app, limiter=limiter, rates="5/minute"),
        RateLimitMiddleware,
    )
    listed = Middleware(RateLimitMiddleware, limiter=limiter, rates=Rate(5, SECOND), key=client_ip)
    assert listed.kwargs["limiter"] is limiter


def test_a_limited_endpoint_is_async_and_keeps_its_parameters() -> None:
    limiter = Limiter()

    @limiter.limited("5/minute")
    async def search(request: Request) -> JSONResponse:
        return JSONResponse({})

    @limiter.limited("5/second", Rate(100, MINUTE), key=client_ip, cost=2, scope="reports")
    @limiter.limited("5/minute", count="failures", failures=[401], scope="failed reports")
    def blocking(request: Request) -> PlainTextResponse:
        return PlainTextResponse("done")

    class Items(HTTPEndpoint):
        @limiter.limited("5/minute", on_missing_key="skip")
        async def get(self, request: Request) -> Response:
            return PlainTextResponse("items")

    counted: Callable[[Request], Awaitable[Response]] = search
    off_the_loop: Callable[[Request], Awaitable[Response]] = blocking
    method: Callable[[Items, Request], Awaitable[Response]] = Items.get
    assert callable(counted)
    assert callable(off_the_loop)
    assert callable(method)


if TYPE_CHECKING:
    # Calls the type checkers must reject. Each ignore is itself checked, so if
    # one of these calls ever becomes valid, type-checking fails here.
    Rate("5", MINUTE)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    RedisStore("redis://localhost:6379")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    MongoStore("mongodb://localhost:27017")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    _mongo_client: AsyncMongoClient[dict[str, object]] = AsyncMongoClient("mongodb://localhost:1")
    MongoStore(_mongo_client)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    MongoStore(
        _mongo_client["app"],
        create_indexes="yes",  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    )
    MemcachedStore("memcached://localhost:11211")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]

    def reject_memcached_sweep(mc_store: MemcachedStore) -> SweepingStore:
        return mc_store  # type: ignore[return-value]  # pyright: ignore[reportReturnType]  # ty: ignore[invalid-explicit-return]

    def reject_memcached_sweep_if(mc_store: MemcachedStore) -> SelectiveSweepingStore:
        return mc_store  # type: ignore[return-value]  # pyright: ignore[reportReturnType]  # ty: ignore[invalid-explicit-return]

    _line: QueueingStore = MemoryStore()  # type: ignore[assignment]  # pyright: ignore[reportAssignmentType]  # ty: ignore[invalid-assignment]
    Limiter(on_store_error="ignore")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    Limiter(header_style="none")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    Limiter(fallback="memory")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    Limiter(store_timeout="1")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    Limiter(on_store_error="fallback")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    Limiter().limit(5)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    Limiter().limit("1/minute", cost="2")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    Limiter().limit("1/minute", on_missing_key="ignore")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    Limiter().limit("1/minute", name="shared")  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[unknown-argument]
    ClientIP(["10.0.0.0/8"])  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[too-many-positional-arguments]
    Limiter().meter("1/day", cost=2)  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[unknown-argument]
    Limiter().limit("1/minute", count="errors")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    Limiter().limit("1/minute", count="failures", failures=401)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    paceapi.Meter(Limiter(), "user:1", 100)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    RateLimitMiddleware(_an_app, limit="5/minute")  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[missing-argument, unknown-argument]
    RateLimitMiddleware(_an_app, limiter=Limiter(), rates=5)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    RateLimitMiddleware(_an_app, limiter=Limiter(), cost="2")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    RateLimitMiddleware(_an_app, limiter=Limiter(), on_missing_key="ignore")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    RateLimitMiddleware(_an_app, limiter=Limiter(), count="failures", failures=401)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    Limiter().limited("5/minute", count="errors")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    Limiter().limited(5)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    Limiter().limited("5/minute", cost="2")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    Limiter().limited("5/minute")(_returns_no_response)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


class _Reversing:
    """A serializer, written against nothing but the protocol's shape."""

    name = "reversing"

    def fingerprint(self, kind: type[object] | None) -> str:
        return "-"

    def dumps(self, value: object, kind: type[object] | None) -> bytes:
        return str(value)[::-1].encode()

    def loads(self, data: bytes, kind: type[object] | None) -> object:
        return data.decode()[::-1]


def _as_serializer(serializer: Serializer) -> Serializer:
    return serializer


def test_serializers_have_the_documented_types() -> None:
    for serializer in (JSONSerializer(), PickleSerializer(), _Reversing()):
        fitted = _as_serializer(serializer)
        assert_type(fitted.name, str)
        assert_type(fitted.fingerprint(None), str)
        assert_type(fitted.dumps("value", None), bytes)
        assert_type(fitted.loads(fitted.dumps("value", str), str), object)
    cache = Cache(serializer=_as_serializer(_Reversing()))
    assert_type(cache, Cache)
    assert_type(cache.namespace("blob", serializer=PickleSerializer(), schema=2), Namespace)


@dataclass
class _Profile:
    name: str


@pytest.mark.anyio
async def test_typed_cache_values_have_the_documented_types() -> None:
    users = Cache(ttl=60).namespace("user")
    ada = _Profile("Ada")
    assert_type(await users.set("profile", ada, type=_Profile), None)
    assert_type(await users.get("profile", type=_Profile), _Profile | None)
    missing = len(ada.name)
    assert_type(await users.get("profile", missing, type=_Profile), _Profile | int)
    assert_type(await users.get("profile", default=missing, type=_Profile), _Profile | int)
    assert_type(await users.get("profiles", type=list[_Profile]), list[_Profile] | None)
    assert_type(await users.get("profile"), object)

    async def make() -> _Profile:
        return ada

    async def make_many() -> list[_Profile]:
        return [ada]

    assert_type(await users.get_or_set("profile", make, type=_Profile), _Profile)
    assert_type(await users.get_or_set("profiles", make_many, type=list[_Profile]), list[_Profile])

    async def make_text() -> str:
        return "Ada"

    # A type that `make` does not return: mypy refuses it, pyright and ty take the two together,
    # and either way it is refused when it runs.
    with pytest.raises(TypeError, match="cannot be kept as the str it was declared as"):
        await users.get_or_set("profile", make, type=str)  # type: ignore[arg-type]

    # With no type declared, what comes back is whatever the serializer read.
    assert_type(await users.get_or_set("name", make_text, ttl=10), object)


@pytest.mark.anyio
async def test_a_scope_can_be_worked_out_as_a_uuid() -> None:
    accounts = Cache(ttl=60).namespace("account")

    def of_account(account: uuid.UUID) -> uuid.UUID:
        return account

    @accounts.cached("plan", entity=of_account, type=object)
    async def plan(account: uuid.UUID) -> str:
        return "free"

    assert_type(await plan(uuid.UUID(int=7)), str)


@pytest.mark.anyio
async def test_cached_functions_keep_their_signatures() -> None:
    users = Cache(ttl=60).namespace("user")

    @users.cached("profile", entity="user_id", key=("user_id",), ttl=30)
    async def load_profile(user_id: int, *, fresh: bool = False) -> _Profile:
        return _Profile("Ada")

    assert_type(await load_profile(1), _Profile)
    assert_type(await load_profile(user_id=1, fresh=True), _Profile)
    with pytest.raises(TypeError):
        await load_profile()  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[missing-argument]

    def whose(user_id: int) -> int:
        return user_id

    @users.cached("names", entity=whose, key=whose, type=object)
    async def names(user_id: int) -> list[str]:
        return ["Ada"]

    assert_type(await names(1), list[str])
    # What comes back is a coroutine, as from any async function, so it can be made a task.
    assert await asyncio.create_task(names(1)) == ["Ada"]

    @users.invalidates("profile", entity="user_id")
    async def rename(user_id: int, name: str) -> bool:
        return True

    assert_type(await rename(1, "Countess"), bool)
    with pytest.raises(TypeError):
        await rename(1)  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[missing-argument]

    @users.entity(1).invalidates()
    async def close() -> None: ...

    assert_type(await close(), None)

    @users.cached("slow", ttl=60, stale=30, refresh_after=45)
    async def slow_for(user_id: int) -> str:
        return "Ada"

    assert_type(await slow_for(1), str)

    async def slow() -> str:
        return "Ada"

    cache = Cache(jitter=0.1, lock_ttl=10, lock_wait=2)
    assert_type(cache.namespace("user", jitter=0.2), Namespace)
    assert_type(await cache.drain(), None)

    @users.cached("report", lock=True)
    async def report(user_id: int) -> list[str]:
        return ["Ada"]

    assert_type(await report(1), list[str])
    assert_type(await users.get_or_set("name", slow, type=str, lock=True), str)
    assert_type(await users.get_or_set("other", slow, lock=True), object)


@pytest.mark.anyio
async def test_a_route_whose_responses_are_kept_takes_what_its_endpoint_took() -> None:
    users = Cache(ttl=60).namespace("user")

    def whose(user_id: int) -> int:
        return user_id

    @users.response("profile", entity=whose, key="user_id", ttl=30, client_ttl=5)
    async def profile(user_id: int, *, fresh: bool = False) -> _Profile:
        return _Profile("Ada")

    with pytest.raises(TypeError, match="profile was called without a request"):
        assert_type(await profile(1, fresh=True), _Profile)
    with pytest.raises(TypeError):
        await profile()  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[missing-argument]
    # Who a response is for is not an option: it is the caller's own, or `shared`.
    with pytest.raises(TypeError):
        users.response("profile", private=True)  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[unknown-argument]
    # Nor is a type: what is cached is the response that is sent, not a value of one.
    with pytest.raises(TypeError):
        users.response("profile", type=_Profile)  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[unknown-argument]
    assert callable(users.response("catalog", shared=True))

    # A resource is optional: without one the route is cached under its endpoint's name.
    @users.response(ttl=30)
    async def settings(user_id: int) -> _Profile:
        return _Profile("Ada")

    with pytest.raises(TypeError, match="settings was called without a request"):
        assert_type(await settings(1), _Profile)
    assert callable(users.response())
    # Written without its parentheses, the decorator is given the endpoint as the resource.
    with pytest.raises(TypeError, match="with its parentheses"):
        users.response(settings)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    assert_type(Cache(ttl=60, credentials=["Authorization", "X-API-Key"]), Cache)
    # Naming none leaves signed-in requests uncached: that is the default.
    assert_type(Cache(ttl=60, credentials=None), Cache)

    # A key says who a request is from: one called with the request, or one for FastAPI.
    def by_request(request: Request) -> str | None:
        return request.headers.get("x-user")

    async def by_dependency(user_id: int = 0) -> str:
        return str(user_id)

    assert_type(Cache(ttl=60, caller=by_request), Cache)
    assert_type(Cache(ttl=60, caller=by_dependency), Cache)
    assert_type(Cache(ttl=60, caller=RequestHeader("X-User")), Cache)
    assert_type(Cache(ttl=60, caller=None), Cache)
    with pytest.raises(TypeError, match="caller must be a key"):
        Cache(ttl=60, caller="X-User")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]

    # An endpoint that is not async is run in a thread, and what is given back is async.
    @users.response("page", vary=["Accept-Language"], methods=["GET"])
    def page(request: Request) -> Response:
        return PlainTextResponse("hello")

    request = Request(
        {"type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": []}
    )
    sent = await page(request)
    assert_type(sent, Response)
    assert sent.body == b"hello"


def test_a_cache_can_be_turned_off() -> None:
    cache = Cache(ttl=60, enabled=False)
    assert_type(cache.enabled, bool)
    cache.enabled = True
    with cache.disabled() as nothing:
        assert_type(nothing, None)
        assert not cache.enabled


def test_a_store_can_be_given_after_a_cache_or_a_limiter_is_made() -> None:
    cache, limiter, store = Cache(ttl=60), Limiter(), MemoryStore()
    assert_type(cache.store, CacheStore)
    assert_type(limiter.store, LimiterStore)
    cache.store = store
    limiter.store = store
    cache.store = paceapi.TieredStore(store)
    assert limiter.store is store


def test_a_clock_can_be_given_after_a_cache_or_a_limiter_is_made() -> None:
    cache, limiter, clock = Cache(ttl=60), Limiter(), FrozenClock()
    assert_type(cache.clock, Clock | None)
    assert_type(limiter.clock, Clock | None)
    cache.clock = clock
    limiter.clock = clock
    assert limiter.clock is clock
    cache.clock = None
    limiter.clock = None
    assert cache.clock is None


def test_a_middleware_that_keeps_responses_takes_a_namespace() -> None:
    pages = Cache(ttl=60).namespace("pages")

    async def app(scope: Scope, receive: Receive, send: Send) -> None: ...

    kept = ResponseCacheMiddleware(
        app,
        namespace=pages,
        resource="public",
        ttl=30,
        entity=RequestHeader("X-API-Key"),
        client_ttl=10,
        vary=["Accept-Language"],
        credentials=["Authorization", "Cookie", "X-API-Key"],
        max_body=65_536,
    )
    assert_type(kept, ResponseCacheMiddleware)
    Starlette(middleware=[Middleware(ResponseCacheMiddleware, namespace=pages, resource="public")])
    FastAPI().add_middleware(ResponseCacheMiddleware, namespace=pages, resource="public")


def test_a_tiered_store_is_a_cache_store_over_another() -> None:
    store = paceapi.TieredStore(MemoryStore(), local_ttl=2.0, max_entries=100)
    assert_type(store, paceapi.TieredStore)
    cache = Cache(store, ttl=60)
    assert_type(cache.namespace("page"), Namespace)
    # A limiter's store counts, and this one does not.
    with pytest.raises(TypeError):
        Limiter(store)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    # It hands on a lock by name at run time, and a name it has not got is still an error.
    with pytest.raises(AttributeError):
        _ = store.local_ttl  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue, reportUnknownVariableType, reportUnknownMemberType]  # ty: ignore[missing-attribute]


@pytest.mark.anyio
async def test_a_concurrency_limit_gives_places_and_keeps_an_endpoints_type() -> None:
    limit = paceapi.ConcurrencyLimit(2, wait=0.5, retry_after=3)
    assert_type(limit.limit, int)
    assert_type(limit.wait, float)
    assert_type(limit.in_flight, int)
    place = await limit.acquire("user:1")
    assert_type(place, paceapi.Slot | None)
    assert place is not None
    assert_type(place.release(), None)

    @limit.held(key="user_id")
    async def report(user_id: int, month: str = "2026-11") -> dict[str, int]:
        return {month: user_id}

    assert_type(await report(1, month="2026-12"), dict[str, int])

    @limit.held()
    def plain(user_id: int) -> str:
        return str(user_id)

    assert_type(await plain(1), str)  # an endpoint that is not async is run in a thread
    error = paceapi.ConcurrencyLimitExceeded(limit)
    assert_type(error.limit, paceapi.ConcurrencyLimit)
    with limit.disabled() as nothing:
        assert_type(nothing, None)
    # A limit is a whole number of places.
    with pytest.raises(TypeError, match="limit must be a whole number"):
        paceapi.ConcurrencyLimit("2")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


@pytest.mark.anyio
async def test_a_deadline_keeps_an_endpoints_type() -> None:
    deadline = paceapi.Deadline(5)
    assert_type(deadline.seconds, float)
    assert_type(deadline.enabled, bool)

    @deadline.enforced()
    async def report(user_id: int, month: str = "2026-11") -> dict[str, int]:
        return {month: user_id}

    assert_type(await report(1, month="2026-12"), dict[str, int])
    error = paceapi.DeadlineExceeded(deadline)
    assert_type(error.deadline, paceapi.Deadline)
    with deadline.disabled() as nothing:
        assert_type(nothing, None)

    def plain(user_id: int) -> str:
        return str(user_id)

    # Work in a thread cannot be stopped, so an endpoint that is not async is refused:
    # by the type checkers, and when it is decorated.
    with pytest.raises(TypeError, match="is not async"):
        deadline.enforced()(plain)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def test_a_load_shedder_admits_or_turns_away() -> None:
    shedder = paceapi.LoadShedder(
        {"anonymous": 0.5}, max_in_flight=100, max_lag=0.25, retry_after=2
    )
    assert_type(shedder.load, float)
    assert_type(shedder.in_flight, int)
    assert_type(shedder.retry_after, float)
    place = shedder.admit("anonymous")
    assert_type(place, paceapi.Slot | None)
    error = paceapi.Overloaded(shedder)
    assert_type(error.shedder, paceapi.LoadShedder)
    with shedder.disabled() as nothing:
        assert_type(nothing, None)
    # A share is a number, and there has to be something to tell load by.
    with pytest.raises(TypeError, match="Give max_in_flight, max_lag or both"):
        paceapi.LoadShedder({"anonymous": 0.5})


def _plan(connection: HTTPConnection) -> str | None:
    return connection.headers.get("x-plan")


async def _plan_later(connection: HTTPConnection) -> str | None:
    return connection.headers.get("x-plan")


def test_load_shedding_middleware_takes_a_shedder_and_a_key() -> None:
    shedder = paceapi.LoadShedder({"anonymous": 0.5, "free": 1}, max_in_flight=100)
    assert_type(
        LoadSheddingMiddleware(_an_app, shedder=shedder, priority=_plan), LoadSheddingMiddleware
    )
    LoadSheddingMiddleware(_an_app, shedder=shedder, priority=_plan_later)
    Starlette(middleware=[Middleware(LoadSheddingMiddleware, shedder=shedder, priority=_plan)])
    FastAPI().add_middleware(LoadSheddingMiddleware, shedder=shedder, priority=_plan)
    assert_type(shedder.enabled, bool)
    shedder.enabled = False
    assert_type(paceapi.Overloaded(shedder, headers={"X-Why": "busy"}).status_code, int)
    # Both are needed, the shedder is a shedder, and a share is a number.
    with pytest.raises(TypeError):
        LoadSheddingMiddleware(_an_app, shedder=shedder)  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]  # ty: ignore[missing-argument]
    with pytest.raises(TypeError):
        LoadSheddingMiddleware(_an_app, shedder=100, priority=_plan)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError):
        LoadSheddingMiddleware(_an_app, shedder=shedder, priority="plan")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError):
        paceapi.LoadShedder({"anonymous": "half"}, max_in_flight=100)  # type: ignore[dict-item]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError):
        shedder.admit(7)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def test_the_coalescing_middleware_takes_header_names_and_a_size() -> None:
    assert_type(CoalescingMiddleware(_an_app), CoalescingMiddleware)
    tuned = CoalescingMiddleware(
        _an_app,
        vary=["Accept-Language"],
        credentials=("Authorization", "Cookie", "X-API-Key"),
        max_body=65_536,
    )
    assert_type(tuned, CoalescingMiddleware)
    listed = Middleware(CoalescingMiddleware, vary=["Accept-Language"])
    assert listed.kwargs == {"vary": ["Accept-Language"]}
    with pytest.raises(TypeError, match="max_body must be a whole number of bytes"):
        CoalescingMiddleware(_an_app, max_body="1MB")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


@pytest.mark.anyio
async def test_what_changed_before_the_first_release_is_typed_as_it_is_checked() -> None:
    limiter = Limiter()
    # A rate limit is always counted against someone: an address by default, and never `None`.
    with pytest.raises(TypeError):
        limiter.limit("5/minute", key=None)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError):
        limiter.meter("5/minute", key=None)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError):
        limiter.limited("5/minute", key=None)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError):
        RateLimitMiddleware(
            _an_app,
            limiter=limiter,
            key=None,  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
        )
    # No scope is `None`, for a count and for a meter.
    assert_type(await limiter.hit("user:1", "5/minute", scope=None), paceapi.Decision)
    assert_type(paceapi.Meter(limiter, "user:1", "5/minute", scope=None), paceapi.Meter)
    # A middleware that is not told which headers say who takes its cache's.
    pages = paceapi.Cache(ttl=60).namespace("page")
    front = ResponseCacheMiddleware(_an_app, namespace=pages, resource="page", credentials=None)
    assert_type(front, ResponseCacheMiddleware)
