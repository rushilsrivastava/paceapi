"""A cost for work already done is counted, whoever stops waiting for the count."""

import asyncio
import gc
from collections.abc import Sequence

import pytest

from paceapi import Decision, Limiter, Meter
from paceapi.stores.limiting import Bucket
from tests.ratelimit.failing import Switchable
from tests.ratelimit.test_line import Gated

pytestmark = pytest.mark.anyio


async def at_the_store(slow: Gated, calls: int = 1) -> None:
    for _ in range(200):
        if slow.calls >= calls:
            return
        await asyncio.sleep(0.001)
    pytest.fail("the store was never asked")


async def let_through(slow: Gated) -> None:
    """Let the store answer, and give what was waiting on it the turns of the loop it needs."""
    slow.gate.set()
    for _ in range(10):
        await asyncio.sleep(0)


async def test_a_charge_is_counted_though_whoever_made_it_is_cancelled() -> None:
    # A caller hangs up on a streamed reply, and the server cancels the task that was
    # about to charge for what was sent.
    slow = Gated()
    limiter = Limiter(slow, store_timeout=5)
    meter = Meter(limiter, "user:1", "10/minute")
    charging = asyncio.ensure_future(meter.charge(4))
    await at_the_store(slow)
    charging.cancel()
    with pytest.raises(asyncio.CancelledError):
        await charging
    del charging
    gc.collect()  # nothing the caller held is keeping the count alive
    await let_through(slow)
    left = await meter.take(0)
    assert left.remaining == 6  # the four were counted all the same


async def test_a_forced_cost_is_counted_though_whoever_asked_is_cancelled() -> None:
    slow = Gated()
    limiter = Limiter(slow, store_timeout=5)
    asking = asyncio.ensure_future(limiter.hit("user:1", "10/minute", cost=4, force=True))
    await at_the_store(slow)
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking
    await let_through(slow)
    assert (await limiter.hit("user:1", "10/minute", cost=0)).remaining == 6


async def test_a_cost_that_is_not_forced_is_dropped_with_whoever_asked() -> None:
    # Nothing was done for it yet: a caller who goes away before being let in pays nothing.
    slow = Gated()
    limiter = Limiter(slow, store_timeout=5)
    asking = asyncio.ensure_future(limiter.hit("user:1", "10/minute", cost=4))
    await at_the_store(slow)
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking
    await let_through(slow)
    assert (await limiter.hit("user:1", "10/minute", cost=0)).remaining == 10


async def test_a_charge_that_fails_is_raised_to_whoever_is_still_waiting() -> None:
    down = Switchable()
    down.down = True
    limiter = Limiter(down, on_store_error="raise", store_cooldown=None)
    with pytest.raises(RuntimeError, match="store is down"):
        await Meter(limiter, "user:1", "10/minute").charge(1)


async def test_a_charge_that_fails_with_nobody_waiting_is_raised_to_nobody() -> None:
    heard: list[dict[str, object]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _, context: heard.append(context))

    class FailsWhenLet(Gated):
        async def apply(
            self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
        ) -> list[Decision]:
            self.calls += 1
            await self.gate.wait()
            msg = "store is down"
            raise ConnectionError(msg)

    slow = FailsWhenLet()
    limiter = Limiter(slow, on_store_error="raise", store_cooldown=None)
    charging = asyncio.ensure_future(Meter(limiter, "user:1", "10/minute").charge(1))
    await at_the_store(slow)
    charging.cancel()
    with pytest.raises(asyncio.CancelledError):
        await charging
    await let_through(slow)
    gc.collect()
    assert heard == []  # no task failed with nobody to tell
