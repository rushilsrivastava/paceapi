"""A cache given its store after it was made: at startup, and afresh in each test."""

import logging
import re
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from paceapi import Cache, MemoryStore
from paceapi.testing import FrozenClock
from tests.cache.test_invalidation import WithoutSweep
from tests.cache.test_lock import NoLocks

if TYPE_CHECKING:
    from paceapi.stores.caching import CacheStore

pytestmark = pytest.mark.anyio


async def test_a_cache_keeps_its_values_in_the_store_it_is_given_later() -> None:
    cache = Cache(ttl=60)
    users = cache.namespace("user")
    await users.set("profile", "from before")
    fresh = MemoryStore()
    cache.store = fresh
    assert await users.get("profile") is None  # nothing is kept there yet
    await users.set("profile", "Ada")
    # It is in that store the value is: another cache on it reads it.
    assert await Cache(fresh).namespace("user").get("profile") == "Ada"


def test_a_cache_says_which_store_it_keeps_its_values_in() -> None:
    given, later = MemoryStore(), MemoryStore()
    cache = Cache(given)
    assert cache.store is given
    cache.store = later
    assert cache.store is later
    assert isinstance(Cache().store, MemoryStore)  # the one it made for itself


async def test_a_function_cached_before_the_store_was_given_is_kept_in_it() -> None:
    cache = Cache(ttl=60)
    users = cache.namespace("user")
    calls: list[int] = []

    @users.cached("greeting", entity="user_id")
    async def greeting(user_id: int) -> str:
        calls.append(user_id)
        return f"Hello, {user_id}"

    assert await greeting(1) == "Hello, 1"
    at_startup = MemoryStore()
    cache.store = at_startup
    assert await greeting(1) == "Hello, 1"
    assert await greeting(1) == "Hello, 1"
    assert calls == [1, 1]  # once for each store, and then from the second
    cache.store = MemoryStore()  # as a test's fixture does, for a clean start
    assert await greeting(1) == "Hello, 1"
    assert calls == [1, 1, 1]
    cache.store = at_startup
    assert await greeting(1) == "Hello, 1"
    assert calls == [1, 1, 1]  # what was kept there is there still


def test_a_route_is_cached_in_the_store_its_app_is_given_at_startup() -> None:
    # The route is decorated when its module is imported. The store may need a client
    # that only a running app can make.
    cache = Cache(ttl=60)
    pages = cache.namespace("page")
    at_startup = MemoryStore()
    made: list[int] = []

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        cache.store = at_startup
        yield

    app = FastAPI(lifespan=lifespan)

    @app.get("/items/{item_id}")
    @pages.response("item")
    async def item(item_id: int) -> dict[str, int]:
        made.append(item_id)
        return {"item": item_id, "made": len(made)}

    with TestClient(app) as client:
        assert cache.store is at_startup
        assert client.get("/items/7").json() == {"item": 7, "made": 1}
        assert client.get("/items/7").json() == {"item": 7, "made": 1}
        cache.store = MemoryStore()
        assert client.get("/items/7").json() == {"item": 7, "made": 2}
        cache.store = at_startup
        assert client.get("/items/7").json() == {"item": 7, "made": 1}


NOT_A_STORE = "cannot keep a cache's values: it has no read, write, remove or replace."


@pytest.mark.parametrize(
    ("given", "says"),
    [
        (MemoryStore, "store must be an instance, not a class; write MemoryStore()."),
        (object(), f"object {NOT_A_STORE}"),
        (None, f"NoneType {NOT_A_STORE}"),
    ],
)
async def test_a_cache_refuses_to_be_given_what_is_not_a_store(given: object, says: str) -> None:
    cache = Cache(ttl=60)
    users = cache.namespace("user")
    before = cache.store
    await users.set("profile", "Ada")
    with pytest.raises(TypeError, match=re.escape(says)):
        cache.store = cast("CacheStore", given)
    assert cache.store is before
    assert await users.get("profile") == "Ada"  # and still reads from it


async def test_a_value_made_under_a_lock_is_not_left_with_a_store_that_has_none() -> None:
    # Checked when the function was decorated, against the store the cache had then.
    cache = Cache(ttl=60)
    reports = cache.namespace("report")

    @reports.cached("monthly", lock=True)
    async def monthly() -> int:
        return 1

    before = cache.store
    with pytest.raises(TypeError, match="NoLocks cannot hold a lock"):
        cache.store = cast("CacheStore", NoLocks())
    assert cache.store is before
    assert await monthly() == 1
    cache.store = MemoryStore()  # one that has locks is taken
    assert await monthly() == 1


class LocksNoted:
    """A cache store that notes the locks it is asked for."""

    def __init__(self) -> None:
        self._inner = inner = MemoryStore()
        self.read, self.write, self.remove = inner.read, inner.write, inner.remove
        self.replace, self.release = inner.replace, inner.release
        self.asked: list[str] = []

    async def acquire(self, name: str, *, ttl: float) -> str | None:
        self.asked.append(name)
        return await self._inner.acquire(name, ttl=ttl)


async def test_a_value_made_under_a_lock_takes_it_in_the_store_given_later() -> None:
    cache = Cache(ttl=60)
    reports = cache.namespace("report")

    @reports.cached("monthly", lock=True)
    async def monthly() -> int:
        return 1

    noted = LocksNoted()
    cache.store = cast("CacheStore", noted)
    assert await monthly() == 1
    assert len(noted.asked) == 1


async def test_a_cache_with_nothing_made_under_a_lock_takes_a_store_that_has_none() -> None:
    cache = Cache(ttl=60)
    users = cache.namespace("user")
    lockless = cast("CacheStore", NoLocks())
    cache.store = lockless
    await users.set("profile", "Ada")
    assert await Cache(lockless).namespace("user").get("profile") == "Ada"


async def test_a_lock_that_was_refused_is_not_held_against_the_store_given_later() -> None:
    # Only a lock the cache has agreed to take has to be there in the next store.
    cache = Cache(cast("CacheStore", NoLocks()), ttl=60)

    async def make() -> int:
        return 1

    with pytest.raises(TypeError, match="NoLocks cannot hold a lock"):
        await cache.namespace("report").get_or_set("monthly", make, lock=True)
    another = cast("CacheStore", NoLocks())
    cache.store = another
    assert cache.store is another


async def test_a_refresh_that_failed_is_not_held_against_the_store_given_later() -> None:
    # A value whose refresh failed is left alone for a while. A test that gives the cache
    # an empty store starts with nothing of the test before it, that included.
    clock = FrozenClock()
    cache = Cache(ttl=10, clock=clock)
    calls: list[str] = []

    @cache.namespace("report").cached("monthly", stale=100)
    async def monthly() -> int:
        calls.append("called")
        if len(calls) == 2:
            msg = "the database is down"
            raise ConnectionError(msg)
        return len(calls)

    assert await monthly() == 1
    clock.advance(20)
    assert await monthly() == 1  # served stale, and the load behind it fails
    await cache.drain()
    assert len(calls) == 2
    cache.store = MemoryStore()
    assert await monthly() == 3
    clock.advance(20)
    assert await monthly() == 3  # served stale, and loaded again behind
    await cache.drain()
    assert len(calls) == 4


async def test_a_store_given_later_that_removes_nothing_is_said_to_as_well(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A purge says once that its store cannot remove by prefix: once for each store.
    cache = Cache(WithoutSweep(), ttl=60)
    with caplog.at_level(logging.WARNING, logger="paceapi"):
        assert await cache.purge() == 0
        assert await cache.purge() == 0
        cache.store = WithoutSweep()
        assert await cache.purge() == 0
    assert [record.levelname for record in caplog.records] == ["WARNING", "WARNING"]


async def test_a_store_given_later_that_removes_no_other_release_is_said_to_as_well(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cache = Cache(WithoutSweep(), ttl=60, release="9c2e")
    with caplog.at_level(logging.WARNING, logger="paceapi"):
        assert await cache.purge_other_releases() == 0
        assert await cache.purge_other_releases() == 0
        cache.store = WithoutSweep()
        assert await cache.purge_other_releases() == 0
    assert [record.levelname for record in caplog.records] == ["WARNING", "WARNING"]
