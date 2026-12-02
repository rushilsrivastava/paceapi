"""What every limiter store must do, whatever it is built on.

Subclass :class:`LimiterStoreContract` in a test module and provide a ``store``
fixture. The Redis store reuses this unchanged.
"""

import asyncio
from dataclasses import dataclass

import pytest

from paceapi.ratelimit.algorithms import FixedWindow, TokenBucket
from paceapi.rates import Rate
from paceapi.stores.limiting import Bucket, BucketState, Decision, LimiterStore

FW = FixedWindow()


@dataclass(frozen=True)
class Probe:
    """An algorithm that reports whether it was handed state.

    `remaining` is 1 when there was state and 0 when there was none, and the
    state it returns asks to be kept for `keep` seconds.
    """

    keep: float

    @property
    def name(self) -> str:
        return "probe"

    def step(
        self, state: BucketState | None, rate: Rate, now: float, cost: int, *, force: bool
    ) -> tuple[BucketState, Decision]:
        decision = Decision(
            allowed=True,
            rate=rate,
            remaining=int(state is not None),
            reset_after=self.keep,
            retry_after=0.0,
        )
        return (now,), decision


@dataclass(frozen=True)
class Once:
    """An algorithm that only remembers having been used: its state holds nothing."""

    @property
    def name(self) -> str:
        return "once"

    def step(
        self, state: BucketState | None, rate: Rate, now: float, cost: int, *, force: bool
    ) -> tuple[BucketState, Decision]:
        fresh = state is None
        decision = Decision(
            allowed=fresh,
            rate=rate,
            remaining=0,
            reset_after=rate.period,
            retry_after=0.0 if fresh else rate.period,
        )
        return (), decision


class LimiterStoreContract:
    pytestmark = pytest.mark.anyio

    async def test_state_that_holds_nothing_is_still_state(self, store: LimiterStore) -> None:
        bucket = Bucket("k", Once(), Rate(1, 60.0))
        taken = [
            (await store.apply([bucket], cost=1, force=False, now=now))[0].allowed
            for now in (0.0, 1.0, 2.0)
        ]
        assert taken == [True, False, False]

    async def test_allowed_steps_are_stored(self, store: LimiterStore) -> None:
        bucket = Bucket("k", FW, Rate(2, 10.0))
        first, second, third = [
            (await store.apply([bucket], cost=1, force=False, now=0.0))[0] for _ in range(3)
        ]
        assert (first.remaining, second.remaining) == (1, 0)
        assert not third.allowed
        assert third.retry_after == pytest.approx(10.0)

    async def test_a_denied_step_stores_nothing_for_any_bucket(self, store: LimiterStore) -> None:
        tight, loose = Bucket("a", FW, Rate(1, 10.0)), Bucket("b", FW, Rate(5, 10.0))
        await store.apply([tight, loose], cost=1, force=False, now=0.0)
        denied = await store.apply([tight, loose], cost=1, force=False, now=1.0)
        assert [d.allowed for d in denied] == [False, True]
        (peek,) = await store.apply([loose], cost=0, force=False, now=2.0)
        assert peek.remaining == 4

    async def test_force_stores_even_a_step_that_does_not_fit(self, store: LimiterStore) -> None:
        bucket = Bucket("k", TokenBucket(), Rate(2, 10.0))
        await store.apply([bucket], cost=5, force=True, now=0.0)
        (peek,) = await store.apply([bucket], cost=0, force=False, now=0.0)
        assert not peek.allowed

    async def test_state_expires_when_it_would_be_fresh_anyway(self, store: LimiterStore) -> None:
        bucket = Bucket("k", FW, Rate(1, 10.0))
        await store.apply([bucket], cost=1, force=False, now=0.0)
        (later,) = await store.apply([bucket], cost=1, force=False, now=10.0)
        assert later.allowed

    async def test_state_is_dropped_when_its_time_to_live_runs_out(
        self, store: LimiterStore
    ) -> None:
        bucket = Bucket("k", Probe(keep=5.0), Rate(1, 60.0))
        seen = [
            (await store.apply([bucket], cost=1, force=False, now=now))[0].remaining
            for now in (0.0, 4.0, 10.0)
        ]
        # Nothing at first; still there at 4, which renews it until 9; gone by 10.
        assert seen == [0, 1, 0]

    async def test_a_time_to_live_of_zero_removes_what_was_stored(
        self, store: LimiterStore
    ) -> None:
        rate = Rate(1, 60.0)
        await store.apply([Bucket("k", Probe(keep=5.0), rate)], cost=1, force=False, now=0.0)
        await store.apply([Bucket("k", Probe(keep=0.0), rate)], cost=1, force=False, now=1.0)
        (after,) = await store.apply(
            [Bucket("k", Probe(keep=5.0), rate)], cost=1, force=False, now=2.0
        )
        assert after.remaining == 0

    async def test_state_written_after_the_clock_stepped_back_is_kept_long_enough(
        self, store: LimiterStore
    ) -> None:
        bucket = Bucket("k", TokenBucket(), Rate(10, 10.0))
        await store.apply([bucket], cost=9, force=False, now=10.0)
        await store.apply([bucket], cost=1, force=False, now=5.0)
        (later,) = await store.apply([bucket], cost=10, force=False, now=15.0)
        assert not later.allowed
        assert later.remaining == 5

    async def test_a_negative_cost_is_refused(self, store: LimiterStore) -> None:
        bucket = Bucket("k", FW, Rate(3, 10.0))
        with pytest.raises(ValueError, match="cost must not be negative"):
            await store.apply([bucket], cost=-2, force=False, now=0.0)
        (peek,) = await store.apply([bucket], cost=0, force=False, now=0.0)
        assert peek.remaining == 3  # nothing was handed back

    async def test_the_store_has_a_clock_of_its_own(self, store: LimiterStore) -> None:
        bucket = Bucket("k", FW, Rate(1, 60.0))
        (decision,) = await store.apply([bucket], cost=1, force=False, now=None)
        assert decision.allowed

    async def test_concurrent_callers_share_the_limit_exactly(self, store: LimiterStore) -> None:
        bucket = Bucket("k", FW, Rate(10, 60.0))
        results = await asyncio.gather(
            *(store.apply([bucket], cost=1, force=False, now=0.0) for _ in range(50))
        )
        assert sum(decisions[0].allowed for decisions in results) == 10
