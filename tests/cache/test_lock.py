"""A value made once across processes: `lock=True`.

Two caches on one store stand in for two processes: each has a single-flight of its
own, and only the store's lock is between them.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import cast

import pytest

from paceapi import Cache, MemoryStore
from paceapi.observe import CacheErrorEvent, CacheEvent
from paceapi.stores.caching import CacheStore, Entry
from paceapi.testing import FrozenClock

pytestmark = pytest.mark.anyio

LOCK = "pace:c:{user:e=1}:profile:lock"


class Source:
    """What both processes load from: it counts the loads, and can be made to take a while."""

    def __init__(self, takes: float = 0.0) -> None:
        self.loads = 0
        self.takes = takes

    async def load(self) -> int:
        self.loads += 1
        number = self.loads
        await asyncio.sleep(self.takes)
        return number


def two_processes(store: CacheStore, lock_wait: float = 5.0) -> tuple[Cache, Cache]:
    return (
        Cache(store, ttl=60, lock_wait=lock_wait),
        Cache(store, ttl=60, lock_wait=lock_wait),
    )


async def test_two_processes_that_ask_together_make_the_value_once() -> None:
    one, other = two_processes(MemoryStore())
    source = Source(takes=0.05)
    got = await asyncio.gather(
        one.namespace("user").scope(1).get_or_set("profile", source.load, lock=True),
        other.namespace("user").scope(1).get_or_set("profile", source.load, lock=True),
    )
    assert list(got) == [1, 1]  # the one that waited was given what the other made
    assert source.loads == 1


async def test_without_the_lock_each_process_makes_it() -> None:
    one, other = two_processes(MemoryStore())
    source = Source(takes=0.05)
    got = await asyncio.gather(
        one.namespace("user").scope(1).get_or_set("profile", source.load, type=int),
        other.namespace("user").scope(1).get_or_set("profile", source.load, type=int),
    )
    assert sorted(got) == [1, 2]


async def test_a_cached_function_can_ask_for_the_lock() -> None:
    one, other = two_processes(MemoryStore())
    source = Source(takes=0.05)

    async def profile(user_id: int) -> int:
        return await source.load()

    here = one.namespace("user").cached("profile", scope="user_id", lock=True)(profile)
    there = other.namespace("user").cached("profile", scope="user_id", lock=True)(profile)
    assert list(await asyncio.gather(here(1), there(1), here(1), there(1))) == [1, 1, 1, 1]
    assert source.loads == 1


async def test_whoever_holds_the_lock_too_long_is_not_waited_for() -> None:
    one, other = two_processes(MemoryStore(), lock_wait=0.1)
    source = Source(takes=0.5)
    began = time.perf_counter()
    slow = asyncio.create_task(
        one.namespace("user").scope(1).get_or_set("profile", source.load, lock=True)
    )
    await asyncio.sleep(0.02)
    source.takes = 0.0
    assert await other.namespace("user").scope(1).get_or_set("profile", source.load, lock=True) == 2
    assert 0.08 < time.perf_counter() - began < 0.4  # after the wait, and before the slow one
    assert await slow == 1


async def test_a_lock_whose_holder_is_gone_lets_go_of_itself() -> None:
    store = MemoryStore()
    cache = Cache(store, ttl=60, lock_wait=0.05, lock_ttl=0.2)
    ada = cache.namespace("user").scope(1)
    source = Source()
    assert await store.acquire(LOCK, ttl=0.2) is not None  # taken by a process that then died
    assert await ada.get_or_set("profile", source.load, lock=True) == 1  # made after the wait
    await ada.invalidate()
    await asyncio.sleep(0.2)
    began = time.perf_counter()
    assert await ada.get_or_set("profile", source.load, lock=True) == 2
    assert time.perf_counter() - began < 0.04  # the lock was free, and nothing was waited for


async def test_a_waiter_stops_waiting_when_what_is_being_made_goes_out_of_date() -> None:
    # One process holds the lock and is making the value. Then the data changes. What
    # the holder brings is out of date, so the waiter must not sit out the wait for it,
    # and must never be given it.
    store = MemoryStore()
    one, other = two_processes(store, lock_wait=5.0)
    slow, quick = Source(takes=0.3), Source()
    holder = asyncio.create_task(
        one.namespace("user").scope(1).get_or_set("profile", slow.load, lock=True)
    )
    await asyncio.sleep(0.02)
    began = time.perf_counter()
    waiter = asyncio.create_task(
        other.namespace("user").scope(1).get_or_set("profile", quick.load, lock=True)
    )
    await asyncio.sleep(0.03)
    await other.namespace("user").scope(1).invalidate()
    assert await waiter == 1  # its own, made after the change
    assert time.perf_counter() - began < 0.25
    assert quick.loads == 1
    await holder
    assert await other.namespace("user").scope(1).get("profile") == 1  # and that is what is kept


async def test_a_waiter_is_not_given_what_it_cannot_read() -> None:
    # Something is kept under the name, but not as the type this caller asked for:
    # another shape, kept by other code. It waits out its wait and makes its own.
    store = MemoryStore()
    cache = Cache(store, ttl=60, lock_wait=0.05)
    ada = cache.namespace("user").scope(1)
    await ada.set("profile", "kept as text")
    assert await store.acquire(LOCK, ttl=30.0) is not None  # and someone else is making it
    source = Source()
    assert await ada.get_or_set("profile", source.load, type=int, lock=True) == 1
    assert await ada.get("profile", type=int) == 1


class Inside:
    """A memory store that lets a test act just as a lock is taken, or fail to take or free one."""

    def __init__(self) -> None:
        self.inner = MemoryStore()
        self.before_acquire: Callable[[], Awaitable[None]] | None = None
        self.broken: set[str] = set()

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        return await self.inner.read(key, tokens, now=now)

    async def write(  # noqa: PLR0913 - the protocol's own arguments
        self,
        key: str,
        value: bytes,
        *,
        tokens: Sequence[str],
        seen: Sequence[str] | None,
        ttl: float,
        now: float | None,
        renew: str | None = None,
    ) -> bool:
        return await self.inner.write(
            key, value, tokens=tokens, seen=seen, ttl=ttl, now=now, renew=renew
        )

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        await self.inner.remove(key, renew=renew)

    async def replace(self, token: str) -> None:
        await self.inner.replace(token)

    async def sweep(self, prefix: str) -> int:
        return await self.inner.sweep(prefix)

    async def acquire(self, name: str, *, ttl: float) -> str | None:
        if "acquire" in self.broken:
            msg = "the store cannot lock"
            raise ConnectionError(msg)
        if self.before_acquire is not None:
            await self.before_acquire()
        return await self.inner.acquire(name, ttl=ttl)

    async def release(self, name: str, held: str) -> None:
        if "release" in self.broken:
            msg = "the store cannot unlock"
            raise ConnectionError(msg)
        await self.inner.release(name, held)


async def test_a_value_made_between_the_miss_and_the_lock_is_not_made_again() -> None:
    store = Inside()
    cache, elsewhere = two_processes(store)
    source = Source()

    async def another_process_finishes() -> None:
        store.before_acquire = None
        await elsewhere.namespace("user").scope(1).get_or_set("profile", source.load)

    store.before_acquire = another_process_finishes
    assert await cache.namespace("user").scope(1).get_or_set("profile", source.load, lock=True) == 1
    assert source.loads == 1
    assert await store.inner.acquire(LOCK, ttl=1.0) is not None  # and the lock was let go


class Listening:
    def __init__(self) -> None:
        self.errors: list[CacheErrorEvent] = []

    def on_cache(self, event: CacheEvent) -> None: ...

    def on_cache_error(self, event: CacheErrorEvent) -> None:
        self.errors.append(event)


@pytest.mark.parametrize("broken", ["acquire", "release"])
async def test_a_lock_that_cannot_be_taken_or_let_go_is_never_the_callers_problem(
    broken: str,
) -> None:
    store, listening = Inside(), Listening()
    store.broken.add(broken)
    cache = Cache(store, ttl=60, observers=[listening])
    source = Source()
    assert await cache.namespace("user").scope(1).get_or_set("profile", source.load, lock=True) == 1
    assert await cache.namespace("user").scope(1).get("profile") == 1
    (told,) = listening.errors
    assert (told.namespace, told.entity, told.resource) == ("user", "1", "profile")
    assert told.operation == "lock"
    assert isinstance(told.error, ConnectionError)


class NoLocks:
    """A cache store that has no locks to give."""

    def __init__(self) -> None:
        inner = MemoryStore()
        self.read, self.write, self.remove = inner.read, inner.write, inner.remove
        self.replace, self.sweep = inner.replace, inner.sweep


async def test_asking_for_a_lock_from_a_store_that_has_none_is_refused() -> None:
    users = Cache(cast("CacheStore", NoLocks()), ttl=60).namespace("user")
    source = Source()
    with pytest.raises(TypeError, match="NoLocks cannot hold a lock"):
        await users.get_or_set("profile", source.load, lock=True)
    with pytest.raises(TypeError, match="NoLocks cannot hold a lock"):
        users.cached("profile", lock=True)
    assert await users.get_or_set("profile", source.load) == 1  # and without one, all is well


async def test_a_holder_that_is_cancelled_lets_the_lock_go() -> None:
    store = MemoryStore()
    cache = Cache(store, ttl=60)
    source = Source(takes=5.0)
    asking = asyncio.create_task(
        cache.namespace("user").scope(1).get_or_set("profile", source.load, lock=True)
    )
    await asyncio.sleep(0.02)
    assert await store.acquire(LOCK, ttl=1.0) is None  # held
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking
    await cache.drain()
    assert await store.acquire(LOCK, ttl=1.0) is not None


async def test_one_process_replaces_a_value_that_is_running_out_and_the_other_leaves_it() -> None:
    store, clock = MemoryStore(), FrozenClock()
    one = Cache(store, clock=clock, ttl=60)
    other = Cache(store, clock=clock, ttl=60)
    source = Source()

    async def count() -> int:
        return await source.load()

    here = one.namespace("user").cached("count", stale=30, lock=True)(count)
    there = other.namespace("user").cached("count", stale=30, lock=True)(count)
    assert await here() == 1
    clock.advance(70)
    source.takes = 0.05
    assert list(await asyncio.gather(here(), there())) == [1, 1]  # both served the old one
    await one.drain()
    await other.drain()
    assert source.loads == 2  # and one of them made the new one
    assert await there() == 2


@pytest.mark.parametrize("option", ["lock_ttl", "lock_wait"])
def test_a_locks_times_are_more_than_nothing(option: str) -> None:
    make = cast("Callable[..., Cache]", Cache)
    with pytest.raises(ValueError, match=f"{option} must be more than zero and finite"):
        make(**{option: 0})
    with pytest.raises(TypeError, match=f"{option} must be a number of seconds"):
        make(**{option: "5"})


def test_whether_to_lock_is_yes_or_no() -> None:
    users = Cache(ttl=60).namespace("user")
    with pytest.raises(TypeError, match="lock must be True or False"):
        users.cached("profile", lock="yes")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
