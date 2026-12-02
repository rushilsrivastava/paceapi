"""Looking at a limit without counting against it: is this caller out, and until when?"""

from collections.abc import Sequence

import pytest

from paceapi import Decision, FixedWindow, Limiter, SlidingWindow, TokenBucket
from paceapi.policies import StoreErrorPolicy
from paceapi.ratelimit._peek import look
from paceapi.stores.limiting import Algorithm, Bucket
from paceapi.testing import FrozenClock

pytestmark = pytest.mark.anyio

ALGORITHMS = [FixedWindow(), SlidingWindow(), TokenBucket()]
RATE = "3/minute"


def new_limiter(algorithm: Algorithm) -> tuple[Limiter, FrozenClock]:
    clock = FrozenClock()
    return Limiter(clock=clock, algorithm=algorithm), clock


@pytest.mark.parametrize("algorithm", ALGORITHMS, ids=lambda algorithm: algorithm.name)
async def test_a_caller_with_room_is_in_and_nothing_is_counted(algorithm: Algorithm) -> None:
    limiter, _ = new_limiter(algorithm)
    for _ in range(5):
        seen = await look(limiter, "user:1", [RATE], scope=None)
        assert (seen.decision.allowed, seen.decision.remaining, seen.paid) == (True, 3, 0)
    taken = [await limiter.hit("user:1", RATE) for _ in range(4)]
    assert [decision.allowed for decision in taken] == [True, True, True, False]


@pytest.mark.parametrize("algorithm", ALGORITHMS, ids=lambda algorithm: algorithm.name)
async def test_one_unit_left_is_still_in(algorithm: Algorithm) -> None:
    limiter, _ = new_limiter(algorithm)
    for _ in range(2):
        await limiter.hit("user:1", RATE)
    seen = await look(limiter, "user:1", [RATE], scope=None)
    assert (seen.decision.allowed, seen.decision.remaining, seen.paid) == (True, 1, 0)


@pytest.mark.parametrize("algorithm", ALGORITHMS, ids=lambda algorithm: algorithm.name)
async def test_a_caller_at_the_limit_is_out_until_one_unit_fits(algorithm: Algorithm) -> None:
    limiter, clock = new_limiter(algorithm)
    for _ in range(3):
        await limiter.hit("user:1", RATE)
    seen = await look(limiter, "user:1", [RATE], scope=None)
    denied = await limiter.hit("user:1", RATE)
    assert (seen.decision.allowed, seen.decision.remaining, seen.paid) == (False, 0, 0)
    assert seen.decision.retry_after == denied.retry_after > 0
    # Looking changed nothing: a moment before that, still out, and at it, in again.
    clock.advance(seen.decision.retry_after - 0.01)
    assert not (await look(limiter, "user:1", [RATE], scope=None)).decision.allowed
    clock.advance(0.02)
    assert (await look(limiter, "user:1", [RATE], scope=None)).decision.allowed


@pytest.mark.parametrize("algorithm", ALGORITHMS, ids=lambda algorithm: algorithm.name)
async def test_a_caller_in_debt_is_out_until_the_debt_and_one_unit_are_paid(
    algorithm: Algorithm,
) -> None:
    limiter, _ = new_limiter(algorithm)
    await limiter.hit("user:1", RATE, cost=5, force=True)  # two more than the limit
    seen = await look(limiter, "user:1", [RATE], scope=None)
    denied = await limiter.hit("user:1", RATE)
    assert (seen.decision.allowed, seen.paid) == (False, 0)
    assert seen.decision.retry_after == denied.retry_after > 0


async def test_each_scope_and_each_key_is_looked_at_on_its_own() -> None:
    limiter, _ = new_limiter(FixedWindow())
    for _ in range(3):
        await limiter.hit("user:1", RATE, scope="login")
    assert not (await look(limiter, "user:1", [RATE], scope="login")).decision.allowed
    assert (await look(limiter, "user:1", [RATE], scope="search")).decision.allowed
    assert (await look(limiter, "user:2", [RATE], scope="login")).decision.allowed


async def test_with_several_rates_any_one_that_is_used_up_puts_the_caller_out() -> None:
    limiter, _ = new_limiter(FixedWindow())
    rates = ["2/second", "100/minute"]
    for _ in range(2):
        await limiter.hit("user:1", *rates)
    seen = await look(limiter, "user:1", rates, scope=None)
    assert not seen.decision.allowed
    assert seen.decision.limit == 2  # the rate that is used up
    assert 0 < seen.decision.retry_after <= 1


async def test_a_limiter_that_is_switched_off_lets_everyone_in() -> None:
    limiter, _ = new_limiter(FixedWindow())
    for _ in range(3):
        await limiter.hit("user:1", RATE)
    with limiter.disabled():
        seen = await look(limiter, "user:1", [RATE], scope=None)
    assert (seen.decision.allowed, seen.paid) == (True, 0)


class Stepping:
    """A clock that moves on by a fixed step every time it is read."""

    def __init__(self, step: float) -> None:
        self.time = 1_000_020.0
        self.step = step

    def now(self) -> float:
        self.time += self.step
        return self.time


async def test_a_window_that_ends_between_the_two_looks_costs_the_caller_one_unit() -> None:
    # At the limit, a look asks twice. If the window ends in between, the second question
    # is answered yes and has counted one unit. The caller is let in, and told what it paid.
    clock = Stepping(0.0)
    limiter = Limiter(clock=clock, algorithm=FixedWindow())
    for _ in range(3):
        await limiter.hit("user:1", RATE)
    clock.step = 45.0  # each reading is 45 seconds on: the second falls in the next minute
    seen = await look(limiter, "user:1", [RATE], scope=None)
    assert (seen.decision.allowed, seen.paid) == (True, 1)
    clock.step = 0.0
    assert (await limiter.hit("user:1", RATE)).remaining == 1  # one of three was counted


class ExplodingStore:
    """A store that fails every call."""

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        msg = "store is down"
        raise ConnectionError(msg)


@pytest.mark.parametrize(("policy", "allowed"), [("allow", True), ("deny", False)])
async def test_a_store_that_fails_is_answered_by_the_limiters_policy(
    policy: StoreErrorPolicy, *, allowed: bool
) -> None:
    limiter = Limiter(ExplodingStore(), on_store_error=policy, store_cooldown=None)
    seen = await look(limiter, "user:1", [RATE], scope=None)
    assert (seen.decision.allowed, seen.paid) == (allowed, 0)


async def test_a_store_that_fails_can_raise() -> None:
    limiter = Limiter(ExplodingStore(), on_store_error="raise")
    with pytest.raises(ConnectionError, match="store is down"):
        await look(limiter, "user:1", [RATE], scope=None)
