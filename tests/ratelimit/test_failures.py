"""A store in trouble: slow, down, back again, and what a limiter does meanwhile."""

import asyncio
import inspect
from collections.abc import Sequence
from typing import cast

import pytest

from paceapi import Decision, Limiter
from paceapi.observe import DecisionEvent, StoreErrorEvent, StoreErrorPolicy
from paceapi.stores.limiting import Bucket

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
