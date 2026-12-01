"""What every limiter store must do, whatever it is built on.

Subclass :class:`LimiterStoreContract` in a test module and provide a ``store``
fixture. The Redis store reuses this unchanged.
"""

import asyncio

import pytest

from paceapi.ratelimit.algorithms import FixedWindow, TokenBucket
from paceapi.rates import Rate
from paceapi.stores.limiting import Bucket, LimiterStore

FW = FixedWindow()


class LimiterStoreContract:
    pytestmark = pytest.mark.anyio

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
