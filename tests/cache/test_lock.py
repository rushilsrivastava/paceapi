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


class Inside:
    """A memory store that lets a test act at each step of taking a lock and letting it go.

    `at` holds what to do first at a step: `read`; `acquire`, before the lock is asked
    for; `acquired`, when the store has answered and the answer is on its way back;
    and `release`. `dead` stands for a process that is gone: it never lets go.
    """

    def __init__(self) -> None:
        self.inner = MemoryStore()
        self.at: dict[str, Callable[[], Awaitable[None]]] = {}
        self.asked: list[tuple[str, float]] = []
        self.reads = 0
        self.dead = False

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        self.reads += 1
        await self._at("read")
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
        self.asked.append((name, ttl))
        await self._at("acquire")
        held = await self.inner.acquire(name, ttl=ttl)
        await self._at("acquired")
        return held

    async def release(self, name: str, held: str) -> None:
        await self._at("release")
        if not self.dead:
            await self.inner.release(name, held)

    async def free(self) -> bool:
        """Whether nobody holds the lock that was last asked for."""
        name, _ = self.asked[-1]
        return await self.inner.acquire(name, ttl=1.0) is not None

    async def _at(self, step: str) -> None:
        if step in self.at:
            await self.at[step]()


async def cannot() -> None:
    msg = "the store cannot lock"
    raise ConnectionError(msg)


async def never() -> None:
    await asyncio.sleep(3600)


async def gone() -> int:
    msg = "gone"
    raise RuntimeError(msg)


async def dies_holding_the_lock(
    store: Inside, asks: Callable[[Callable[[], Awaitable[int]]], Awaitable[object]]
) -> None:
    """A process takes the lock for a value, and is gone before it has made it or let go."""
    store.dead = True
    with pytest.raises(RuntimeError, match="gone"):
        await asks(gone)
    store.dead = False


class Listening:
    def __init__(self) -> None:
        self.told: list[str] = []
        self.errors: list[CacheErrorEvent] = []

    def on_cache(self, event: CacheEvent) -> None:
        self.told.append(event.outcome)

    def on_cache_error(self, event: CacheErrorEvent) -> None:
        self.errors.append(event)


async def test_two_processes_that_ask_together_make_the_value_once() -> None:
    one, other = two_processes(MemoryStore())
    source = Source(takes=0.05)
    got = await asyncio.gather(
        one.namespace("user").entity(1).get_or_set("profile", source.load, lock=True),
        other.namespace("user").entity(1).get_or_set("profile", source.load, lock=True),
    )
    assert list(got) == [1, 1]  # the one that waited was given what the other made
    assert source.loads == 1


async def test_without_the_lock_each_process_makes_it() -> None:
    one, other = two_processes(MemoryStore())
    source = Source(takes=0.05)
    got = await asyncio.gather(
        one.namespace("user").entity(1).get_or_set("profile", source.load, type=int),
        other.namespace("user").entity(1).get_or_set("profile", source.load, type=int),
    )
    assert sorted(got) == [1, 2]


async def test_a_cached_function_can_ask_for_the_lock() -> None:
    one, other = two_processes(MemoryStore())
    source = Source(takes=0.05)

    async def profile(user_id: int) -> int:
        return await source.load()

    here = one.namespace("user").cached("profile", entity="user_id", lock=True)(profile)
    there = other.namespace("user").cached("profile", entity="user_id", lock=True)(profile)
    assert list(await asyncio.gather(here(1), there(1), here(1), there(1))) == [1, 1, 1, 1]
    assert source.loads == 1


async def test_whoever_holds_the_lock_too_long_is_not_waited_for() -> None:
    one, other = two_processes(MemoryStore(), lock_wait=0.1)
    source = Source(takes=1.0)
    began = time.perf_counter()
    slow = asyncio.create_task(
        one.namespace("user").entity(1).get_or_set("profile", source.load, lock=True)
    )
    await asyncio.sleep(0.02)
    source.takes = 0.0
    assert (
        await other.namespace("user").entity(1).get_or_set("profile", source.load, lock=True) == 2
    )
    assert 0.08 < time.perf_counter() - began < 0.8  # after the wait, and before the slow one
    assert await slow == 1


async def test_whoever_waited_for_a_value_is_told_as_waiting() -> None:
    store = MemoryStore()
    here, there = Listening(), Listening()
    one = Cache(store, ttl=60, observers=[here])
    other = Cache(store, ttl=60, observers=[there])
    source = Source(takes=0.1)
    making = asyncio.create_task(
        one.namespace("user").entity(1).get_or_set("profile", source.load, lock=True)
    )
    await asyncio.sleep(0.02)
    assert (
        await other.namespace("user").entity(1).get_or_set("profile", source.load, lock=True) == 1
    )
    await making
    assert here.told == ["miss", "set"]
    assert there.told == ["miss", "wait"]  # once, however many times it looked


async def test_a_waiter_rests_between_its_looks() -> None:
    store = Inside()
    one, other = two_processes(store)
    source = Source(takes=0.3)
    got = await asyncio.gather(
        one.namespace("user").entity(1).get_or_set("profile", source.load, lock=True),
        other.namespace("user").entity(1).get_or_set("profile", source.load, lock=True),
    )
    assert list(got) == [1, 1]
    # A look each to begin with, the holder's second, and the waiter's few: further and
    # further apart, so about six in the time. One every fiftieth of a second would be 15.
    assert store.reads < 14
    assert len(store.asked) < 14  # and it asked for the lock as often as it looked, and no more


async def test_when_whoever_held_the_lock_fails_the_next_in_line_makes_the_value() -> None:
    # The holder lets go without leaving a value. Whoever waited must notice the lock
    # is free, and not sit out the whole wait for a value nobody is making.
    one, other = two_processes(MemoryStore(), lock_wait=30.0)

    async def fails() -> int:
        await asyncio.sleep(0.1)
        return await gone()

    failing = asyncio.create_task(
        one.namespace("user").entity(1).get_or_set("profile", fails, lock=True)
    )
    await asyncio.sleep(0.02)
    source = Source()
    began = time.perf_counter()
    assert (
        await other.namespace("user").entity(1).get_or_set("profile", source.load, lock=True) == 1
    )
    assert time.perf_counter() - began < 5.0
    with pytest.raises(RuntimeError, match="gone"):
        await failing


async def test_a_lock_whose_holder_is_gone_lets_go_of_itself() -> None:
    store, clock = Inside(), FrozenClock()
    hurried = Cache(store, clock=clock, ttl=60, lock_wait=0.1, lock_ttl=0.5)
    patient = Cache(store, clock=clock, ttl=60, lock_wait=30.0, lock_ttl=0.5)
    ada = hurried.namespace("user").entity(1)
    await dies_holding_the_lock(store, lambda make: ada.get_or_set("profile", make, lock=True))
    source = Source()
    began = time.perf_counter()
    assert await ada.get_or_set("profile", source.load, lock=True) == 1
    assert time.perf_counter() - began > 0.08  # the lock was held: made after the wait
    clock.advance(61)  # the value has run out, and nothing has been invalidated
    await asyncio.sleep(0.6)
    began = time.perf_counter()
    again = patient.namespace("user").entity(1)
    assert await again.get_or_set("profile", source.load, lock=True) == 2
    assert time.perf_counter() - began < 5.0  # the lock was free, and nothing was waited for


async def test_a_waiter_stops_waiting_when_what_is_being_made_goes_out_of_date() -> None:
    # One process holds the lock and is making the value. Then the data changes. What
    # the holder brings is out of date, so the waiter must not sit out the wait for it,
    # and must never be given it.
    store = MemoryStore()
    one, other = two_processes(store, lock_wait=30.0)
    slow, quick = Source(takes=1.0), Source()
    holder = asyncio.create_task(
        one.namespace("user").entity(1).get_or_set("profile", slow.load, lock=True)
    )
    await asyncio.sleep(0.02)
    began = time.perf_counter()
    waiter = asyncio.create_task(
        other.namespace("user").entity(1).get_or_set("profile", quick.load, lock=True)
    )
    await asyncio.sleep(0.03)
    await other.namespace("user").entity(1).invalidate()
    assert await waiter == 1  # its own, made after the change
    assert time.perf_counter() - began < 0.7  # and the holder is still at it
    assert quick.loads == 1
    await holder
    assert await other.namespace("user").entity(1).get("profile") == 1  # and that is what is kept


async def test_whoever_asks_after_a_change_does_not_wait_for_what_was_being_made_before_it() -> (
    None
):
    # The lock that is held is for a value that is out of date already. Someone who
    # asks now takes a lock of their own, and others who ask now wait for that one.
    store = MemoryStore()
    one, other = two_processes(store, lock_wait=30.0)
    slow, quick = Source(takes=1.0), Source(takes=0.05)
    holder = asyncio.create_task(
        one.namespace("user").entity(1).get_or_set("profile", slow.load, lock=True)
    )
    await asyncio.sleep(0.02)
    await other.namespace("user").entity(1).invalidate()
    began = time.perf_counter()
    got = await asyncio.gather(
        other.namespace("user").entity(1).get_or_set("profile", quick.load, lock=True),
        Cache(store, ttl=60)
        .namespace("user")
        .entity(1)
        .get_or_set("profile", quick.load, lock=True),
    )
    assert list(got) == [1, 1]
    assert time.perf_counter() - began < 0.7
    assert quick.loads == 1  # made once between the two that asked after the change
    await holder


async def test_a_waiter_is_not_given_what_it_cannot_read() -> None:
    # Something is kept under the name, but not as the type this caller asked for:
    # another shape, kept by other code. It waits out its wait and makes its own.
    store = Inside()
    cache = Cache(store, ttl=60, lock_wait=0.05)
    ada = cache.namespace("user").entity(1)
    await ada.set("profile", "kept as text")
    await dies_holding_the_lock(
        store, lambda make: ada.get_or_set("profile", make, type=int, lock=True)
    )
    source = Source()
    assert await ada.get_or_set("profile", source.load, type=int, lock=True) == 1
    assert await ada.get("profile", type=int) == 1


async def test_a_waiter_whose_store_stops_answering_makes_the_value_for_itself() -> None:
    store = Inside()
    cache = Cache(store, ttl=60, lock_wait=30.0)
    ada = cache.namespace("user").entity(1)
    await dies_holding_the_lock(store, lambda make: ada.get_or_set("profile", make, lock=True))
    source = Source()
    began = time.perf_counter()
    asking = asyncio.create_task(ada.get_or_set("profile", source.load, lock=True))
    await asyncio.sleep(0.005)  # it has looked, found the lock held, and is resting
    store.at["read"] = cannot
    assert await asking == 1
    assert (
        time.perf_counter() - began < 5.0
    )  # with nothing to look at, there is nothing to wait for
    del store.at["read"]
    assert (
        await ada.get("profile") is None
    )  # and it was not kept: there was nothing to keep it under


async def test_whoever_gets_the_lock_is_not_given_what_it_cannot_read_either() -> None:
    cache = Cache(MemoryStore(), ttl=60)
    ada = cache.namespace("user").entity(1)
    await ada.set("profile", "kept as text")
    source = Source()
    assert await ada.get_or_set("profile", source.load, type=int, lock=True) == 1
    assert await ada.get("profile", type=int) == 1


async def test_a_value_made_between_the_miss_and_the_lock_is_not_made_again() -> None:
    store = Inside()
    cache, elsewhere = two_processes(store)
    source = Source()

    async def another_process_finishes() -> None:
        del store.at["acquire"]
        await elsewhere.namespace("user").entity(1).get_or_set("profile", source.load)

    store.at["acquire"] = another_process_finishes
    assert (
        await cache.namespace("user").entity(1).get_or_set("profile", source.load, lock=True) == 1
    )
    assert source.loads == 1
    assert await store.free()  # and the lock was let go


async def test_the_lock_is_held_for_as_long_as_the_cache_says() -> None:
    store = Inside()
    cache = Cache(store, ttl=60, lock_ttl=7.0)
    source = Source()
    await cache.namespace("user").entity(1).get_or_set("profile", source.load, lock=True)
    ((name, ttl),) = store.asked
    assert ttl == 7.0  # handed over as it was given
    assert name.startswith("pace:l:{user:e=1}:profile:")


@pytest.mark.parametrize("broken", ["acquire", "release"])
async def test_a_lock_that_cannot_be_taken_or_let_go_is_never_the_callers_problem(
    broken: str, caplog: pytest.LogCaptureFixture
) -> None:
    store, listening = Inside(), Listening()
    store.at[broken] = cannot
    cache = Cache(store, ttl=60, lock_wait=30.0, observers=[listening])
    source = Source()
    began = time.perf_counter()
    assert (
        await cache.namespace("user").entity(1).get_or_set("profile", source.load, lock=True) == 1
    )
    assert time.perf_counter() - began < 5.0  # a lock that could not be asked for is not waited for
    assert await cache.namespace("user").entity(1).get("profile") == 1
    (told,) = listening.errors
    assert (told.namespace, told.entity, told.resource) == ("user", "1", "profile")
    assert (told.operation, told.source) == ("lock", "store")
    assert isinstance(told.error, ConnectionError)
    assert [record.levelname for record in caplog.records] == ["WARNING"]


@pytest.mark.parametrize("slow", ["acquire", "release"])
async def test_a_store_that_does_not_answer_about_a_lock_is_given_only_so_long(slow: str) -> None:
    store, listening = Inside(), Listening()
    store.at[slow] = never
    cache = Cache(store, ttl=60, store_timeout=0.05, observers=[listening])
    source = Source()
    asking = cache.namespace("user").entity(1).get_or_set("profile", source.load, lock=True)
    assert await asyncio.wait_for(asking, 5) == 1
    (told,) = listening.errors
    assert told.operation == "lock"
    assert isinstance(told.error, TimeoutError)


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
    store = Inside()
    cache = Cache(store, ttl=60)
    source = Source(takes=5.0)
    asking = asyncio.create_task(
        cache.namespace("user").entity(1).get_or_set("profile", source.load, lock=True)
    )
    await asyncio.sleep(0.02)
    assert not await store.free()  # held
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking
    await cache.drain()
    assert await store.free()


async def test_a_holder_cancelled_while_it_lets_go_still_lets_go() -> None:
    store = Inside()
    cache = Cache(store, ttl=60)
    letting_go, may_go = asyncio.Event(), asyncio.Event()

    async def held_up() -> None:
        letting_go.set()
        await may_go.wait()

    store.at["release"] = held_up
    source = Source()
    asking = asyncio.create_task(
        cache.namespace("user").entity(1).get_or_set("profile", source.load, lock=True)
    )
    await asyncio.wait_for(letting_go.wait(), 5)
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking
    may_go.set()
    await cache.drain()
    assert await store.free()


async def test_a_caller_cancelled_while_the_lock_is_on_its_way_does_not_leave_it_held() -> None:
    # The store has taken the lock and its answer has not arrived. Nobody is left to
    # make the value under it, so it must be let go: it would otherwise stand in the
    # way of everyone else until its time ran out.
    store = Inside()
    cache = Cache(store, ttl=60)
    answered, may_arrive = asyncio.Event(), asyncio.Event()

    async def on_the_wire() -> None:
        answered.set()
        await may_arrive.wait()

    store.at["acquired"] = on_the_wire
    source = Source()
    asking = asyncio.create_task(
        cache.namespace("user").entity(1).get_or_set("profile", source.load, lock=True)
    )
    await asyncio.wait_for(answered.wait(), 5)
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking
    may_arrive.set()
    await cache.drain()
    assert source.loads == 0
    assert await store.free()


async def test_a_caller_cancelled_as_the_lock_arrives_does_not_leave_it_held() -> None:
    store = Inside()
    cache = Cache(store, ttl=60)
    source = Source()
    asking = asyncio.create_task(
        cache.namespace("user").entity(1).get_or_set("profile", source.load, lock=True)
    )

    async def cancelled_now() -> None:
        asking.cancel()

    store.at["acquired"] = cancelled_now
    with pytest.raises(asyncio.CancelledError):
        await asking
    await cache.drain()
    assert source.loads == 0
    assert await store.free()


async def test_a_caller_is_not_left_waiting_when_asking_for_the_lock_is_cut_short() -> None:
    # The store is asked behind the caller. If that is cancelled, as by a server that
    # cancels every task it finds on its way down, the caller must still get an answer.
    store = Inside()

    async def cut_short() -> None:
        asking_the_store = asyncio.current_task()
        assert asking_the_store is not None
        asking_the_store.cancel()
        await asyncio.sleep(0)

    store.at["acquire"] = cut_short
    cache = Cache(store, ttl=60)
    source = Source()
    asking = cache.namespace("user").entity(1).get_or_set("profile", source.load, lock=True)
    assert await asyncio.wait_for(asking, 5) == 1  # made without the lock
    await cache.drain()


def stale_in_two_processes(
    store: CacheStore, source: Source
) -> tuple[FrozenClock, Cache, Callable[[], Awaitable[int]], Cache, Callable[[], Awaitable[int]]]:
    clock = FrozenClock()
    one, other = Cache(store, clock=clock, ttl=60), Cache(store, clock=clock, ttl=60)

    async def count() -> int:
        return await source.load()

    here = one.namespace("user").cached("count", stale=30, lock=True)(count)
    there = other.namespace("user").cached("count", stale=30, lock=True)(count)
    return clock, one, here, other, there


async def test_one_process_replaces_a_value_that_is_running_out_and_the_other_leaves_it() -> None:
    store, source = Inside(), Source()
    clock, one, here, other, there = stale_in_two_processes(store, source)
    assert await here() == 1
    clock.advance(70)
    source.takes = 0.05
    assert list(await asyncio.gather(here(), there())) == [1, 1]  # both served the old one
    await one.drain()
    await other.drain()
    assert source.loads == 2  # and one of them made the new one
    assert await there() == 2
    assert await store.free()  # under a lock it has let go


async def test_a_process_that_left_a_value_to_another_does_not_ask_again_at_once() -> None:
    # Every call served the old value would otherwise ask the store for the lock.
    store, source = Inside(), Source()
    clock, one, here, other, there = stale_in_two_processes(store, source)
    assert await here() == 1
    clock.advance(70)
    source.takes = 0.5
    assert await there() == 1  # the other process is making the new one, and holds the lock
    await asyncio.sleep(0.02)
    for _ in range(20):
        assert await here() == 1
        await one.drain()
    assert len(store.asked) == 3  # for the first value; the other process; and this one, once
    await other.drain()
    assert await here() == 2


async def test_a_value_replaced_between_the_look_and_the_lock_is_not_made_again() -> None:
    store, source = Inside(), Source()
    clock, one, here, other, there = stale_in_two_processes(store, source)
    assert await here() == 1
    clock.advance(70)

    async def another_process_replaces_it() -> None:
        del store.at["acquire"]
        assert await there() == 1
        await other.drain()

    store.at["acquire"] = another_process_replaces_it
    assert await here() == 1
    await one.drain()
    assert source.loads == 2  # the first, and the other process's: this one made nothing
    assert await here() == 2
    assert await store.free()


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
        users.cached("profile", lock="yes")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
