"""How long a store took over a call, as its events say."""

import asyncio
from collections.abc import Sequence

import pytest

from paceapi import Decision, Limiter, MemoryStore, Rate
from paceapi._deadlines import under
from paceapi.observe import DecisionEvent, StoreErrorEvent
from paceapi.stores.limiting import Bucket
from tests.ratelimit.failing import HungStore, Queued, Seen, failing, hit

pytestmark = pytest.mark.anyio

A_WHILE = 0.1
"""Long enough that a machine which stalls for a moment does not double it."""


class Slow:
    """A store that takes a while, or a few, over each call, and then answers or fails."""

    def __init__(self, *, fails: bool = False, whiles: int = 1) -> None:
        self.inner = MemoryStore()
        self.fails = fails
        self.whiles = whiles

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        await asyncio.sleep(A_WHILE * self.whiles)
        if self.fails:
            msg = "store is down"
            raise ConnectionError(msg)
        return await self.inner.apply(buckets, cost=cost, force=force, now=now)


def about_a_while(seconds: float | None) -> bool:
    return seconds is not None and A_WHILE * 0.9 <= seconds < A_WHILE * 2


def about(seconds: float | None, whiles: int) -> bool:
    """Whether it is so many whiles, and neither one fewer nor one more."""
    return seconds is not None and A_WHILE * (whiles - 0.5) <= seconds < A_WHILE * (whiles + 1)


def test_an_event_does_not_say_how_long_unless_it_is_told() -> None:
    decision = Decision(
        allowed=True, rate=Rate(5, 60.0), remaining=4, reset_after=1.0, retry_after=0.0
    )
    assert DecisionEvent("user:1", "search", 1, decision).store_seconds is None
    assert StoreErrorEvent(ConnectionError("down"), "allow").store_seconds is None


async def test_a_count_in_memory_is_not_timed() -> None:
    # It waits for nothing: there is no latency to speak of, and reading the clock
    # twice would be most of what a count costs.
    seen = Seen()
    await Limiter(observers=[seen]).hit("user:1", "5/minute")
    assert [event.store_seconds for event in seen.decisions] == [None]


async def test_a_decision_says_how_long_the_store_took_to_make_it() -> None:
    seen = Seen()
    await Limiter(Slow(), observers=[seen]).hit("user:1", "5/minute")
    (event,) = seen.decisions
    assert about_a_while(event.store_seconds)


async def test_the_wait_for_a_turn_is_not_the_stores_time() -> None:
    # The second stands in line for as long as the first one's call takes. What it is
    # told is how long its own call took.
    seen = Seen()
    limiter = Limiter(Queued(Slow(), room=1), observers=[seen])
    await asyncio.gather(limiter.hit("user:1", "5/minute"), limiter.hit("user:2", "5/minute"))
    assert [about_a_while(event.store_seconds) for event in seen.decisions] == [True, True]


async def test_a_call_that_failed_says_how_long_it_took_to_fail() -> None:
    seen = Seen()
    limiter = Limiter(Slow(fails=True), observers=[seen], store_cooldown=None)
    await limiter.hit("user:1", "5/minute")
    (event,) = seen.errors
    assert about_a_while(event.store_seconds)


async def test_a_call_that_was_given_up_on_took_as_long_as_it_was_given() -> None:
    seen = Seen()
    limiter = Limiter(HungStore(), store_timeout=A_WHILE, observers=[seen], store_cooldown=None)
    await limiter.hit("user:1", "5/minute")
    (event,) = seen.errors
    assert isinstance(event.error, TimeoutError)
    assert about_a_while(event.store_seconds)


async def test_a_request_that_did_not_ask_the_store_has_no_time_to_tell() -> None:
    limiter, _, _, seen = failing()
    await hit(limiter, 5)
    assert [event.store_seconds is None for event in seen.errors if not event.asked] == [True]


async def test_what_the_fallback_counted_says_how_long_the_fallback_took() -> None:
    seen = Seen()
    limiter = Limiter(
        Slow(fails=True),
        fallback=Slow(whiles=3),
        observers=[seen],
        store_cooldown=None,
        store_timeout=5,
    )
    await limiter.hit("user:1", "5/minute")
    (failed,), (counted,) = seen.errors, seen.decisions
    assert about_a_while(failed.store_seconds)
    # Its own call: not the first store's, and not the two together.
    assert about(counted.store_seconds, 3)


async def test_two_stores_that_both_failed_are_each_told_with_their_own_time() -> None:
    seen = Seen()
    limiter = Limiter(
        Slow(fails=True),
        fallback=Slow(fails=True, whiles=3),
        observers=[seen],
        store_cooldown=None,
        store_timeout=5,
    )
    await limiter.hit("user:1", "5/minute")
    first, second = seen.errors
    assert about_a_while(first.store_seconds)
    assert about(second.store_seconds, 3)


async def test_a_call_stopped_by_its_requests_deadline_says_how_long_it_had() -> None:
    seen = Seen()
    limiter = Limiter(HungStore(), store_timeout=30, observers=[seen])

    async def request() -> None:
        async with asyncio.timeout(A_WHILE) as running:
            with under(running):
                await limiter.hit("user:1", "5/minute")

    with pytest.raises(TimeoutError):
        await request()
    (event,) = seen.errors
    assert about_a_while(event.store_seconds)


async def test_a_call_stopped_by_a_deadline_says_how_long_the_store_had_and_not_the_request() -> (
    None
):
    seen = Seen()
    limiter = Limiter(HungStore(), store_timeout=30, observers=[seen])

    async def request() -> None:
        async with asyncio.timeout(A_WHILE * 5) as running:
            with under(running):
                await asyncio.sleep(A_WHILE * 2)  # the request's own work comes first
                await limiter.hit("user:1", "5/minute")

    with pytest.raises(TimeoutError):
        await request()
    (event,) = seen.errors
    assert about(event.store_seconds, 3)  # of the five the request had


class OnceThenHung:
    """A store that answers its first call after two whiles, and no call after that."""

    def __init__(self) -> None:
        self.inner = MemoryStore()
        self.calls = 0

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        self.calls += 1
        if self.calls > 1:
            await asyncio.Event().wait()
        await asyncio.sleep(A_WHILE * 2)
        return await self.inner.apply(buckets, cost=cost, force=force, now=now)


async def test_a_call_stopped_by_a_deadline_does_not_count_its_wait_in_line() -> None:
    seen = Seen()
    limiter = Limiter(Queued(OnceThenHung(), room=1), store_timeout=30, observers=[seen])

    async def stopped() -> None:
        async with asyncio.timeout(A_WHILE * 5) as running:
            with under(running):
                await limiter.hit("user:2", "5/minute")

    first = asyncio.ensure_future(limiter.hit("user:1", "5/minute"))
    await asyncio.sleep(0)  # the first has the only place at the store
    with pytest.raises(TimeoutError):
        await stopped()
    await first
    (event,) = seen.errors
    assert about(event.store_seconds, 3)  # at the store, after two in line
