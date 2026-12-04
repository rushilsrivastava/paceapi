"""A cost for work already done is counted, whoever stops waiting for the count."""

import asyncio
import gc
import logging
import weakref
from collections.abc import Sequence
from typing import cast

import pytest

from paceapi import Decision, Limiter, MemoryStore, Meter
from paceapi.stores.limiting import Bucket
from tests.ratelimit.failing import Hands, Switchable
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
    left = await meter.hit(0)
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

    slow = FailsWhenLet()
    # No timeout: nothing but what carries the charge through is holding its task.
    limiter = Limiter(slow, on_store_error="raise", store_cooldown=None, store_timeout=None)
    charging = asyncio.ensure_future(Meter(limiter, "user:1", "10/minute").charge(1))
    await at_the_store(slow)
    charging.cancel()
    with pytest.raises(asyncio.CancelledError):
        await charging
    await let_through(slow)
    gc.collect()
    assert heard == []  # no task failed with nobody to tell


def test_where_asyncio_is_not_running_a_forced_cost_is_counted_all_the_same() -> None:
    # The twin of test_where_asyncio_is_not_running_a_call_is_made_without_a_timer: there
    # is no task to carry it through in, and nobody to be cancelled either.
    store = Switchable()
    request = Limiter(store).hit("user:1", "5/minute", force=True)
    with pytest.raises(StopIteration) as finished:
        request.send(None)  # run by hand: nothing in it has to wait
    assert cast("Decision", finished.value.value).remaining == 4
    assert store.calls == 1


def test_a_forced_cost_in_memory_needs_no_task() -> None:
    request = Limiter().hit("user:1", "5/minute", force=True)
    with pytest.raises(StopIteration) as finished:
        request.send(None)
    assert cast("Decision", finished.value.value).remaining == 4


class Remembers:
    """A store that waits a turn of the loop, and remembers the task each call ran in."""

    def __init__(self) -> None:
        self.inner = MemoryStore()
        self.tasks: list[weakref.ref[asyncio.Task[object]]] = []

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        self.tasks.append(weakref.ref(cast("asyncio.Task[object]", asyncio.current_task())))
        await asyncio.sleep(0)
        return await self.inner.apply(buckets, cost=cost, force=force, now=now)


async def test_a_charge_that_is_done_is_let_go_of() -> None:
    store = Remembers()
    limiter = Limiter(store)
    await limiter.hit("user:1", "10/minute", cost=4, force=True)
    await asyncio.sleep(0)
    gc.collect()
    (ran_in,) = store.tasks
    assert ran_in() is None  # a limiter that kept every task it ever began would grow for ever


async def test_a_charge_is_carried_through_where_the_fallback_is_in_memory() -> None:
    # The usual pair: a store over a network, and a fallback in memory.
    slow = Gated()
    limiter = Limiter(slow, fallback=MemoryStore(), store_timeout=5)
    asking = asyncio.ensure_future(limiter.hit("user:1", "10/minute", cost=4, force=True))
    await at_the_store(slow)
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking
    await let_through(slow)
    assert (await limiter.hit("user:1", "10/minute", cost=0)).remaining == 6


class FailsWhenLet(Gated):
    """A store that fails, once it is let."""

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        self.calls += 1
        await self.gate.wait()
        msg = "store is down"
        raise ConnectionError(msg)


async def test_a_charge_that_fails_with_nobody_waiting_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Under "raise" a failure is its caller's to handle, and is not logged. This one's
    # caller has gone: unlogged, a charge would be lost and nothing anywhere would say so.
    slow = FailsWhenLet()
    limiter = Limiter(slow, on_store_error="raise", store_cooldown=None)
    charging = asyncio.ensure_future(Meter(limiter, "user:1", "10/minute").charge(3))
    await at_the_store(slow)
    charging.cancel()
    with pytest.raises(asyncio.CancelledError):
        await charging
    with caplog.at_level(logging.ERROR, logger="paceapi"):
        await let_through(slow)
    (record,) = caplog.records
    assert "whoever asked had gone" in record.getMessage()
    assert isinstance(record.exc_info, tuple)
    assert isinstance(record.exc_info[1], ConnectionError)


async def test_a_charge_that_fails_while_its_caller_waits_is_the_callers_and_is_not_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    slow = FailsWhenLet()
    slow.gate.set()
    limiter = Limiter(slow, on_store_error="raise", store_cooldown=None)
    with caplog.at_level(logging.ERROR, logger="paceapi"), pytest.raises(ConnectionError):
        await Meter(limiter, "user:1", "10/minute").charge(3)
    await asyncio.sleep(0)
    assert caplog.records == []


async def test_a_forced_cost_in_memory_is_counted_without_a_turn_of_the_loop() -> None:
    # Nothing can come between a count in memory and its answer, so there is nothing to
    # carry through, and no task is made for it.
    request = Limiter().hit("user:1", "5/minute", force=True)
    with pytest.raises(StopIteration) as finished:
        request.send(None)
    assert cast("Decision", finished.value.value).remaining == 4


async def test_charges_lost_one_after_another_are_logged_once_a_minute(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    hands = Hands()
    monkeypatch.setattr("paceapi.ratelimit._reporting.monotonic", hands.now)

    async def lose_one(limiter: Limiter, slow: Gated) -> None:
        slow.gate.clear()
        charging = asyncio.ensure_future(limiter.hit("user:1", "10/minute", force=True))
        before = slow.calls
        await at_the_store(slow, before + 1)
        charging.cancel()
        with pytest.raises(asyncio.CancelledError):
            await charging
        await let_through(slow)

    slow = FailsWhenLet()
    limiter = Limiter(slow, on_store_error="raise", store_cooldown=None)
    with caplog.at_level(logging.ERROR, logger="paceapi"):
        await lose_one(limiter, slow)
        await lose_one(limiter, slow)
        assert len(caplog.records) == 1
        hands.time += 60
        await lose_one(limiter, slow)
    assert len(caplog.records) == 2
