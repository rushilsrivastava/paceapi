"""A cache that is turned off: nothing is read from its store, and nothing kept in it."""

import asyncio
from typing import TYPE_CHECKING, cast

import pytest
from pydantic import BaseModel

from paceapi import Cache, MemoryStore
from paceapi.observe import CacheErrorEvent, CacheEvent

if TYPE_CHECKING:
    from paceapi.stores.caching import CacheStore

pytestmark = pytest.mark.anyio


class Untouchable:
    """A store that fails the test if it is asked anything at all."""

    def __getattr__(self, name: str) -> object:
        async def touched(*args: object, **kwargs: object) -> object:
            msg = f"the store was asked to {name}"
            raise AssertionError(msg)

        return touched


class Watching:
    def __init__(self) -> None:
        self.told: list[str] = []
        self.errors: list[CacheErrorEvent] = []

    def on_cache(self, event: CacheEvent) -> None:
        self.told.append(event.outcome)

    def on_cache_error(self, event: CacheErrorEvent) -> None:
        self.errors.append(event)


class Counter:
    def __init__(self) -> None:
        self.calls = 0

    async def next(self) -> int:
        self.calls += 1
        return self.calls


def off(watching: Watching | None = None) -> Cache:
    observers = [] if watching is None else [watching]
    return Cache(cast("CacheStore", Untouchable()), ttl=60, enabled=False, observers=observers)


async def test_a_cache_that_is_off_makes_every_value_and_never_asks_its_store() -> None:
    watching = Watching()
    users = off(watching).namespace("user")
    counter = Counter()
    assert await users.get_or_set("count", counter.next) == 1
    assert await users.get_or_set("count", counter.next) == 2
    await users.set("name", "Ada")
    assert await users.get("name") is None
    assert await users.get("name", "nobody") == "nobody"
    await users.delete("name")
    assert watching.errors == []
    assert watching.told == ["skip"] * 6  # once for each thing it was asked


async def test_a_cache_that_is_off_invalidates_nothing_in_its_store() -> None:
    cache = off()
    users = cache.namespace("user")
    await users.invalidate("profile")
    await users.scope(1).invalidate()
    await users.invalidate()
    await cache.invalidate()
    assert await users.scope(1).purge() == 0
    assert await users.purge() == 0
    assert await cache.purge() == 0


async def test_functions_are_called_each_time_and_nothing_is_done_after_one_that_changes() -> None:
    users = off().namespace("user")
    counter = Counter()

    @users.cached("count", scope="user_id", stale=30, lock=True)
    async def count(user_id: int) -> int:
        return await counter.next()

    @users.cached("early", refresh_after=10)
    async def early() -> int:
        return await counter.next()

    @users.invalidates("count", scope="user_id")
    async def change(user_id: int) -> str:
        return "changed"

    assert [await count(1), await count(1), await early(), await early()] == [1, 2, 3, 4]
    assert await change(1) == "changed"


class Point(BaseModel):
    x: int


def fails() -> None:
    msg = "in the block"
    raise RuntimeError(msg)


async def test_what_comes_back_is_what_a_cache_that_is_on_gives_back() -> None:
    # Off in the tests and on in production, it must not hand out one type here and another there.
    async def pair() -> tuple[int, int]:
        return (1, 2)

    async def point() -> Point:
        return Point(x=1)

    for cache in (Cache(ttl=60), Cache(ttl=60, enabled=False)):
        things = cache.namespace("thing")
        assert await things.get_or_set("pair", pair) == [1, 2]  # as JSON keeps it
        assert await things.get_or_set("point", point, type=Point) == Point(x=1)


async def test_a_cache_can_be_turned_off_for_the_length_of_a_block() -> None:
    cache = Cache(ttl=60)
    things = cache.namespace("thing")
    counter = Counter()
    on: list[bool] = [cache.enabled]
    assert await things.get_or_set("count", counter.next) == 1
    with cache.disabled():
        on.append(cache.enabled)
        assert await things.get_or_set("count", counter.next) == 2
        with cache.disabled():
            assert await things.get_or_set("count", counter.next) == 3
        on.append(cache.enabled)  # the inner block put back what it found
    on.append(cache.enabled)
    # What was kept before is still there: nothing was read, kept or removed meanwhile.
    assert await things.get_or_set("count", counter.next) == 1
    with pytest.raises(RuntimeError, match="in the block"), cache.disabled():
        fails()
    on.append(cache.enabled)
    assert on == [True, False, False, True, True]


async def test_a_cache_can_be_turned_off_and_on_while_it_runs() -> None:
    store = MemoryStore()
    cache = Cache(store, ttl=60)
    things = cache.namespace("thing")
    await things.set("name", "Ada")
    cache.enabled = False
    assert await things.get("name") is None
    await things.set("name", "Grace")  # not kept
    await things.invalidate("name")  # and not done
    cache.enabled = True
    assert await things.get("name") == "Ada"
    with pytest.raises(TypeError, match="enabled must be True or False"):
        cache.enabled = "yes"  # type: ignore[assignment]  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(TypeError, match="enabled must be True or False"):
        Cache(enabled=1)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]


async def test_a_load_in_flight_when_the_cache_is_turned_off_is_not_kept() -> None:
    cache = Cache(ttl=60)
    things = cache.namespace("thing")
    may_finish = asyncio.Event()

    async def slow() -> int:
        await may_finish.wait()
        return 1

    loading = asyncio.create_task(things.get_or_set("slow", slow))
    await asyncio.sleep(0.01)
    cache.enabled = False
    may_finish.set()
    assert await loading == 1
    cache.enabled = True
    assert await things.get("slow") is None
