"""The line at a store, and requests that are under a deadline."""

import asyncio
from collections.abc import Sequence

import pytest

from paceapi import Decision, Limiter, MemoryStore
from paceapi._deadlines import under
from paceapi.stores.limiting import Bucket
from tests.ratelimit.failing import HungStore, Queued, Seen

pytestmark = pytest.mark.anyio


class Steady:
    """A store that answers every call, each in a few milliseconds."""

    def __init__(self, seconds: float) -> None:
        self.inner = MemoryStore()
        self.seconds = seconds

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        await asyncio.sleep(self.seconds)
        return await self.inner.apply(buckets, cost=cost, force=force, now=now)


class SlowToLetGo:
    """A store that never answers, and takes a while to let go when its caller is stopped."""

    def __init__(self, letting_go: float) -> None:
        self.letting_go = letting_go

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(self.letting_go)  # closing its connection, as a client does
            raise
        raise AssertionError


async def under_a_deadline(limiter: Limiter, seconds: float) -> bool | None:
    """Count one request that has only so long, as `DeadlineMiddleware` gives each."""
    return await stopped_at(limiter, asyncio.get_running_loop().time() + seconds)


async def stopped_at(limiter: Limiter, when: float) -> bool | None:
    """Count one request whose time is up at `when`, by the event loop's clock."""
    try:
        async with asyncio.timeout_at(when) as running:
            with under(running):
                return (await limiter.hit("user:1", "5/minute")).allowed
    except TimeoutError:
        return None  # answered 504


async def test_a_deadline_does_not_let_a_burst_past_a_limit_whose_store_is_answering() -> None:
    # Each request that reaches the front of the line as its deadline passes was stopped
    # at the store, a moment into its call. Held against the store, three of those leave
    # it alone, and whoever is behind is let through uncounted: a burst would only have
    # to be large to get past a limit.
    #
    # All of them ask at once, and each has two milliseconds longer than the one before:
    # a store that takes five to answer falls behind them, whatever the machine is
    # doing, and from then on the one at the front is the one whose time is nearly up.
    # The first has three hundred milliseconds, so a call is held against the store only
    # if it takes thirty times its usual: a machine that stalls is not taken for the store.
    seen = Seen()
    limiter = Limiter(Queued(Steady(0.005), room=1), observers=[seen])  # "allow", the default

    asked = [
        asyncio.ensure_future(under_a_deadline(limiter, 0.3 + 0.002 * later))
        for later in range(250)
    ]
    answers = await asyncio.gather(*asked)
    assert answers.count(True) == 5
    # Two hundred and fifty calls of five milliseconds do not fit in the time the last
    # of them has: some ran out of time in line, or as they reached the front.
    assert None in answers
    assert seen.errors == []  # the store answered every call it was given time for


async def test_a_store_that_hangs_behind_a_line_is_still_held_to_account() -> None:
    # The first to reach it waited for nobody, and had its whole time at the store.
    store, seen = HungStore(), Seen()
    limiter = Limiter(Queued(store, room=1), store_timeout=30, observers=[seen])
    # The three behind it run out of time first, while they are still in line. With the
    # same time as the first they would run out a moment after it, and the next in line
    # could reach the store as the one in front of it was stopped. All four times are
    # counted from one moment, so no pause between their starts changes that order.
    now = asyncio.get_running_loop().time()
    behind = (stopped_at(limiter, now + 0.2) for _ in range(3))
    answers = await asyncio.gather(stopped_at(limiter, now + 0.3), *behind)
    assert answers == [None] * 4
    assert store.calls == 1  # the three behind it never left the line
    assert [type(event.error) for event in seen.errors] == [TimeoutError]


async def test_a_request_that_spent_its_time_elsewhere_says_nothing_of_the_store() -> None:
    # Most of what it had went on other work. It reached the store late, the store was
    # answering in its usual time, and the deadline fell in the middle of the call.
    seen = Seen()
    limiter = Limiter(Queued(Steady(0.05), room=4), store_timeout=30, observers=[seen])

    async def request() -> None:
        async with asyncio.timeout(0.1) as running:
            with under(running):
                await asyncio.sleep(0.08)  # its own work, before it asks
                await limiter.hit("user:1", "5/minute")

    for _ in range(3):
        with pytest.raises(TimeoutError):
            await request()
    assert seen.errors == []


async def test_a_task_begun_under_a_deadline_is_under_it_all_the_same() -> None:
    # What sits between a deadline and a limit may run the rest in a task of its own,
    # as a `BaseHTTPMiddleware` does. That task is stopped when the deadline passes,
    # and the store it was waiting on is what took too long.
    store, seen = HungStore(), Seen()
    limiter = Limiter(store, store_timeout=30, observers=[seen])

    async def request() -> None:
        async with asyncio.timeout(0.3) as running:
            with under(running):
                await asyncio.gather(limiter.hit("user:1", "5/minute"))

    with pytest.raises(TimeoutError):
        await request()
    assert [type(event.error) for event in seen.errors] == [TimeoutError]


async def test_a_store_that_had_most_of_a_requests_time_is_held_to_account() -> None:
    # A sixth of its time on work of its own, and the rest at a store that never answered.
    store, seen = HungStore(), Seen()
    limiter = Limiter(store, store_timeout=30, observers=[seen])

    async def request() -> None:
        async with asyncio.timeout(0.3) as running:
            with under(running):
                await asyncio.sleep(0.05)
                await limiter.hit("user:1", "5/minute")

    with pytest.raises(TimeoutError):
        await request()
    assert [type(event.error) for event in seen.errors] == [TimeoutError]


async def test_what_a_store_takes_to_let_go_is_not_time_it_had() -> None:
    # Four fifths of its time on work of its own, and stopped a moment into its call.
    # What the store's client then took to let go came after the deadline: it is not
    # time the request gave the store to answer in.
    seen = Seen()
    limiter = Limiter(SlowToLetGo(0.08), store_timeout=30, observers=[seen])

    async def request() -> None:
        async with asyncio.timeout(0.2) as running:
            with under(running):
                await asyncio.sleep(0.16)
                await limiter.hit("user:1", "5/minute")

    with pytest.raises(TimeoutError):
        await request()
    assert seen.errors == []


async def test_a_store_that_had_its_time_and_is_a_moment_letting_go_is_held_to_account() -> None:
    # A moment: within the tenth of a second in which a cancellation is still taken to
    # be the deadline's doing.
    seen = Seen()
    limiter = Limiter(SlowToLetGo(0.03), store_timeout=30, observers=[seen])

    async def request() -> None:
        async with asyncio.timeout(0.04) as running:
            with under(running):
                await limiter.hit("user:1", "5/minute")

    with pytest.raises(TimeoutError):
        await request()
    assert [type(event.error) for event in seen.errors] == [TimeoutError]
