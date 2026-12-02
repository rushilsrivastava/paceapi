"""The line at a store that takes one call at a time: what is said when it grows long."""

import asyncio
import logging
from collections.abc import Sequence

import pytest

from paceapi import Decision, Limiter, MemoryStore
from paceapi.stores.limiting import Bucket
from tests.ratelimit.failing import Queued, Seen

pytestmark = pytest.mark.anyio


class Gated:
    """A store that answers when it is let, and counts the calls that reached it."""

    def __init__(self) -> None:
        self.inner = MemoryStore()
        self.calls = 0
        self.gate = asyncio.Event()

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        self.calls += 1
        await self.gate.wait()
        return await self.inner.apply(buckets, cost=cost, force=force, now=now)


async def behind_a_slow_call(
    limiter: Limiter, store: Queued, slow: Gated, *, for_seconds: float
) -> Decision:
    """Ask a limiter while the one place at its store is taken, for so long."""
    patient = Limiter(store, store_timeout=5)
    slow.gate.clear()
    at_the_store = asyncio.ensure_future(patient.hit("user:1", "100/minute"))
    await asyncio.sleep(0.005)
    waiting = asyncio.ensure_future(limiter.hit("user:2", "100/minute"))
    await asyncio.sleep(for_seconds)
    assert not waiting.done()  # in line still: it is neither turned away nor let through
    slow.gate.set()
    await at_the_store
    return await waiting


async def test_a_request_that_waits_long_in_line_is_counted_all_the_same_and_the_log_says_so(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A store that is slow, and not so slow as to be given up on. Whoever is in line
    # behind it waits. Let through uncounted, a burst would only have to be large enough
    # to get past any limit: so the wait is not cut short here, and is not kept quiet.
    slow, seen = Gated(), Seen()
    store = Queued(slow, room=1)
    limiter = Limiter(store, store_timeout=0.03, observers=[seen])
    with caplog.at_level(logging.WARNING, logger="paceapi"):
        decision = await behind_a_slow_call(limiter, store, slow, for_seconds=0.08)
        assert decision.remaining == 99  # counted, when its turn came
        again = await behind_a_slow_call(limiter, store, slow, for_seconds=0.08)
        assert again.remaining == 98
    assert seen.errors == []  # the store did not fail, and nothing says it did
    logged = [record.getMessage() for record in caplog.records]
    assert len(logged) == 1  # once, and not for every request that waits
    assert "in line for the rate-limit store, longer than a call to it may take" in logged[0]
    assert "store_timeout=0.03" in logged[0]
    assert "deadline" in logged[0]
    assert caplog.records[0].levelno == logging.WARNING


async def test_a_wait_in_line_that_a_call_might_take_as_well_is_not_worth_a_word(
    caplog: pytest.LogCaptureFixture,
) -> None:
    slow = Gated()
    store = Queued(slow, room=1)
    with caplog.at_level(logging.WARNING, logger="paceapi"):
        await behind_a_slow_call(Limiter(store, store_timeout=0.5), store, slow, for_seconds=0.03)
        # And where a call may take as long as it likes, so may the wait for one.
        await behind_a_slow_call(Limiter(store, store_timeout=None), store, slow, for_seconds=0.03)
    assert caplog.records == []
