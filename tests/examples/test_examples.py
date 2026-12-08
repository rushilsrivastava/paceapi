"""The example apps under examples/, driven as a caller would.

The documentation shows these files as they are, so these tests are what
keep the documentation true.
"""

import asyncio
import importlib.util
import logging
import math
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import GenericAlias, ModuleType
from typing import cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint
from pydantic import BaseModel
from starlette.applications import Starlette

from paceapi import (
    Cache,
    ConcurrencyLimit,
    Deadline,
    Decision,
    FixedWindow,
    Limiter,
    LoadShedder,
    MemoryStore,
    Rate,
    TieredStore,
    TokenBucket,
)
from paceapi.integrations.otel import OTelObserver
from paceapi.integrations.starlette import CoalescingMiddleware
from paceapi.observe import DecisionEvent, StoreErrorEvent
from paceapi.ratelimit.headers import IETFRateLimitHeaders
from paceapi.testing import FrozenClock

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def load(name: str) -> ModuleType:
    """Load examples/<name>.py by path, so nothing depends on how tests are run."""
    spec = importlib.util.spec_from_file_location(f"example_{name}", EXAMPLES / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build(name: str) -> tuple[FastAPI, FrozenClock]:
    clock = FrozenClock()
    app = load(name).create_app(Limiter(clock=clock, algorithm=FixedWindow()))
    assert isinstance(app, FastAPI)
    return app, clock


def codes(
    client: TestClient, path: str, count: int, headers: dict[str, str] | None = None
) -> list[int]:
    return [client.get(path, headers=headers).status_code for _ in range(count)]


def test_every_example_also_builds_an_app_of_its_own() -> None:
    names = sorted(path.stem for path in EXAMPLES.glob("*.py"))
    assert names == [
        "algorithm_window",
        "anonymous_or_user",
        "cache_after_commit",
        "cache_basics",
        "cache_functions",
        "cache_invalidation",
        "cache_lock",
        "cache_middleware",
        "cache_redis",
        "cache_responses",
        "cache_schema",
        "cache_stale",
        "cache_tiered",
        "cache_typed",
        "coalescing",
        "concurrency_limit",
        "deadline",
        "every_response",
        "fastapi_users",
        "from_aiocache",
        "from_cashews",
        "from_fastapi_cache",
        "from_fastapi_limiter",
        "from_limits",
        "from_slowapi",
        "header_style",
        "load_shedding",
        "logging_observer",
        "login_attempts",
        "login_own_errors",
        "memcached_store",
        "mongodb_store",
        "multi_tenant_cache",
        "openapi_429",
        "otel_metrics",
        "per_ip",
        "per_user",
        "plan_tiers",
        "production_api",
        "quickstart",
        "redis_fallback",
        "redis_store",
        "serializer_compressed",
        "several_limits",
        "starlette_app",
        "store_sqlite",
        "tenant_quota",
        "token_budget",
        "traffic_health_check",
        "traffic_together",
        "websocket_messages",
    ]
    for name in names:
        module = load(name)
        assert isinstance(module.app, Starlette)  # which a FastAPI app is as well
        if name.startswith(
            (
                "cache",
                "from_aiocache",
                "from_cashews",
                "from_fastapi_cache",
                "multi_tenant_cache",
                "serializer",
            )
        ):
            assert isinstance(module.cache, Cache)
        elif name == "production_api":
            assert isinstance(module.limiter, Limiter)
        elif name.startswith("concurrency"):
            assert isinstance(module.limit, ConcurrencyLimit)
        elif name == "deadline":
            assert isinstance(module.deadline, Deadline)
        elif name == "load_shedding":
            assert isinstance(module.shedder, LoadShedder)
        elif name == "coalescing":
            added = [cast("object", each.cls) for each in module.app.user_middleware]
            assert added == [CoalescingMiddleware]
        elif name == "memcached_store":
            assert callable(module.make_store)
        else:
            assert isinstance(module.limiter, Limiter)


def test_cache_basics_loads_a_profile_once_and_again_when_it_has_changed() -> None:
    module = load("cache_basics")
    clock = FrozenClock()
    with TestClient(module.create_app(Cache(clock=clock))) as client:
        assert client.get("/users/1").json() == {"name": "Ada"}
        assert client.get("/users/1").json() == {"name": "Ada"}
        assert client.get("/users/2").json() == {"name": "Grace"}
        assert module.LOADS == [1, 2]  # Ada's second request never reached the database
        assert client.put("/users/1", params={"name": "Countess"}).status_code == 200
        assert client.get("/users/1").json() == {"name": "Countess"}
        assert client.get("/users/2").json() == {"name": "Grace"}
        assert module.LOADS == [1, 2, 1]  # only Ada's was loaded again
        clock.advance(600)  # ten minutes on, both have run out their time
        assert client.get("/users/2").json() == {"name": "Grace"}
        assert module.LOADS == [1, 2, 1, 2]
        assert client.get("/users/3").status_code == 404


def test_cache_functions_loads_each_page_once_and_again_after_an_order() -> None:
    module = load("cache_functions")
    db = module.Database()
    with TestClient(module.create_app(Cache(clock=FrozenClock()), db)) as client:
        first = client.get("/users/1/orders").json()
        assert first == [{"id": 10, "item": "tea"}]
        assert client.get("/users/1/orders").json() == first
        assert client.get("/users/1/orders", params={"page": 1}).json() == first
        assert client.get("/users/1/orders", params={"page": 2}).json() == [
            {"id": 11, "item": "cups"}
        ]
        assert client.get("/users/2/orders").json() == []
        assert db.queries == [(1, 1), (1, 2), (2, 1)]  # each page of each user, once

        placed = client.post("/users/1/orders", json={"id": 12, "item": "a pot"})
        assert placed.json() == {"id": 12, "item": "a pot"}
        assert client.get("/users/1/orders", params={"page": 3}).json() == [placed.json()]
        assert client.get("/users/1/orders").json() == first
        assert client.get("/users/2/orders").json() == []  # nobody else's was dropped
        assert db.queries == [(1, 1), (1, 2), (2, 1), (1, 3), (1, 1)]


def test_cache_responses_keeps_each_users_response_and_drops_it_when_they_change_it() -> None:
    module = load("cache_responses")
    db = module.Database()
    ada, grace = {"Authorization": "Bearer 1"}, {"Authorization": "Bearer 2"}
    cache = Cache(clock=FrozenClock(), credentials=["Authorization", "Cookie"])  # the example's
    with TestClient(module.create_app(cache, db)) as client:
        first = client.get("/preferences", headers=ada)
        assert first.json() == {"theme": "light", "language": "en"}
        assert first.headers["cache-control"] == "private, max-age=30"
        # A browser keeps it for half a minute, and for whoever sent this header only:
        # not for the next person to sign in on it.
        assert first.headers["vary"] == "Authorization, Cookie"
        assert first.headers["cache-status"] == "paceapi; fwd=miss; stored"
        again = client.get("/preferences", headers=ada)
        assert again.json() == first.json()
        assert again.headers["cache-status"] == "paceapi; hit; ttl=300"
        # On what is kept as on what is made.
        assert again.headers["vary"] == "Authorization, Cookie"
        assert client.get("/preferences", headers=grace).json() == first.json()
        assert db.reads == [1, 2]  # once for each of them

        # Kept or not, it is for whoever is signed in.
        assert client.get("/preferences").status_code == 401
        # A browser that has it is told so, and sent nothing.
        unchanged = client.get(
            "/preferences", headers={**ada, "If-None-Match": first.headers["etag"]}
        )
        assert (unchanged.status_code, unchanged.content) == (304, b"")

        dark = {"theme": "dark", "language": "en"}
        assert client.put("/preferences", headers=ada, json=dark).json() == dark
        assert client.get("/preferences", headers=ada).json() == dark
        assert client.get("/preferences", headers=grace).json() == first.json()
        assert db.reads == [1, 2, 1]  # hers was read again, and nobody else's


def test_cache_middleware_keeps_what_is_for_anyone_in_front_and_what_is_someones_on_its_route() -> (
    None
):
    module = load("cache_middleware")
    db = module.Catalogue()
    ada = {"Authorization": "Bearer ada"}
    cache = Cache(clock=FrozenClock(), credentials=["Authorization", "Cookie"])  # the example's
    with TestClient(module.create_app(cache, db)) as client:
        first = client.get("/products/1")
        assert first.json() == {"id": 1, "name": "tea"}
        assert first.headers["cache-status"] == "paceapi; fwd=miss; stored"
        again = client.get("/products/1")
        assert again.json() == first.json()
        assert again.headers["cache-status"] == "paceapi; hit; ttl=60"
        assert again.headers["cache-control"] == "max-age=30"
        assert client.get("/products/9").status_code == 404
        assert client.get("/products/9").status_code == 404  # not kept: it did not succeed
        assert db.reads == ["product 1", "product 9", "product 9"]

        # Signed in, a request is passed on to the app, and its route keeps what is hers.
        assert client.get("/basket", headers=ada).json() == ["tea"]
        hers = client.get("/basket", headers=ada)
        assert hers.json() == ["tea"]
        assert hers.headers["cache-status"] == "paceapi; hit; ttl=60, paceapi; fwd=bypass"
        assert hers.headers["cache-control"] == "private, max-age=60"
        assert client.get("/basket").status_code == 401
        assert db.reads.count("basket of ada") == 1

        assert client.put("/products/1", params={"name": "green tea"}).status_code == 200
        assert client.get("/products/1").json() == {"id": 1, "name": "green tea"}


def test_cache_tiered_answers_from_memory_and_sees_another_workers_change_in_two_seconds() -> None:
    module = load("cache_tiered")
    shared, db, clock = MemoryStore(), module.Settings(), FrozenClock()

    def worker() -> TestClient:
        cache = Cache(TieredStore(shared, local_ttl=2.0), clock=clock)
        return TestClient(module.create_app(cache, db))

    with worker() as one, worker() as other:
        assert one.get("/flags").json() == {"new-checkout": False}
        assert other.get("/flags").json() == {"new-checkout": False}
        assert db.reads == 1  # made once, and read from the store they share by the other
        changed = other.put("/flags/new-checkout", params={"on": True})
        assert changed.json() == {"new-checkout": True}  # whoever changes it sees it at once
        clock.advance(1.9)
        assert one.get("/flags").json() == {"new-checkout": False}  # the other worker, not yet
        clock.advance(0.1)
        assert one.get("/flags").json() == {"new-checkout": True}  # and within two seconds
        assert db.reads == 2


def test_cache_redis_keeps_each_releases_values_apart_and_a_persistent_namespace_together() -> None:
    module = load("cache_redis")
    store = MemoryStore()  # which stands in for the server both releases share
    old = module.create_app(Cache(store, release="1f3a"), greeting="Hello")
    new = module.create_app(Cache(store, release="9c2e"), greeting="Kia ora")
    with TestClient(old) as before, TestClient(new) as after:
        assert before.get("/users/1/greeting").json() == "Hello, user 1"
        assert after.get("/users/1/greeting").json() == "Kia ora, user 1"  # not the old one's
        assert before.get("/users/1/greeting").json() == "Hello, user 1"
        assert before.get("/countries/NZ").json() == "New Zealand"
        assert after.get("/countries/NZ").json() == "New Zealand"
        assert module.LOADS == ["greeting for 1", "greeting for 1", "country NZ"]
        # The rollout is over, and the new release removes what the old one left behind.
        assert after.post("/admin/purge-other-releases").json() == {"removed": 1}
        assert after.get("/users/1/greeting").json() == "Kia ora, user 1"
        assert after.get("/countries/NZ").json() == "New Zealand"
        assert len(module.LOADS) == 3  # its own, and what every release shares, are still there
        assert before.get("/users/1/greeting").json() == "Hello, user 1"
        assert module.LOADS[3:] == ["greeting for 1"]  # the old one's had to be made again


def test_cache_lock_builds_a_report_once_for_two_processes() -> None:
    module = load("cache_lock")
    store = MemoryStore()  # which stands in for the server both processes share
    one = module.create_app(Cache(store))
    other = module.create_app(Cache(store))

    async def both_at_once() -> list[dict[str, int]]:
        transports = [httpx.ASGITransport(app=one), httpx.ASGITransport(app=other)]
        clients = [httpx.AsyncClient(transport=t, base_url="http://test") for t in transports]
        try:
            replies = await asyncio.gather(*(c.get("/reports/2026-11") for c in clients))
        finally:
            for client in clients:
                await client.aclose()
        return [reply.json() for reply in replies]

    assert asyncio.run(both_at_once()) == [{"orders": 1200, "refunds": 14}] * 2
    assert module.BUILT == ["2026-11"]


def test_concurrency_limit_lets_so_many_in_and_tells_the_rest_to_come_back() -> None:
    module = load("concurrency_limit")
    db = module.Warehouse()
    app = module.create_app(ConcurrencyLimit(2, retry_after=5), ConcurrencyLimit(1), db)
    ada, grace = {"Authorization": "Bearer ada"}, {"Authorization": "Bearer grace"}

    async def all_at_once() -> tuple[list[httpx.Response], list[httpx.Response]]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            reports = [asyncio.create_task(client.get("/reports/2026-11")) for _ in range(3)]
            exports = [
                asyncio.create_task(client.get("/export", headers=who)) for who in (ada, ada, grace)
            ]
            await asyncio.sleep(0.05)  # everyone who was let in is at work
            db.answer.set()
            return [await each for each in reports], [await each for each in exports]

    reports, exports = asyncio.run(all_at_once())
    assert sorted(reply.status_code for reply in reports) == [200, 200, 503]
    assert db.most == 2  # the third never reached the database
    busy = next(reply for reply in reports if reply.status_code == 503)
    assert busy.headers["retry-after"] == "5"
    assert busy.json() == {"detail": "Too many requests in flight. Try again in 5 seconds."}
    assert sorted(reply.status_code for reply in exports[:2]) == [200, 503]  # one each
    assert exports[2].text == "grace,0\ngrace,1\ngrace,2\n"


def test_deadline_stops_the_work_and_answers_504_on_a_route_and_on_the_whole_app() -> None:
    module = load("deadline")
    db = module.Warehouse()
    # Far enough apart that a machine that stalls does not pass both at once: the
    # request under both would then be answered by the app's deadline.
    app = module.create_app(Deadline(0.02), Deadline(0.25), db)

    async def both() -> list[httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return [await client.get("/reports/2026-11"), await client.get("/exports/2026-11")]

    report, export = asyncio.run(both())
    late = "The request took longer than its deadline of {} seconds."
    assert (report.status_code, report.json()) == (504, {"detail": late.format("0.02")})
    assert (export.status_code, export.json()) == (504, {"detail": late.format("0.25")})
    assert db.log == ["stopped 2026-11", "stopped 2026-11"]  # neither was left running


@pytest.mark.anyio
async def test_the_load_shedding_examples_own_app_answers() -> None:
    # As it is for whoever runs the file: its kitchen serves, and a request ends.
    transport = httpx.ASGITransport(app=load("load_shedding").app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        try:
            answer = await asyncio.wait_for(client.get("/menu"), 1)
        except TimeoutError:
            pytest.fail("the example's own app never answered")
    assert (answer.status_code, answer.json()) == (200, "served")


def test_coalescing_answers_everyone_who_asks_together_with_one_call() -> None:
    module = load("coalescing")
    db = module.Warehouse()
    app = module.create_app(db)

    async def a_crowd() -> list[httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            crowd = [asyncio.create_task(client.get("/reports/2026-11")) for _ in range(20)]
            other = asyncio.create_task(client.get("/reports/2026-10"))
            await asyncio.sleep(0.02)  # all of them are waiting on the warehouse, or on one who is
            db.answer.set()
            return [*[await each for each in crowd], await other]

    *crowd, other = asyncio.run(a_crowd())
    assert [reply.json() for reply in crowd] == [{"month": "2026-11", "orders": 1200}] * 20
    assert other.json() == {"month": "2026-10", "orders": 1200}
    assert db.asked == ["2026-11", "2026-10"]  # once for each month, however many asked


def test_load_shedding_turns_away_the_anonymous_first_and_never_who_pays() -> None:
    module = load("load_shedding")
    kitchen = module.Kitchen()
    app = module.create_app(LoadShedder({"anonymous": 0.5, "free": 1.0}, max_in_flight=4), kitchen)
    paid, free = {"X-API-Key": "key-paid"}, {"X-API-Key": "key-free"}

    async def at_work(count: int) -> None:
        for _ in range(2000):
            if kitchen.cooking >= count:
                return
            await asyncio.sleep(0.001)
        pytest.fail("they never got to work")  # a failure, and not a test that never ends

    async def a_busy_minute() -> list[httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            first = [asyncio.create_task(client.get("/menu", headers=paid)) for _ in range(2)]
            await at_work(2)  # half of what the process can do
            anonymous = await client.get("/menu")
            # A load balancer's check is of no class, and is answered however busy it is.
            check = await client.get("/healthz")
            more = [asyncio.create_task(client.get("/menu", headers=free)) for _ in range(2)]
            await at_work(4)  # all it can do
            free_now = await client.get("/menu", headers=free)
            still = asyncio.create_task(client.get("/menu", headers=paid))
            await at_work(5)
            kitchen.serve.set()
            return [anonymous, free_now, check, *[await each for each in (*first, *more, still)]]

    anonymous, free_now, check, *served = asyncio.run(a_busy_minute())
    assert anonymous.status_code == 503
    assert anonymous.json() == {"detail": "The server is busy. Try again in 1 second."}
    assert free_now.status_code == 503
    assert check.status_code == 200
    assert [reply.status_code for reply in served] == [200] * 5
    assert kitchen.cooking == 5  # neither of the two that were turned away reached the app


def test_cache_typed_gives_orders_back_as_orders() -> None:
    module = load("cache_typed")
    cache = Cache(clock=FrozenClock())
    with TestClient(module.create_app(cache)) as client:
        first = client.get("/users/1/orders").json()
        assert first == [{"id": 10, "total": "19.99", "placed_at": "2026-11-03T09:30:00Z"}]
        assert client.get("/users/1/orders").json() == first
        assert module.LOADS == [1]  # the second request never reached the database
        new = {"id": 11, "total": "5.00", "placed_at": "2026-12-01T12:00:00Z"}
        assert client.post("/users/1/orders", json=new).status_code == 200
        assert [order["id"] for order in client.get("/users/1/orders").json()] == [10, 11]
        assert module.LOADS == [1]  # what the POST kept was served
        assert client.get("/users/2/orders").json() == []
        assert module.LOADS == [1, 2]

    # The example's own `list[Order]`, which a type checker cannot follow into a module
    # that was loaded by its path.
    orders_type = cast("type[list[BaseModel]]", GenericAlias(list, (module.Order,)))

    async def cached() -> list[BaseModel]:
        orders = await cache.namespace("user").entity(1).get("orders", type=orders_type)
        assert orders is not None
        return orders

    ten, eleven = asyncio.run(cached())
    assert type(ten) is type(eleven) is module.Order
    assert ten.model_dump() == {
        "id": 10,
        "total": Decimal("19.99"),
        "placed_at": datetime(2026, 11, 3, 9, 30, tzinfo=UTC),
    }


def test_quickstart_limits_a_route_by_the_callers_address() -> None:
    with TestClient(load("quickstart").app) as client:
        assert codes(client, "/search", 6) == [200] * 5 + [429]


def test_per_ip_counts_each_forwarded_caller_and_ignores_forged_headers() -> None:
    app, _ = build("per_ip")
    with TestClient(app, client=("10.0.0.5", 50000)) as proxy:
        one = {"x-forwarded-for": "198.51.100.9"}
        other = {"x-forwarded-for": "198.51.100.10"}
        assert codes(proxy, "/search", 6, one) == [200] * 5 + [429]
        assert codes(proxy, "/search", 1, other) == [200]
    with TestClient(app, client=("203.0.113.7", 50000)) as direct:
        forged = [{"x-forwarded-for": f"1.1.1.{n}"} for n in range(6)]
        assert [direct.get("/search", headers=h).status_code for h in forged] == [200] * 5 + [429]
    # Something else on the balancer's own network is not the balancer. Were the whole
    # network trusted, it could say it was a new caller with every request.
    with TestClient(app, client=("10.0.9.9", 50000)) as neighbour:
        forged = [{"x-forwarded-for": f"1.1.2.{n}"} for n in range(6)]
        answers = [neighbour.get("/search", headers=h).status_code for h in forged]
        assert answers == [200] * 5 + [429]


def test_per_user_limits_each_user_and_counts_nothing_for_strangers() -> None:
    app, _ = build("per_user")
    with TestClient(app) as client:
        alice = {"authorization": "Bearer user-1"}
        bob = {"authorization": "Bearer user-2"}
        assert codes(client, "/me/reports", 4, alice) == [200, 200, 200, 429]
        assert codes(client, "/me/reports", 1, bob) == [200]
        assert codes(client, "/me/reports", 2) == [401, 401]


def test_per_user_answers_a_denial_in_its_own_words() -> None:
    app, _ = build("per_user")
    with TestClient(app) as client:
        alice = {"authorization": "Bearer user-1"}
        codes(client, "/me/reports", 3, alice)
        denied = client.get("/me/reports", headers=alice)
    assert denied.status_code == 429
    assert denied.json() == {"error": "slow_down", "retry_after_seconds": 60}
    assert denied.headers["retry-after"] == "60"


def test_plan_tiers_gives_each_plan_its_own_rate() -> None:
    app, _ = build("plan_tiers")
    with TestClient(app) as client:
        assert codes(client, "/v1/data", 3, {"x-api-key": "free-key"}) == [200, 200, 429]
        assert codes(client, "/v1/data", 21, {"x-api-key": "pro-key"}) == [200] * 20 + [429]
        assert codes(client, "/v1/data", 1, {"x-api-key": "made-up"}) == [401]
        assert codes(client, "/v1/data", 1) == [401]


def test_anonymous_or_user_covers_both_kinds_of_caller() -> None:
    app, _ = build("anonymous_or_user")
    with TestClient(app, client=("203.0.113.7", 50000)) as client:
        signed_in = {"authorization": "Bearer user-1"}
        assert codes(client, "/feed", 3) == [200, 200, 429]  # anonymous: 2 a minute
        assert codes(client, "/feed", 11, signed_in) == [200] * 10 + [429]  # signed in: 10


def test_tenant_quota_is_one_allowance_across_routes() -> None:
    app, _ = build("tenant_quota")
    with TestClient(app) as client:
        acme, globex = {"x-tenant": "acme"}, {"x-tenant": "globex"}
        assert codes(client, "/invoices", 2, acme) == [200, 200]
        assert codes(client, "/customers", 3, acme) == [200, 200, 429]  # the same four
        assert codes(client, "/invoices", 1, acme) == [429]
        assert codes(client, "/invoices", 1, globex) == [200]


def test_several_limits_enforces_both_rates_of_one_limit() -> None:
    app, clock = build("several_limits")
    with TestClient(app) as client:
        assert codes(client, "/api/items", 3) == [200, 200, 429]  # 2 a second
        clock.advance(1)
        assert codes(client, "/api/items", 3) == [200, 200, 429]
        clock.advance(1)
        denied = client.get("/api/items")  # a fresh second, but 4 this minute already
    assert denied.status_code == 429
    assert denied.headers["retry-after"] == "58"


def test_several_limits_shares_one_allowance_across_a_router() -> None:
    app, _ = build("several_limits")
    with TestClient(app) as client:
        assert codes(client, "/api/status", 10) == [200] * 10
        assert codes(client, "/api/status", 1) == [429]
        assert codes(client, "/api/items", 1) == [429]  # its own limits are untouched


def test_several_limits_lets_routes_take_different_amounts_from_one_allowance() -> None:
    app, _ = build("several_limits")
    with TestClient(app) as client:
        # Sixty a minute between the two routes. An export takes ten, a search one.
        first = client.post("/exports")
        assert (first.status_code, first.headers["x-ratelimit-remaining"]) == (200, "50")
        assert codes(client, "/search", 10) == [200] * 10
        exports = [client.post("/exports").status_code for _ in range(5)]
        assert exports == [200, 200, 200, 200, 429]  # forty were left: four exports
        assert codes(client, "/search", 1) == [429]  # and nothing for a search either


def test_several_limits_lets_a_routers_limit_cost_each_route_what_it_should() -> None:
    app, _ = build("several_limits")
    with TestClient(app) as client:
        # One limit on the router, counted once for each request, at the route's own cost.
        rebuilt = client.post("/index/rebuild")
        assert (rebuilt.status_code, rebuilt.headers["x-ratelimit-remaining"]) == (200, "50")
        assert client.get("/index/entries").headers["x-ratelimit-remaining"] == "49"
        assert [client.post("/index/rebuild").status_code for _ in range(5)] == [
            *[200] * 4,
            429,
        ]


def test_several_limits_counts_a_batch_for_as_many_as_it_holds() -> None:
    app, _ = build("several_limits")
    with TestClient(app) as client:

        def send(size: int) -> tuple[int, str | None]:
            reply = client.post("/batch", json={"items": ["item"] * size})
            return reply.status_code, reply.headers.get("x-ratelimit-remaining")

        assert send(40) == (200, "60")
        assert send(50) == (200, "10")
        assert send(20)[0] == 429  # does not fit what is left, and counts for nothing
        assert send(10) == (200, "0")  # so what is left can still be used
        assert send(51)[0] == 422  # more than a batch may hold: refused before it is counted


def test_every_response_carries_the_headers_even_one_the_endpoint_built_itself() -> None:
    app, _ = build("every_response")
    with TestClient(app) as client:
        made_by_hand = client.get("/report.csv")
        an_error = client.get("/reports/2019")
        over = client.get("/report.csv")
    assert made_by_hand.headers["content-type"].startswith("text/csv")
    assert made_by_hand.headers["x-ratelimit-limit"] == "2"
    assert made_by_hand.headers["x-ratelimit-remaining"] == "1"
    assert (an_error.status_code, an_error.headers["x-ratelimit-remaining"]) == (404, "0")
    assert over.status_code == 429


def test_openapi_429_documents_the_limited_routes_and_sends_the_drafts_headers() -> None:
    module = load("openapi_429")
    app = module.create_app(
        Limiter(clock=FrozenClock(), algorithm=FixedWindow(), header_style=IETFRateLimitHeaders())
    )
    paths = app.openapi()["paths"]
    documented = paths["/reports/{year}"]["get"]["responses"]["429"]
    assert set(documented["headers"]) == {"Retry-After", "RateLimit-Policy", "RateLimit"}
    assert "429" not in paths["/health"]["get"]["responses"]
    with TestClient(app) as client:
        first = client.get("/reports/2024")
        client.get("/reports/2025")
        over = client.get("/reports/2026")
    assert first.headers["ratelimit-policy"] == '"2/60s";q=2;w=60'
    assert first.headers["ratelimit"] == '"2/60s";a=1;w=60'
    assert (over.status_code, over.headers["retry-after"]) == (429, "60")
    # The example's own limiter sends the draft's headers as well.
    with TestClient(module.app) as client:
        assert "ratelimit-policy" in client.get("/reports/2024").headers


def test_fastapi_users_limits_each_signed_in_user_by_their_id() -> None:
    app, _ = build("fastapi_users")
    ada, grace = {"Authorization": "Bearer ada-token"}, {"Authorization": "Bearer grace-token"}
    with TestClient(app) as client:
        # Nobody signed in: the library's own 401, and nothing is counted against anyone.
        assert codes(client, "/me", 5) == [401] * 5
        assert codes(client, "/me", 4, ada) == [200, 200, 200, 429]
        assert codes(client, "/me", 3, grace) == [200, 200, 200]  # from the same address
        assert "Try again in 60 seconds" in client.get("/me", headers=grace).json()["detail"]


def test_fastapi_users_counts_a_caller_who_is_not_signed_in_by_address() -> None:
    app, _ = build("fastapi_users")
    ada = {"Authorization": "Bearer ada-token"}
    with TestClient(app) as client:
        assert codes(client, "/articles", 4) == [200, 200, 200, 429]
        # Signing in is a way out of the crowd at that address, into an allowance of one's own.
        assert codes(client, "/articles", 4, ada) == [200, 200, 200, 429]


def test_from_slowapi_gives_every_route_of_the_router_a_default_of_its_own() -> None:
    app, _ = build("from_slowapi")
    with TestClient(app) as client:
        assert codes(client, "/items", 101) == [*[200] * 100, 429]
        # Each route has the default to itself: the one above is used up, this one is not.
        assert client.get("/reports/daily").status_code == 200


def test_from_slowapi_limits_one_route_more_tightly_and_answers_as_paceapi_does() -> None:
    app, _ = build("from_slowapi")
    with TestClient(app) as client:
        assert codes(client, "/search", 5) == [200] * 5
        over = client.get("/search")
    assert over.status_code == 429
    assert over.json() == {"detail": "Rate limit exceeded. Try again in 60 seconds."}
    assert over.headers["retry-after"] == "60"
    assert (over.headers["x-ratelimit-limit"], over.headers["x-ratelimit-remaining"]) == ("5", "0")


def test_from_slowapi_shares_one_allowance_between_two_routes() -> None:
    app, _ = build("from_slowapi")
    with TestClient(app) as client:
        assert codes(client, "/reports/daily", 6) == [200] * 6
        assert codes(client, "/reports/weekly", 5) == [200, 200, 200, 200, 429]
        assert client.get("/reports/daily").status_code == 429


def test_from_slowapi_leaves_a_route_off_the_router_without_any_limit() -> None:
    app, _ = build("from_slowapi")
    with TestClient(app) as client:
        replies = [client.get("/health") for _ in range(150)]
    assert {reply.status_code for reply in replies} == {200}
    assert "x-ratelimit-limit" not in replies[0].headers


def test_the_logging_observer_logs_requests_turned_away_and_not_who_sent_them(
    caplog: pytest.LogCaptureFixture,
) -> None:
    module = load("logging_observer")
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow(), observers=[module.LogDenials()])
    app = module.create_app(limiter)
    with caplog.at_level(logging.INFO, logger="myapp.ratelimit"), TestClient(app) as client:
        assert codes(client, "/search", 3) == [200, 200, 429]
    assert [record.getMessage() for record in caplog.records] == [
        "Turned away on GET /search, which allows 2/60s"
    ]
    assert "testclient" not in caplog.text  # the caller's key is in the event, and left there


def test_the_logging_observer_takes_neither_a_look_nor_a_charge_for_a_request_turned_away(
    caplog: pytest.LogCaptureFixture,
) -> None:
    observer = load("logging_observer").LogDenials()
    over = Decision(
        allowed=False, rate=Rate(2, 60.0), remaining=0, reset_after=60.0, retry_after=60.0
    )
    with caplog.at_level(logging.INFO, logger="myapp.ratelimit"):
        observer.on_decision(DecisionEvent("u", "chat", 0, over))  # a look at a caller in debt
        observer.on_decision(DecisionEvent("u", "chat", 5, over, forced=True))  # a charge
        assert caplog.records == []
        observer.on_decision(DecisionEvent("u", "chat", 1, over))
    assert [record.getMessage() for record in caplog.records] == [
        "Turned away on chat, which allows 2/60s"
    ]


def test_the_logging_observer_logs_a_store_failure_and_what_became_of_the_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    observer = load("logging_observer").LogDenials()
    with caplog.at_level(logging.INFO, logger="myapp.ratelimit"):
        observer.on_store_error(StoreErrorEvent(ConnectionError("no route to host"), "allow"))
    assert [record.getMessage() for record in caplog.records] == [
        "The rate limit store failed (no route to host). What became of the request: allow"
    ]


def test_the_logging_observer_logs_the_calls_that_failed_and_not_every_request_of_an_outage(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A store that is down is left alone after a few failures, and every request that
    # comes meanwhile tells an event too. Logged, each would be a line.
    observer = load("logging_observer").LogDenials()
    with caplog.at_level(logging.INFO, logger="myapp.ratelimit"):
        observer.on_store_error(StoreErrorEvent(ConnectionError("down"), "allow"))
        for _ in range(100):
            observer.on_store_error(StoreErrorEvent(ConnectionError("down"), "allow", asked=False))
    assert len(caplog.records) == 1


def test_otel_metrics_counts_decisions_under_the_documented_names() -> None:
    reader = InMemoryMetricReader()
    observer = OTelObserver(meter_provider=MeterProvider(metric_readers=[reader]))
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow(), observers=[observer])
    with TestClient(load("otel_metrics").create_app(limiter)) as client:
        assert codes(client, "/search", 3) == [200, 200, 429]
    data = reader.get_metrics_data()
    assert data is not None
    metrics = [
        metric
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    ]
    assert [metric.name for metric in metrics] == ["paceapi.rate_limit.decisions"]
    counted = {
        (
            point.attributes["paceapi.rate_limit.result"],
            point.attributes["paceapi.rate_limit.kind"],
        ): point.value
        for point in metrics[0].data.data_points
        if isinstance(point, NumberDataPoint) and point.attributes is not None
    }
    assert counted == {("allowed", "count"): 2, ("denied", "count"): 1}
    one = metrics[0].data.data_points[0]
    assert dict(one.attributes or {}) | {"paceapi.rate_limit.result": "allowed"} == {
        "paceapi.rate_limit.scope": "GET /search",
        "paceapi.rate_limit.rate": "2/60s",
        "paceapi.rate_limit.result": "allowed",
        "paceapi.rate_limit.kind": "count",
    }


def test_the_token_budget_is_charged_what_each_request_used() -> None:
    clock = FrozenClock()
    app = load("token_budget").create_app(Limiter(clock=clock, algorithm=TokenBucket()))
    prompt = {"prompt": "hello"}
    acme, globex = {"X-Api-Key": "acme-key"}, {"X-Api-Key": "globex-key"}
    with TestClient(app) as client:
        # 1,000 tokens a day, and each reply costs the 400 it turned out to use.
        first = client.post("/chat", json=prompt, headers=acme)
        assert (first.status_code, first.json()["tokens"]) == (200, 400)
        assert [client.post("/chat", json=prompt, headers=acme).status_code for _ in range(2)] == [
            200,
            200,
        ]
        refused = client.post("/chat", json=prompt, headers=acme)  # the third went 200 over
        assert refused.status_code == 429
        # A token bucket has the debt paid back first: 200 tokens and the one that lets
        # the caller in, at 1,000 a day.
        assert int(refused.headers["retry-after"]) == math.ceil(201 * 86.4)
        # Each customer has a budget of their own, and a made-up key has none.
        assert client.post("/chat", json=prompt, headers=globex).status_code == 200
        made_up = client.post("/chat", json=prompt, headers={"X-Api-Key": "made-up"})
        assert made_up.status_code == 401
        clock.advance(201 * 86.4 + 1)
        assert client.post("/chat", json=prompt, headers=acme).status_code == 200


def test_the_token_budgets_own_limiter_makes_a_caller_pay_a_debt_back() -> None:
    with TestClient(load("token_budget").app) as client:
        replies = [
            client.post("/chat", json={"prompt": "hello"}, headers={"X-Api-Key": "acme-key"})
            for _ in range(4)
        ]
    assert [reply.status_code for reply in replies] == [200, 200, 200, 429]
    # Hours, for the debt, where a window would say when it ends: most of a day or more.
    assert 17_000 < int(replies[3].headers["retry-after"]) < 17_400


def test_login_attempts_counts_wrong_passwords_and_not_logins() -> None:
    app, clock = build("login_attempts")
    right = {"username": "ada", "password": "correct horse"}
    wrong = {"username": "ada", "password": "guess"}
    with TestClient(app) as client:
        assert [client.post("/login", json=right).status_code for _ in range(8)] == [200] * 8
        assert [client.post("/login", json=wrong).status_code for _ in range(5)] == [401] * 5
        locked = client.post("/login", json=right)  # even the right password has to wait now
        assert locked.status_code == 429
        assert 0 < int(locked.headers["retry-after"]) <= 15 * 60
        clock.advance(15 * 60)
        assert client.post("/login", json=right).status_code == 200


def guess(client: TestClient, username: str, attempt: str = "guess") -> int:
    """Try to sign in, and say how it was answered. The password is wrong unless given."""
    return client.post("/login", json={"username": username, "password": attempt}).status_code


def test_a_login_that_raises_its_own_error_counts_the_wrong_passwords_itself() -> None:
    # The app answers its own `WrongPasswordError` with a 401, in a handler. A limit that counts
    # failures by status sees that error go by before it is a 401, so the endpoint counts.
    app, _ = build("login_own_errors")
    guess = {"username": "ada", "password": "guess"}
    right = {"username": "ada", "password": "correct horse"}
    with TestClient(app) as client:
        assert [client.post("/login", json=right).status_code for _ in range(6)] == [200] * 6
        answers = [client.post("/login", json=guess).status_code for _ in range(6)]
        assert answers == [401] * 5 + [429]
        assert client.post("/login", json=right).status_code == 429  # that account, from here
        other = {"username": "grace", "password": "guess"}
        assert client.post("/login", json=other).status_code == 401  # another is not held up


def test_a_burst_of_guesses_at_a_login_that_counts_for_itself_is_bounded() -> None:
    # A meter looks on the way in and charges afterwards. Guesses that arrive together
    # all look before any of them has been charged, so something has to bound the burst.
    app, _ = build("login_own_errors")
    guess = {"username": "ada", "password": "guess"}

    async def burst() -> list[int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            answers = await asyncio.gather(*(client.post("/login", json=guess) for _ in range(50)))
        return [answer.status_code for answer in answers]

    answers = asyncio.run(burst())
    assert answers.count(401) == 20  # what the limit on every attempt lets in at once
    assert answers.count(429) == 30


def test_a_login_that_counts_for_itself_counts_each_address_apart() -> None:
    app, _ = build("login_own_errors")
    guess = {"username": "ada", "password": "guess"}
    with TestClient(app, client=("203.0.113.7", 50000)) as one:
        assert [one.post("/login", json=guess).status_code for _ in range(6)] == [401] * 5 + [429]
    with TestClient(app, client=("198.51.100.9", 50000)) as other:
        assert other.post("/login", json=guess).status_code == 401  # not held up by the first


def test_login_attempts_counts_each_account_at_each_address_apart() -> None:
    app, _ = build("login_attempts")
    with TestClient(app, client=("203.0.113.7", 50000)) as here:
        assert [guess(here, "ada") for _ in range(6)] == [*[401] * 5, 429]
        # Another account has five guesses of its own from the same address.
        assert guess(here, "grace") == 401
        # The same account written another way is the same account.
        assert guess(here, "  ADA ") == 429
    with TestClient(app, client=("198.51.100.9", 50000)) as elsewhere:
        # A stranger's guesses do not lock the account's owner out anywhere else.
        assert guess(elsewhere, "ada", "correct horse") == 200


def test_login_attempts_refuses_a_name_too_long_to_be_a_username() -> None:
    # Refused before anything is counted for it or looked up.
    app, _ = build("login_attempts")
    with TestClient(app) as client:
        assert guess(client, "a" * 256) == 422
        assert guess(client, "a" * 255) == 401


def test_login_attempts_caps_how_many_attempts_a_minute_can_hold() -> None:
    # Guesses sent at the same moment are all let in by a limit that counts failures, so an
    # ordinary limit in front caps them. It counts every attempt, whatever came of it.
    app, clock = build("login_attempts")
    right = {"username": "ada", "password": "correct horse"}
    with TestClient(app) as client:
        assert [client.post("/login", json=right).status_code for _ in range(21)] == [
            *[200] * 20,
            429,
        ]
        clock.advance(60)
        assert client.post("/login", json=right).status_code == 200


def test_websocket_messages_are_counted_one_by_one() -> None:
    app, _ = build("websocket_messages")
    with TestClient(app) as client, client.websocket_connect("/chat") as socket:
        replies: list[str] = []
        for word in ("one", "two", "three", "four"):
            socket.send_text(word)
            replies.append(socket.receive_text())
    assert replies == ["ONE", "TWO", "THREE", "Slow down: try again in 60 seconds."]


def test_the_starlette_app_limits_the_whole_app_and_one_endpoint_more_tightly() -> None:
    app = load("starlette_app").create_app(Limiter(clock=FrozenClock(), algorithm=FixedWindow()))
    assert isinstance(app, Starlette)
    assert not isinstance(app, FastAPI)
    ada = {"Authorization": "Bearer ada"}
    with TestClient(app) as client:
        # The endpoint's own limit: two a minute for each caller.
        searches = [client.get("/search", params={"q": "tea"}) for _ in range(3)]
        assert [reply.status_code for reply in searches] == [200, 200, 429]
        assert searches[0].json() == {"query": "tea"}
        assert searches[0].headers["x-ratelimit-remaining"] == "1"
        assert searches[2].text == "Rate limit exceeded. Try again in 60 seconds."
        # A signed-in caller is counted as that user, not by the address they share.
        assert codes(client, "/search", 3, ada) == [200, 200, 429]
        # The limit on the whole app: a hundred a minute for each caller, whatever the
        # route. Ada has made three requests already.
        assert codes(client, "/", 97, ada) == [200] * 97
        over = client.get("/", headers=ada)
        assert client.get("/").status_code == 200  # someone else still has theirs
    assert over.status_code == 429
    assert over.json() == {"detail": "Rate limit exceeded. Try again in 60 seconds."}


def test_the_starlette_app_counts_only_the_logins_that_failed() -> None:
    app = load("starlette_app").create_app(Limiter(clock=FrozenClock(), algorithm=FixedWindow()))
    right, wrong = {"password": "correct horse"}, {"password": "guess"}
    with TestClient(app) as client:
        assert [client.post("/login", json=right).status_code for _ in range(5)] == [200] * 5
        assert [client.post("/login", json=wrong).status_code for _ in range(3)] == [401] * 3
        assert client.post("/login", json=right).status_code == 429


# The tests from here on are shown on the "Testing your app" page of the documentation.
# They are written as a test for the per_user example would be in an app of your own.

per_user = load("per_user")
ALICE = {"authorization": "Bearer user-1"}


# --8<-- [start:disabled]
def test_a_route_without_meeting_its_limit() -> None:
    with per_user.limiter.disabled(), TestClient(per_user.app) as client:
        replies = [client.get("/me/reports", headers=ALICE) for _ in range(10)]
    assert all(reply.status_code == 200 for reply in replies)


# --8<-- [end:disabled]


# --8<-- [start:clock]
def test_the_allowance_comes_back_in_time() -> None:
    clock = FrozenClock()
    app = per_user.create_app(Limiter(clock=clock))
    with TestClient(app) as client:
        replies = [client.get("/me/reports", headers=ALICE) for _ in range(4)]
        assert [reply.status_code for reply in replies] == [200, 200, 200, 429]

        clock.advance(int(replies[-1].headers["retry-after"]))
        assert client.get("/me/reports", headers=ALICE).status_code == 200


# --8<-- [end:clock]


# --8<-- [start:clock-later]
@pytest.fixture
def clock() -> Iterator[FrozenClock]:
    frozen = FrozenClock()
    per_user.limiter.clock = frozen
    per_user.limiter.store = MemoryStore()  # nothing counted by another clock
    yield frozen
    per_user.limiter.clock = None
    per_user.limiter.store = MemoryStore()


def test_the_allowance_of_the_apps_own_limiter_comes_back_in_time(clock: FrozenClock) -> None:
    with TestClient(per_user.app) as client:
        replies = [client.get("/me/reports", headers=ALICE) for _ in range(4)]
        assert [reply.status_code for reply in replies] == [200, 200, 200, 429]

        clock.advance(int(replies[-1].headers["retry-after"]))
        assert client.get("/me/reports", headers=ALICE).status_code == 200


# --8<-- [end:clock-later]


# --8<-- [start:override]
def test_as_a_user_of_your_choosing() -> None:
    app = per_user.create_app(Limiter())
    app.dependency_overrides[per_user.current_user] = lambda: per_user.User(7)
    with TestClient(app) as client:
        replies = [client.get("/me/reports") for _ in range(4)]  # no token needed
    assert replies[0].json() == {"user": 7}
    assert [reply.status_code for reply in replies] == [200, 200, 200, 429]


# --8<-- [end:override]


# --8<-- [start:fresh-store]
@pytest.fixture
def nothing_counted() -> None:
    per_user.limiter.store = MemoryStore()


@pytest.mark.usefixtures("nothing_counted")
def test_the_limit_from_a_clean_start() -> None:
    with TestClient(per_user.app) as client:
        replies = [client.get("/me/reports", headers=ALICE) for _ in range(4)]
    assert [reply.status_code for reply in replies] == [200, 200, 200, 429]


# --8<-- [end:fresh-store]


@pytest.mark.usefixtures("nothing_counted")
def test_the_test_after_it_starts_clean_as_well() -> None:
    # The one above spent the allowance, in a store this test's fixture has replaced.
    test_the_limit_from_a_clean_start()
