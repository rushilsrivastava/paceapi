"""A value that is running out, served while a new one is loaded behind it."""

import asyncio
import logging
from typing import TYPE_CHECKING, cast

import pytest

from paceapi import Cache
from paceapi.observe import CacheErrorEvent, CacheEvent
from paceapi.testing import FrozenClock

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.anyio


class Source:
    """Where a cached function gets its value: a number that goes up with each load."""

    def __init__(self) -> None:
        self.loads = 0
        self.go: asyncio.Event | None = None
        self.broken = False

    async def load(self) -> int:
        self.loads += 1
        number = self.loads
        if self.go is not None:
            await self.go.wait()
        if self.broken:
            msg = "the database is down"
            raise ConnectionError(msg)
        return number


class Listening:
    def __init__(self) -> None:
        self.outcomes: list[str] = []
        self.errors: list[CacheErrorEvent] = []

    def on_cache(self, event: CacheEvent) -> None:
        self.outcomes.append(event.outcome)

    def on_cache_error(self, event: CacheErrorEvent) -> None:
        self.errors.append(event)


async def test_a_value_past_its_time_is_served_while_a_new_one_is_loaded_behind_it() -> None:
    clock, source, listening = FrozenClock(), Source(), Listening()
    cache = Cache(clock=clock, observers=[listening])
    users = cache.namespace("user", ttl=60)

    @users.cached("count", scope="user_id", stale=30)
    async def count(user_id: int) -> int:
        return await source.load()

    assert await count(1) == 1
    clock.advance(59.9)
    assert await count(1) == 1
    await cache.drain()
    assert source.loads == 1  # still in its time: nothing was loaded
    clock.advance(0.1)  # its time is up
    assert await count(1) == 1  # and it is served all the same
    await cache.drain()
    assert source.loads == 2  # while a new one was loaded behind it
    assert await count(1) == 2
    assert listening.outcomes == ["miss", "set", "hit", "stale", "set", "hit"]


async def test_past_the_time_it_may_be_served_stale_a_value_is_gone() -> None:
    clock, source = FrozenClock(), Source()
    cache = Cache(clock=clock)

    @cache.namespace("user", ttl=60).cached("count", stale=30)
    async def count() -> int:
        return await source.load()

    await count()
    clock.advance(89.9)
    assert await count() == 1  # stale, and the last moment it can be
    source.go = asyncio.Event()  # the load behind it never finishes in time
    clock.advance(0.1)
    waiting = asyncio.create_task(count())
    for _ in range(5):
        await asyncio.sleep(0)
    assert not waiting.done()  # nothing left to serve: this caller waits for the load
    source.go.set()
    assert await waiting == 2
    await cache.drain()


async def test_everyone_served_a_stale_value_shares_one_load_behind_it() -> None:
    clock, source = FrozenClock(), Source()
    cache = Cache(clock=clock)

    @cache.namespace("user", ttl=60).cached("count", stale=30)
    async def count() -> int:
        return await source.load()

    await count()
    clock.advance(70)
    source.go = asyncio.Event()
    assert await asyncio.gather(*(count() for _ in range(10))) == [1] * 10
    assert await count() == 1  # and while it is still loading
    source.go.set()
    await cache.drain()
    assert source.loads == 2
    assert await count() == 2


async def test_a_load_behind_that_fails_leaves_the_old_value_and_is_told(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock, source, listening = FrozenClock(), Source(), Listening()
    cache = Cache(clock=clock, observers=[listening])

    @cache.namespace("user", ttl=60).cached("count", scope="user_id", stale=30)
    async def count(user_id: int) -> int:
        return await source.load()

    await count(7)
    clock.advance(70)
    source.broken = True
    with caplog.at_level(logging.ERROR, logger="paceapi"):
        assert await count(7) == 1  # nobody who was served the old value hears of it
        await cache.drain()
        assert await count(7) == 1  # and the next one served sets off another try
        await cache.drain()
    told, again = listening.errors
    assert (told.namespace, told.entity, told.resource) == ("user", "7", "count")
    assert told.operation == again.operation == "refresh"
    assert isinstance(told.error, ConnectionError)
    assert len(caplog.records) == 1  # logged once, however often it fails in a minute
    assert "could not be loaded again behind the one that is running out" in caplog.text
    source.broken = False
    assert await count(7) == 1  # still the old one, and a try behind it that works
    await cache.drain()
    assert await count(7) == 4


async def test_what_was_loading_behind_when_its_place_was_invalidated_is_not_kept() -> None:
    clock, source = FrozenClock(), Source()
    cache = Cache(clock=clock)
    users = cache.namespace("user", ttl=60)

    @users.cached("count", scope="user_id", stale=30)
    async def count(user_id: int) -> int:
        return await source.load()

    await count(1)
    clock.advance(70)
    source.go = asyncio.Event()
    assert await count(1) == 1  # a load begins behind this
    await users.scope(1).invalidate()  # and what it is reading has changed
    after = asyncio.create_task(count(1))
    for _ in range(5):
        await asyncio.sleep(0)
    source.go.set()
    assert await after == 3  # a load of its own, begun after the change
    await cache.drain()
    assert await count(1) == 3  # and what the load behind made (2) was never served


async def test_a_value_is_loaded_again_behind_once_it_reaches_an_age() -> None:
    clock, source, listening = FrozenClock(), Source(), Listening()
    cache = Cache(clock=clock, observers=[listening])

    @cache.namespace("user", ttl=60).cached("count", refresh_after=45)
    async def count() -> int:
        return await source.load()

    await count()
    clock.advance(44.9)
    assert await count() == 1
    await cache.drain()
    assert source.loads == 1  # not that old yet
    clock.advance(0.1)
    assert await count() == 1  # old enough: served, and loaded again behind
    await cache.drain()
    assert source.loads == 2
    assert await count() == 2
    clock.advance(44.9)  # the new one has a whole life of its own
    assert await count() == 2
    await cache.drain()
    assert source.loads == 2
    assert listening.outcomes == ["miss", "set", "hit", "hit", "set", "hit", "hit"]


async def test_drain_waits_for_what_is_loading_behind() -> None:
    clock, source = FrozenClock(), Source()
    cache = Cache(clock=clock)

    @cache.namespace("user", ttl=60).cached("count", stale=30)
    async def count() -> int:
        return await source.load()

    await cache.drain()  # nothing to wait for
    await count()
    clock.advance(70)
    source.go = asyncio.Event()
    await count()
    draining = asyncio.create_task(cache.drain())
    for _ in range(5):
        await asyncio.sleep(0)
    assert not draining.done()
    source.go.set()
    await draining
    assert source.loads == 2


@pytest.mark.parametrize(
    ("options", "error", "message"),
    [
        ({"stale": 0}, ValueError, "stale must be more than zero and finite"),
        ({"stale": -1}, ValueError, "stale must be more than zero and finite"),
        ({"stale": "30"}, TypeError, "stale must be a number of seconds"),
        ({"refresh_after": 0}, ValueError, "refresh_after must be more than zero and finite"),
        ({"refresh_after": 60}, ValueError, "refresh_after must be less than the time to live"),
        ({"refresh_after": True}, TypeError, "refresh_after must be a number of seconds"),
    ],
)
def test_the_times_have_to_make_sense(
    options: dict[str, object], error: type[Exception], message: str
) -> None:
    users = Cache().namespace("user", ttl=60)
    decorate = cast("Callable[..., object]", users.cached)
    with pytest.raises(error, match=message):
        decorate("count", **options)
