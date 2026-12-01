"""A store in trouble: slow, down, back again, and what a limiter does meanwhile."""

import asyncio
import inspect
from collections.abc import Sequence
from typing import cast

import pytest

from paceapi import Decision, Limiter, MemoryStore
from paceapi.observe import DecisionEvent, StoreErrorEvent, StoreErrorPolicy
from paceapi.stores.limiting import Bucket
from paceapi.testing import FrozenClock

pytestmark = pytest.mark.anyio


class HungStore:
    """A store that never answers, as a server that has stopped responding does."""

    def __init__(self) -> None:
        self.calls = 0
        self.abandoned = 0

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        self.calls += 1
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.abandoned += 1
            raise
        raise AssertionError


class Seen:
    """An observer that keeps what it is told."""

    def __init__(self) -> None:
        self.decisions: list[DecisionEvent] = []
        self.errors: list[StoreErrorEvent] = []

    def on_decision(self, event: DecisionEvent) -> None:
        self.decisions.append(event)

    def on_store_error(self, event: StoreErrorEvent) -> None:
        self.errors.append(event)


async def test_a_store_that_hangs_is_given_up_on() -> None:
    store, seen = HungStore(), Seen()
    limiter = Limiter(store, store_timeout=0.02, observers=[seen])
    decision = await asyncio.wait_for(limiter.hit("user:1", "5/minute"), timeout=5)
    assert decision.allowed  # the default is to let the request through
    assert store.abandoned == 1
    assert [type(event.error) for event in seen.errors] == [TimeoutError]
    assert seen.errors[0].outcome == "allow"


async def test_giving_up_follows_the_policy_for_a_failed_store() -> None:
    denying = Limiter(HungStore(), store_timeout=0.02, on_store_error="deny")
    assert not (await denying.hit("user:1", "5/minute")).allowed
    raising = Limiter(HungStore(), store_timeout=0.02, on_store_error="raise")
    with pytest.raises(TimeoutError):
        await raising.hit("user:1", "5/minute")


async def test_without_a_timeout_a_limiter_waits_for_its_store() -> None:
    store = HungStore()
    waiting = asyncio.ensure_future(Limiter(store, store_timeout=None).hit("user:1", "5/minute"))
    await asyncio.sleep(0.05)
    assert not waiting.done()
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting


async def test_a_cancelled_request_is_not_a_store_failure() -> None:
    store, seen = HungStore(), Seen()
    request = asyncio.ensure_future(Limiter(store, observers=[seen]).hit("user:1", "5/minute"))
    await asyncio.sleep(0.01)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert store.abandoned == 1
    assert seen.errors == []


def test_a_store_gets_one_second_unless_told_otherwise() -> None:
    assert inspect.signature(Limiter).parameters["store_timeout"].default == 1.0


@pytest.mark.parametrize("timeout", [0, -1, 0.0])
def test_a_timeout_that_leaves_no_time_is_refused(timeout: float) -> None:
    with pytest.raises(ValueError, match="store_timeout"):
        Limiter(store_timeout=timeout)


def test_a_timeout_that_is_not_a_number_is_refused() -> None:
    # cast: a value the type checker would reject, as untyped code can still pass it.
    with pytest.raises(TypeError, match="store_timeout"):
        Limiter(store_timeout=cast("float", "1"))


@pytest.mark.parametrize("policy", ["allow", "deny"])
async def test_a_working_store_is_not_slowed_down_by_the_timeout(policy: StoreErrorPolicy) -> None:
    limiter = Limiter(store_timeout=0.02, on_store_error=policy)
    taken = [await limiter.hit("user:1", "2/minute") for _ in range(3)]
    assert [decision.allowed for decision in taken] == [True, True, False]


class Switchable:
    """A real store that counts its calls, can be taken down, and can be made to wait."""

    def __init__(self) -> None:
        self.inner = MemoryStore()
        self.calls = 0
        self.down = False
        self.gate: asyncio.Event | None = None

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.down:
            msg = "store is down"
            raise RuntimeError(msg)
        return await self.inner.apply(buckets, cost=cost, force=force, now=now)


def failing(**options: object) -> tuple[Limiter, Switchable, FrozenClock, Seen]:
    """A limiter whose store has just gone down, on a clock the test controls."""
    store, clock, seen = Switchable(), FrozenClock(), Seen()
    store.down = True
    policy = cast("StoreErrorPolicy", options.get("on_store_error", "allow"))
    cooldown = cast("float | None", options.get("store_cooldown", 5.0))
    limiter = Limiter(
        store, clock=clock, observers=[seen], on_store_error=policy, store_cooldown=cooldown
    )
    return limiter, store, clock, seen


async def test_a_store_that_just_failed_is_left_alone_for_a_while() -> None:
    limiter, store, clock, seen = failing()
    assert (await limiter.hit("user:1", "5/minute")).allowed
    assert (store.calls, len(seen.errors)) == (1, 1)
    clock.advance(4.9)
    later = [await limiter.hit("user:1", "5/minute") for _ in range(3)]
    assert all(decision.allowed for decision in later)
    assert (store.calls, len(seen.errors)) == (1, 1)  # not tried, so nothing new went wrong


async def test_requests_that_skip_the_store_follow_the_policy_too() -> None:
    denying, store, _, _ = failing(on_store_error="deny")
    assert [(await denying.hit("user:1", "5/minute")).allowed for _ in range(3)] == [False] * 3
    assert store.calls == 1
    raising, store, _, seen = failing(on_store_error="raise")
    for _ in range(3):
        with pytest.raises(RuntimeError, match="store is down"):
            await raising.hit("user:1", "5/minute")
    assert (store.calls, len(seen.errors)) == (1, 1)


async def test_the_store_is_tried_again_when_the_pause_is_over() -> None:
    limiter, store, clock, seen = failing()
    await limiter.hit("user:1", "5/minute")
    clock.advance(5)
    await limiter.hit("user:1", "5/minute")
    assert (store.calls, len(seen.errors)) == (2, 2)  # still down, so the pause starts again
    await limiter.hit("user:1", "5/minute")
    assert store.calls == 2


async def test_only_one_request_at_a_time_finds_out_whether_the_store_is_back() -> None:
    limiter, store, clock, _ = failing()
    await limiter.hit("user:1", "5/minute")
    clock.advance(5)
    store.gate = asyncio.Event()  # the store is slow to say it is still down
    waiting = [asyncio.ensure_future(limiter.hit("user:1", "5/minute")) for _ in range(20)]
    await asyncio.sleep(0.01)
    assert sum(request.done() for request in waiting) == 19  # nobody else waited for it
    store.gate.set()
    assert all(decision.allowed for decision in await asyncio.gather(*waiting))
    assert store.calls == 2


async def test_a_store_that_is_back_is_used_again_straight_away() -> None:
    limiter, store, clock, seen = failing()
    await limiter.hit("user:1", "2/minute")
    store.down = False
    clock.advance(5)
    taken = [await limiter.hit("user:1", "2/minute") for _ in range(3)]
    assert [decision.allowed for decision in taken] == [True, True, False]
    assert store.calls == 4
    assert len(seen.decisions) == 3


async def test_the_pause_can_be_turned_off() -> None:
    limiter, store, _, seen = failing(store_cooldown=None)
    for _ in range(3):
        await limiter.hit("user:1", "5/minute")
    assert (store.calls, len(seen.errors)) == (3, 3)


async def test_without_a_clock_the_pause_runs_on_real_time() -> None:
    store = Switchable()
    store.down = True
    limiter = Limiter(store)  # one second by default
    await limiter.hit("user:1", "5/minute")
    await limiter.hit("user:1", "5/minute")
    assert store.calls == 1


def test_a_failed_store_is_left_alone_for_one_second_unless_told_otherwise() -> None:
    assert inspect.signature(Limiter).parameters["store_cooldown"].default == 1.0
    with pytest.raises(ValueError, match="store_cooldown"):
        Limiter(store_cooldown=0)
