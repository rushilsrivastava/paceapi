"""Integration tests for the fastapi-limiter, limits, cashews, and aiocache migration examples."""

from fastapi.testclient import TestClient

from paceapi import Cache
from paceapi.testing import FrozenClock
from tests.examples.test_cache_examples import settle
from tests.examples.test_examples import build, codes, load


def test_from_fastapi_limiter_enforces_subminute_rate_user_key_and_custom_handler() -> None:
    app, clock = build("from_fastapi_limiter")
    ada, bob = {"Authorization": "Bearer ada"}, {"Authorization": "Bearer bob"}
    with TestClient(app) as client:
        assert codes(client, "/ping", 2) == [200, 200]
        denied = client.get("/ping")
        assert denied.status_code == 429
        assert denied.json() == {"detail": "Too many requests", "retry_after": 5}
        clock.advance(5)
        assert client.get("/ping").status_code == 200

        assert client.get("/me").status_code == 401
        assert codes(client, "/me", 4, ada) == [200, 200, 200, 429]
        assert client.get("/me", headers=bob).json() == {"user": "bob"}


def test_from_limits_enforces_multi_rate_direct_hit_and_quota_peek() -> None:
    app, clock = build("from_limits")
    with TestClient(app) as client:
        # Atomic multi-rate route limit: 2/second and 4/minute.
        assert codes(client, "/search", 3) == [200, 200, 429]
        clock.advance(1)
        # The denied 3rd call above did not burn the 4/minute bucket.
        assert codes(client, "/search", 2) == [200, 200]
        clock.advance(1)
        over_minute = client.get("/search")
        assert over_minute.status_code == 429
        assert over_minute.headers["retry-after"] == "58"

        # Direct hit() with variable cost and cost=0 peek without consuming quota.
        assert client.post("/exports/ada", params={"items": -1}).status_code == 422
        assert client.get("/exports/ada/quota").json() == {"remaining": 10, "reset_after": 0}
        assert client.get("/exports/ada/quota").json() == {"remaining": 10, "reset_after": 0}
        assert client.post("/exports/ada", params={"items": 4}).json() == {
            "exported": 4,
            "remaining": 6,
        }
        assert client.get("/exports/ada/quota").json() == {"remaining": 6, "reset_after": 58}
        assert client.post("/exports/ada", params={"items": 4}).json() == {
            "exported": 4,
            "remaining": 2,
        }
        assert client.post("/exports/ada", params={"items": 3}).status_code == 429
        # Denied call did not consume the remaining 2 units.
        assert client.post("/exports/ada", params={"items": 2}).json() == {
            "exported": 2,
            "remaining": 0,
        }
        assert client.get("/exports/ada/quota").json() == {"remaining": 0, "reset_after": 58}
        assert client.get("/exports/bob/quota").json() == {"remaining": 10, "reset_after": 0}


def test_from_cashews_caches_invalidates_scope_and_refreshes_early() -> None:
    module = load("from_cashews")
    db = module.Catalog()
    clock = FrozenClock()
    cache = Cache(clock=clock)
    with TestClient(module.create_app(cache, db)) as client:
        first = client.get("/users/1/items", params={"page": 1}).json()
        assert [item["name"] for item in first] == ["Tea", "Cup"]
        assert client.get("/users/1/items", params={"page": 1}).json() == first
        assert db.reads == ["items:1:1"]

        # Adding an item invalidates every cached page for user 1 in O(1).
        created = client.post("/users/1/items", json={"id": 3, "name": "Pot"})
        assert created.status_code == 200
        refreshed = client.get("/users/1/items", params={"page": 1}).json()
        assert [item["name"] for item in refreshed] == ["Tea", "Cup", "Pot"]
        assert db.reads == ["items:1:1", "items:1:1"]

        # Early refresh triggers proactively after 420s while still within 600s TTL.
        assert client.get("/reports/summary").json() == {"version": 1}
        clock.advance(421)
        assert client.get("/reports/summary").json() == {"version": 1}
        settle(client, cache)
        assert client.get("/reports/summary").json() == {"version": 2}


def test_from_aiocache_preserves_decimal_models_and_invalidates_by_sku_or_namespace() -> None:
    module = load("from_aiocache")
    db = module.Inventory()
    with TestClient(module.create_app(Cache(clock=FrozenClock()), db)) as client:
        assert client.get("/products/tea-1").json() == {"sku": "tea-1", "price": "12.50"}
        assert client.get("/products/tea-1").json() == {"sku": "tea-1", "price": "12.50"}
        assert db.reads == ["tea-1"]

        assert client.put("/products/tea-1", params={"price": "14.00"}).status_code == 200
        assert client.get("/products/tea-1").json() == {"sku": "tea-1", "price": "14.00"}
        assert db.reads == ["tea-1", "tea-1"]

        assert client.post("/admin/clear").json() == {"cleared": True}
        assert client.get("/products/tea-1").json() == {"sku": "tea-1", "price": "14.00"}
        assert db.reads == ["tea-1", "tea-1", "tea-1"]
