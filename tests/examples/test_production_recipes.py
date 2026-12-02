"""Integration tests for the production API and multi-tenant cache recipes."""

import asyncio

import httpx
from fastapi.testclient import TestClient

from paceapi import (
    Cache,
    ConcurrencyLimit,
    Deadline,
    FixedWindow,
    Limiter,
    LoadShedder,
    MemoryStore,
)
from paceapi.testing import FrozenClock
from tests.examples.test_cache_examples import settle
from tests.examples.test_examples import load

ADA = {"Authorization": "Bearer paid-ada"}
BOB = {"Authorization": "Bearer free-bob"}


def test_production_api_coalesces_and_caches_public_catalog() -> None:
    module = load("production_api")
    db = module.Store()
    clock = FrozenClock()
    app = module.create_app(
        limiter=Limiter(clock=clock, algorithm=FixedWindow()),
        cache=Cache(clock=clock),
        shedder=LoadShedder({"anonymous": 0.5}, max_in_flight=100),
        app_deadline=Deadline(30),
        app_concurrency=ConcurrencyLimit(50),
        export_concurrency=ConcurrencyLimit(2),
        export_deadline=Deadline(10),
        db=db,
    )

    async def burst() -> list[httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            first_wave = await asyncio.gather(*(client.get("/catalog") for _ in range(8)))
            cached = await client.get("/catalog")
            return [*first_wave, cached]

    replies = asyncio.run(burst())
    assert [r.status_code for r in replies] == [200] * 9
    assert db.catalog_reads == 1
    assert replies[-1].headers["cache-status"].startswith("paceapi; hit")


def test_production_api_isolates_user_cache_invalidates_on_write_and_rate_limits() -> None:
    module = load("production_api")
    db = module.Store()
    clock = FrozenClock()
    app = module.create_app(
        limiter=Limiter(clock=clock, algorithm=FixedWindow()),
        cache=Cache(clock=clock),
        shedder=LoadShedder({"anonymous": 0.5}, max_in_flight=100),
        app_deadline=Deadline(30),
        app_concurrency=ConcurrencyLimit(50),
        export_concurrency=ConcurrencyLimit(2),
        export_deadline=Deadline(10),
        db=db,
        user_rate="3/minute",
    )

    with TestClient(app) as client:
        assert client.get("/me/projects").status_code == 401

        assert client.get("/me/projects", headers=ADA).json() == [{"id": "p1", "name": "Core API"}]
        assert client.get("/me/projects", headers=ADA).json() == [{"id": "p1", "name": "Core API"}]
        assert db.project_reads == ["ada"]

        created = client.post("/me/projects", headers=ADA, json={"id": "p3", "name": "Billing"})
        assert created.status_code == 200
        # GET /me/projects and POST /me/projects have distinct scopes, so GET still has 1 left.
        refreshed = client.get("/me/projects", headers=ADA)
        assert refreshed.status_code == 200
        assert [p["id"] for p in refreshed.json()] == ["p1", "p3"]
        assert db.project_reads == ["ada", "ada"]

        # 4th GET /me/projects for Ada is rate-limited; Bob is unaffected.
        assert client.get("/me/projects", headers=ADA).status_code == 429
        assert client.get("/me/projects", headers=BOB).json() == [{"id": "p2", "name": "Starter"}]


def test_production_api_enforces_export_concurrency_and_deadline() -> None:
    module = load("production_api")
    db = module.Store(ready=False)
    app = module.create_app(
        limiter=Limiter(clock=FrozenClock(), algorithm=FixedWindow()),
        cache=Cache(),
        shedder=LoadShedder({"anonymous": 0.5}, max_in_flight=100),
        app_deadline=Deadline(30),
        app_concurrency=ConcurrencyLimit(50),
        export_concurrency=ConcurrencyLimit(1, retry_after=5),
        export_deadline=Deadline(0.05),
        db=db,
    )

    async def scenario() -> tuple[httpx.Response, httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            first = asyncio.create_task(client.post("/me/export", headers=ADA))
            await db.export_started.wait()
            second = await client.post("/me/export", headers=ADA)
            return await first, second

    timed_out, rejected = asyncio.run(scenario())
    assert rejected.status_code == 503
    assert rejected.headers["retry-after"] == "5"
    assert timed_out.status_code == 504


def test_production_api_sheds_anonymous_without_consuming_quota_and_keeps_healthz() -> None:
    module = load("production_api")
    db = module.Store(ready=False)
    app = module.create_app(
        limiter=Limiter(clock=FrozenClock(), algorithm=FixedWindow()),
        cache=Cache(),
        shedder=LoadShedder({"anonymous": 0.5}, max_in_flight=2),
        app_deadline=Deadline(30),
        app_concurrency=ConcurrencyLimit(50),
        export_concurrency=ConcurrencyLimit(5),
        export_deadline=Deadline(5),
        db=db,
        global_rate="3/minute",
    )

    async def scenario() -> tuple[httpx.Response, httpx.Response, httpx.Response, httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            in_flight = asyncio.create_task(client.post("/me/export", headers=ADA))
            await db.export_started.wait()
            # Load is 1/2 = 0.5: anonymous traffic is shed, /healthz is exempt.
            shed = await client.get("/catalog")
            health = await client.get("/healthz")
            db.export_release.set()
            export_res = await in_flight
            # Only export + healthz + this catalog request (3 total) were counted;
            # if the shed request had consumed quota, this would return 429.
            after = await client.get("/catalog")
            return shed, health, export_res, after

    shed, health, export_res, after = asyncio.run(scenario())
    assert shed.status_code == 503
    assert health.status_code == 200
    assert export_res.status_code == 200
    assert after.status_code == 200


def test_multi_tenant_cache_isolates_tenants_and_invalidates_at_resource_and_tenant_scope() -> None:
    module = load("multi_tenant_cache")
    db = module.SaaSStore()
    clock = FrozenClock()
    cache = Cache(clock=clock, release="v1")

    with TestClient(module.create_app(cache, db)) as client:
        assert client.get("/tenants/acme/settings").json()["timezone"] == "America/Los_Angeles"
        assert client.get("/tenants/acme/settings").json()["timezone"] == "America/Los_Angeles"
        assert client.get("/tenants/globex/settings").json()["timezone"] == "Europe/London"
        assert client.get("/tenants/acme/dashboard").json()["version"] == 1
        assert db.queries == [
            ("settings", "acme"),
            ("settings", "globex"),
            ("dashboard", "acme:7d"),
        ]
        db.queries.clear()

        # Updating acme settings invalidates only acme's settings, not acme's dashboard or globex.
        updated = client.put(
            "/tenants/acme/settings",
            json={"timezone": "America/New_York", "locale": "en-US"},
        )
        assert updated.status_code == 200
        assert client.get("/tenants/acme/settings").json()["timezone"] == "America/New_York"
        assert client.get("/tenants/acme/dashboard").json()["version"] == 1
        assert client.get("/tenants/globex/settings").json()["timezone"] == "Europe/London"
        assert db.queries == [("settings", "acme")]
        db.queries.clear()

        # Resetting acme invalidates both settings and dashboard for acme, leaving globex intact.
        assert client.post("/tenants/acme/reset").status_code == 200
        assert client.get("/tenants/acme/settings").json()["timezone"] == "America/New_York"
        assert client.get("/tenants/acme/dashboard").json()["version"] == 2
        assert client.get("/tenants/globex/settings").json()["timezone"] == "Europe/London"
        assert db.queries == [("settings", "acme"), ("dashboard", "acme:7d")]


def test_multi_tenant_cache_refreshes_in_background_and_persists_plans() -> None:
    module = load("multi_tenant_cache")
    db = module.SaaSStore()
    shared = MemoryStore()
    clock = FrozenClock()
    v1_cache = Cache(shared, clock=clock, release="v1")
    v2_cache = Cache(shared, clock=clock, release="v2")

    with (
        TestClient(module.create_app(v1_cache, db)) as v1,
        TestClient(module.create_app(v2_cache, db)) as v2,
    ):
        # Dashboard triggers proactive background refresh after 45s (while still fresh < 60s).
        assert v1.get("/tenants/acme/dashboard").json()["version"] == 1
        clock.advance(46)
        assert v1.get("/tenants/acme/dashboard").json()["version"] == 1
        settle(v1, v1_cache)
        assert v1.get("/tenants/acme/dashboard").json()["version"] == 2

        # Persistent plans survive a release rollout; release-scoped settings do not.
        assert v1.get("/plans/pro").json() == {"seats": 25, "retention_days": 90}
        assert v2.get("/plans/pro").json() == {"seats": 25, "retention_days": 90}
        assert db.queries.count(("plan", "pro")) == 1

        assert v1.get("/tenants/acme/settings").status_code == 200
        assert v2.get("/tenants/acme/settings").status_code == 200
        assert db.queries.count(("settings", "acme")) == 2
