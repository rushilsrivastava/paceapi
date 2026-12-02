"""The examples the cache's Learn pages show, each run as the page says it behaves."""

from fastapi.testclient import TestClient

from paceapi import Cache, MemoryStore
from paceapi.testing import FrozenClock
from tests.examples.test_examples import load


def settle(client: TestClient, cache: Cache) -> None:
    """Wait, on the loop the app runs on, for what the cache is making behind requests."""
    assert client.portal is not None
    client.portal.call(cache.drain)


def test_cache_invalidation_reaches_as_far_as_it_is_asked_to() -> None:
    module = load("cache_invalidation")
    db = module.Database()
    with TestClient(module.create_app(Cache(), db)) as client:

        def read_all() -> list[object]:
            return [
                client.get(f"/users/{user}/{what}").json()
                for user in (1, 2)
                for what in ("name", "orders")
            ]

        everything = ["name of 1", "orders of 1", "name of 2", "orders of 2"]
        assert read_all() == ["Ada", ["tea"], "Grace", ["cups"]]
        assert read_all() == ["Ada", ["tea"], "Grace", ["cups"]]
        assert db.reads == everything
        db.reads.clear()

        client.post("/users/1/orders", params={"item": "cups"})  # one resource of one user
        assert read_all() == ["Ada", ["tea", "cups"], "Grace", ["cups"]]
        assert db.reads == ["orders of 1"]
        db.reads.clear()

        client.post("/users/1/refresh")  # one user
        read_all()
        assert db.reads == ["name of 1", "orders of 1"]
        db.reads.clear()

        for everyone in ("/admin/users/refresh", "/admin/refresh"):  # the namespace; the cache
            client.post(everyone)
            read_all()
            assert db.reads == everything
            db.reads.clear()


def test_cache_invalidation_sets_what_is_known_and_removes_what_is_gone() -> None:
    module = load("cache_invalidation")
    db = module.Database()
    with TestClient(module.create_app(Cache(), db)) as client:
        assert client.get("/users/1/name").json() == "Ada"
        assert client.get("/users/1/orders").json() == ["tea"]
        db.reads.clear()
        assert client.put("/users/1/name", params={"name": "Countess"}).json() == "Countess"
        assert client.get("/users/1/name").json() == "Countess"
        assert db.reads == []  # kept in place of the old one, and not read again
        client.delete("/users/1/orders")
        assert client.get("/users/1/orders").json() == []
        assert db.reads == ["orders of 1"]
        # Three values were kept in all, one of them out of date, and all are removed.
        client.post("/users/1/refresh")
        assert client.post("/admin/purge").json() == {"removed": 2}


def test_cache_stale_answers_with_what_has_run_out_and_makes_the_next_behind() -> None:
    module = load("cache_stale")
    clock, warehouse = FrozenClock(), module.Warehouse()
    cache = Cache(clock=clock)
    with TestClient(module.create_app(cache, warehouse)) as client:
        assert client.get("/stock").json() == {"tea": 39, "counted": 1}
        clock.advance(61)  # its minute is up
        assert client.get("/stock").json() == {"tea": 39, "counted": 1}  # at once, as it was
        settle(client, cache)  # ...and the next was made behind that request
        assert client.get("/stock").json() == {"tea": 38, "counted": 2}
        clock.advance(61 + 300)  # run out for longer than it may be served
        assert client.get("/stock").json() == {"tea": 37, "counted": 3}  # waited for


def test_cache_stale_makes_a_value_in_steady_use_again_before_it_runs_out() -> None:
    module = load("cache_stale")
    clock, warehouse = FrozenClock(), module.Warehouse()
    cache = Cache(clock=clock)
    with TestClient(module.create_app(cache, warehouse)) as client:
        assert client.get("/prices").json() == {"tea": 5}
        clock.advance(599)
        assert client.get("/prices").json() == {"tea": 5}
        settle(client, cache)
        assert warehouse.asked == 1  # not yet ten minutes old
        clock.advance(2)
        assert client.get("/prices").json() == {"tea": 5}  # the old one, at once
        settle(client, cache)
        assert client.get("/prices").json() == {"tea": 6}  # and the new one after it


def test_cache_schema_reads_nothing_kept_under_another_number() -> None:
    module = load("cache_schema")
    store = MemoryStore()  # which stands in for the server both releases share
    old = module.create_app(Cache(store), in_cents=False)
    new = module.create_app(Cache(store))
    with TestClient(old) as before, TestClient(new) as after:
        assert before.get("/orders/7/total").json() == 20
        assert after.get("/orders/7/total").json() == 1999  # not the 20 that was kept
        assert after.get("/orders/7/total").json() == 1999
    assert module.LOADS == [7, 7]


# The tests from here on are shown on the "First steps" page of the documentation. They
# are written as a test for the cache_basics example would be in an app of your own.

basics = load("cache_basics")


# --8<-- [start:disabled]
def test_a_route_without_its_cache() -> None:
    with basics.cache.disabled(), TestClient(basics.app) as client:
        client.get("/users/1")
        client.get("/users/1")
    assert basics.LOADS[-2:] == [1, 1]  # loaded both times: nothing was kept


# --8<-- [end:disabled]


# --8<-- [start:clock]
def test_a_profile_is_loaded_again_when_its_time_is_up() -> None:
    clock = FrozenClock()
    app = basics.create_app(Cache(clock=clock))
    before = len(basics.LOADS)
    with TestClient(app) as client:
        client.get("/users/1")
        clock.advance(599)
        client.get("/users/1")
        assert len(basics.LOADS) == before + 1  # still kept, a second short of ten minutes

        clock.advance(1)
        client.get("/users/1")
        assert len(basics.LOADS) == before + 2


# --8<-- [end:clock]
