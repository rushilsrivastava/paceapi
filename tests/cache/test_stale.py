"""A value that is running out, served while a new one is loaded behind it."""

import asyncio
import logging
import subprocess
import sys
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

    @users.cached("count", entity="user_id", stale=30)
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


async def test_a_load_behind_that_fails_for_many_callers_at_once_is_told_once() -> None:
    clock, source, listening = FrozenClock(), Source(), Listening()
    cache = Cache(clock=clock, observers=[listening])

    @cache.namespace("user", ttl=60).cached("count", stale=30)
    async def count() -> int:
        return await source.load()

    await count()
    clock.advance(70)
    source.go, source.broken = asyncio.Event(), True
    assert await asyncio.gather(*(count() for _ in range(10))) == [1] * 10
    source.go.set()
    await cache.drain()
    assert len(listening.errors) == 1  # one load behind them all, and so one failure


async def test_a_value_made_behind_that_cannot_be_written_is_the_serializers_failure() -> None:
    clock, listening = FrozenClock(), Listening()
    cache = Cache(clock=clock, observers=[listening])
    made: list[object] = [1, "not a number"]

    @cache.namespace("user", ttl=60).cached("count", stale=30)
    async def count() -> int:
        return cast("int", made.pop(0))

    assert await count() == 1
    clock.advance(70)
    assert await count() == 1  # the one running out: nobody waits for the next
    await cache.drain()
    # The function gave something back. What would not write it is what failed.
    (told,) = listening.errors
    assert (told.operation, told.source) == ("refresh", "serializer")
    assert isinstance(told.error, TypeError)
    assert await count() == 1


async def test_a_load_behind_that_joins_a_callers_load_is_told_whose_failure_it_was() -> None:
    clock, listening = FrozenClock(), Listening()
    cache = Cache(clock=clock, observers=[listening])
    made: list[object] = [1, "not a number"]
    calls = 0

    @cache.namespace("user", ttl=60).cached("count", stale=30)
    async def count() -> int:
        nonlocal calls
        calls += 1
        return cast("int", made.pop(0))

    assert await count() == 1
    clock.advance(70)
    assert await count() == 1  # the one running out: a load is begun behind, and has yet to start
    clock.advance(30)  # and by then the old value is gone
    with pytest.raises(TypeError):
        await count()  # nothing to serve: this caller's load is the one the load behind joins
    await cache.drain()
    assert calls == 2  # one load between them
    # The load was the caller's, and the serializer's error was noted there.
    (told,) = listening.errors
    assert (told.operation, told.source) == ("refresh", "serializer")
    assert isinstance(told.error, TypeError)


async def test_a_load_behind_that_fails_leaves_the_old_value_and_is_told(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    moment = 1000.0
    monkeypatch.setattr("paceapi.cache._backend.monotonic", lambda: moment)
    clock, source, listening = FrozenClock(), Source(), Listening()
    cache = Cache(clock=clock, observers=[listening])

    @cache.namespace("user", ttl=60).cached("count", entity="user_id", stale=30)
    async def count(user_id: int) -> int:
        return await source.load()

    await count(7)
    clock.advance(70)
    source.broken = True
    with caplog.at_level(logging.INFO, logger="paceapi"):
        assert await count(7) == 1  # nobody who was served the old value hears of it
        await cache.drain()
        assert source.loads == 2
        for _ in range(10):  # and the function that has just failed is left alone a while
            assert await count(7) == 1
        await cache.drain()
        assert source.loads == 2
        moment += 4.9
        assert await count(7) == 1
        await cache.drain()
        assert source.loads == 2
        moment += 0.1  # five seconds on, it is tried again
        assert await count(7) == 1
        await cache.drain()
        assert source.loads == 3
    told, again = listening.errors
    assert (told.namespace, told.entity, told.resource) == ("user", "7", "count")
    assert told.operation == again.operation == "refresh"
    assert told.source == again.source == "function"
    assert isinstance(told.error, ConnectionError)
    assert len(caplog.records) == 1  # logged once, however often it fails in a minute
    assert caplog.records[0].levelname == "WARNING"  # the old value was served: nothing failed
    assert "(namespace 'user', entity '7', resource 'count') could not be loaded again" in (
        caplog.text
    )
    source.broken = False
    moment += 5
    assert await count(7) == 1  # still the old one, and a try behind it that works
    await cache.drain()
    assert await count(7) == 4
    source.broken = True  # and long after a failure, the next one is tried all the same
    clock.advance(70)
    assert await count(7) == 4
    await cache.drain()
    assert source.loads == 5


async def test_only_so_many_failed_loads_are_remembered(monkeypatch: pytest.MonkeyPatch) -> None:
    moment = 1000.0
    monkeypatch.setattr("paceapi.cache._backend.monotonic", lambda: moment)
    clock, source = FrozenClock(), Source()
    cache = Cache(clock=clock)

    @cache.namespace("user", ttl=60).cached("count", stale=30)
    async def count(user_id: int) -> int:
        return await source.load()

    for user_id in range(1026):
        await count(user_id)
    clock.advance(70)
    source.broken = True
    for user_id in range(1026):  # each fails behind, two more than are remembered
        await count(user_id)
    await cache.drain()
    assert source.loads == 2052
    await count(0)  # the first to fail has been forgotten, and is tried again at once
    await count(1)
    await count(1025)  # the last has not
    await cache.drain()
    assert source.loads == 2054


async def test_what_was_loading_behind_when_its_place_was_invalidated_is_not_kept() -> None:
    clock, source = FrozenClock(), Source()
    cache = Cache(clock=clock)
    users = cache.namespace("user", ttl=60)

    @users.cached("count", entity="user_id", stale=30)
    async def count(user_id: int) -> int:
        return await source.load()

    await count(1)
    clock.advance(70)
    source.go = asyncio.Event()
    assert await count(1) == 1  # a load begins behind this
    await users.entity(1).invalidate()  # and what it is reading has changed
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


def test_drain_does_not_spin_when_what_it_waits_for_has_only_just_finished() -> None:
    # A task that is over is let go of a moment later. Waiting for it in between must
    # give the event loop its turn, or nothing ever lets go and the wait never ends.
    # It is run apart, because the failure is a loop that nothing can interrupt.
    script = (
        "import asyncio\n"
        "from paceapi import MemoryStore\n"
        "from paceapi.cache._backend import Backend\n"
        "async def main():\n"
        "    backend = Backend(MemoryStore(), None, 'pace', ())\n"
        "    over = asyncio.Event()\n"
        "    async def quick():\n"
        "        over.set()\n"
        "    backend.spawn(quick())\n"
        "    await over.wait()\n"
        "    await backend.drain()\n"
        "    print('drained')\n"
        "asyncio.run(main())\n"
    )
    done = subprocess.run(  # noqa: S603 - our own interpreter, running these few lines
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=30, check=True
    )
    assert done.stdout.strip() == "drained"


async def test_one_drain_that_is_cancelled_leaves_what_another_is_waiting_for() -> None:
    clock, source = FrozenClock(), Source()
    cache = Cache(clock=clock)

    @cache.namespace("user", ttl=60).cached("count", stale=30)
    async def count() -> int:
        return await source.load()

    await count()
    clock.advance(70)
    source.go = asyncio.Event()
    await count()
    impatient, patient = asyncio.create_task(cache.drain()), asyncio.create_task(cache.drain())
    for _ in range(3):
        await asyncio.sleep(0)
    impatient.cancel()
    for _ in range(3):
        await asyncio.sleep(0)
    source.go.set()
    await patient
    assert await count() == 2  # the load behind went on, and its value was kept
