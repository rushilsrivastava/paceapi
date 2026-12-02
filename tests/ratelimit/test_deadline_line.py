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


async def under_a_deadline(limiter: Limiter, seconds: float) -> bool | None:
    """Count one request that has only so long, as `DeadlineMiddleware` gives each."""
    try:
        async with asyncio.timeout(seconds) as running:
            with under(running):
                return (await limiter.hit("user:1", "5/minute")).allowed
    except TimeoutError:
        return None  # answered 504


async def test_a_deadline_does_not_let_a_burst_past_a_limit_whose_store_is_answering() -> None:
    # Each request that reaches the front of the line as its deadline passes was stopped
    # at the store, a moment into its call. Held against the store, three of those leave
    # it alone, and whoever is behind is let through uncounted: a burst would only have
    # to be large to get past a limit.
    seen = Seen()
    limiter = Limiter(Queued(Steady(0.01), room=1), observers=[seen])  # "allow", the default

    asked: list[asyncio.Future[bool | None]] = []
    for _ in range(150):  # five times as fast as the store counts
        asked.append(asyncio.ensure_future(under_a_deadline(limiter, 0.1)))
        await asyncio.sleep(0.002)
    answers = await asyncio.gather(*asked)
    assert answers.count(True) == 5
    assert seen.errors == []  # the store answered every call it was given time for


async def test_a_store_that_hangs_behind_a_line_is_still_held_to_account() -> None:
    # The first to reach it waited for nobody, and had its whole time at the store.
    store, seen = HungStore(), Seen()
    limiter = Limiter(Queued(store, room=1), store_timeout=30, observers=[seen])
    answers = await asyncio.gather(*(under_a_deadline(limiter, 0.03) for _ in range(4)))
    assert answers == [None] * 4
    assert store.calls == 1  # the three behind it never left the line
    assert [type(event.error) for event in seen.errors] == [TimeoutError]
