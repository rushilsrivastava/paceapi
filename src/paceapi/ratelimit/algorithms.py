"""The rate limiting algorithms.

Each algorithm is a small, pure state machine that follows the contract
defined on [`Algorithm`][paceapi.stores.limiting.Algorithm].
"""

import math
from dataclasses import dataclass
from typing import Final, final

from paceapi.rates import Rate
from paceapi.stores.limiting import BucketState, Decision

_TOLERANCE: Final = 1e-9
"""Amounts closer together than this count as equal.

Fractions such as 0.3 tokens a second cannot be written exactly in binary, so
a token that is due can come out a hair short. The tolerance stops that
rounding from turning into a denial.
"""


def _retry_after(*, fits: bool, cost: int, rate: Rate, wait: float) -> float:
    """How long until the cost would fit: never, a full period, or `wait`."""
    if fits:
        return 0.0
    return rate.period if cost > rate.limit else wait


@final
@dataclass(frozen=True, slots=True)
class FixedWindow:
    """Count usage in fixed windows that all callers share.

    Time is divided into windows one period long, aligned to the clock, and
    each window allows the limit. The count is exact per window and needs
    two numbers of state, but a burst at the end of one window and the
    start of the next can reach twice the limit in a short time.
    """

    @property
    def name(self) -> str:
        """The identifier used in storage keys."""
        return "fixed-window"

    def step(
        self, state: BucketState | None, rate: Rate, now: float, cost: int, *, force: bool
    ) -> tuple[BucketState, Decision]:
        """Apply a cost. See [`Algorithm.step`][paceapi.stores.limiting.Algorithm.step]."""
        window, used = float(math.floor(now / rate.period)), 0.0
        if state is not None and window <= state[0] <= window + 1:
            window, used = state
        window_end = (window + 1) * rate.period - now

        fits = used + cost <= rate.limit
        retry_after = _retry_after(fits=fits, cost=cost, rate=rate, wait=window_end)
        if fits or force:
            used += cost

        decision = Decision(
            allowed=fits,
            rate=rate,
            remaining=max(0, rate.limit - int(used)),
            reset_after=window_end if used > 0 else 0.0,
            retry_after=retry_after,
        )
        return (window, used), decision


@final
@dataclass(frozen=True, slots=True)
class TokenBucket:
    """Allow a burst up to the limit, then refill at a steady rate.

    The bucket starts full with `limit` tokens and refills at
    `limit / period` tokens per second. Each unit of cost consumes one
    token. It smooths traffic to the rate and needs two numbers of state. A
    forced cost can take the bucket below zero, and the refill repays that
    debt before any other cost fits.
    """

    @property
    def name(self) -> str:
        """The identifier used in storage keys."""
        return "token-bucket"

    def step(
        self, state: BucketState | None, rate: Rate, now: float, cost: int, *, force: bool
    ) -> tuple[BucketState, Decision]:
        """Apply a cost. See [`Algorithm.step`][paceapi.stores.limiting.Algorithm.step]."""
        refill = rate.limit / rate.period
        tokens, updated = float(rate.limit), now
        if state is not None and state[1] - now <= rate.period:
            tokens, updated = state
            tokens = min(float(rate.limit), tokens + max(0.0, now - updated) * refill)
            updated = max(now, updated)

        # After a backward step the bucket's own time is ahead of the clock, and
        # nothing refills until the clock catches up. Waits have to include that.
        behind = updated - now

        fits = tokens + _TOLERANCE >= cost
        wait = behind + (cost - tokens) / refill
        retry_after = _retry_after(fits=fits, cost=cost, rate=rate, wait=wait)
        if fits or force:
            tokens -= cost

        missing = rate.limit - tokens
        decision = Decision(
            allowed=fits,
            rate=rate,
            remaining=max(0, math.floor(tokens + _TOLERANCE)),
            reset_after=behind + missing / refill if missing > 0 else 0.0,
            retry_after=retry_after,
        )
        return (tokens, updated), decision


@final
@dataclass(frozen=True, slots=True)
class SlidingWindow:
    """Approximate a rolling window that ends now with two counters.

    It tracks the count for the current fixed window and for the previous
    one, and weights the previous count by how much of that window still
    overlaps a window ending now. This removes most of the fixed window's
    boundary burst, at the cost of three numbers of state. The count is
    exact per aligned window. Because it assumes the previous window's
    requests were evenly distributed, it can allow up to twice the limit
    across a boundary when they were not.
    """

    @property
    def name(self) -> str:
        """The identifier used in storage keys."""
        return "sliding-window"

    def step(
        self, state: BucketState | None, rate: Rate, now: float, cost: int, *, force: bool
    ) -> tuple[BucketState, Decision]:
        """Apply a cost. See [`Algorithm.step`][paceapi.stores.limiting.Algorithm.step]."""
        window, current, previous = _roll(state, float(math.floor(now / rate.period)))
        # How far through the window the clock is. It is negative after a
        # backward step: the window is kept, and waits are measured from it.
        position = (now - window * rate.period) / rate.period
        elapsed = min(1.0, max(0.0, position))
        weighted = previous * (1 - elapsed) + current

        fits = weighted + cost <= rate.limit + _TOLERANCE
        if fits:
            retry_after = 0.0
        elif cost > rate.limit:
            retry_after = rate.period
        else:
            retry_after = _sliding_wait(rate, cost, current, previous, position)
        if fits or force:
            current += cost
            weighted += cost

        if current > 0:
            reset_after = (2 - position) * rate.period
        elif previous > 0:
            reset_after = (1 - position) * rate.period
        else:
            reset_after = 0.0
        decision = Decision(
            allowed=fits,
            rate=rate,
            remaining=max(0, math.floor(rate.limit - weighted + _TOLERANCE)),
            reset_after=reset_after,
            retry_after=retry_after,
        )
        return (window, current, previous), decision


def _roll(state: BucketState | None, natural: float) -> tuple[float, float, float]:
    """Bring a sliding-window state forward to the window the clock is in."""
    if state is None or state[0] > natural + 1:
        return natural, 0.0, 0.0
    window, current, previous = state
    if window >= natural:
        return window, current, previous
    if window == natural - 1:
        return natural, 0.0, current
    return natural, 0.0, 0.0


def _sliding_wait(rate: Rate, cost: int, current: float, previous: float, position: float) -> float:
    """How long a denied cost has to wait before the sliding window admits it.

    `position` is how far through the current window the clock is, as a
    fraction; the answer is the distance from there to where the cost fits.
    """
    room = rate.limit - current - cost
    if room >= 0:
        # The current window has room; the earlier one only has to fade enough.
        needed = 1 - room / previous
        return (needed - position) * rate.period
    # The current window is too full, so wait until it is the earlier one.
    needed = max(0.0, 1 - (rate.limit - cost) / current)
    return (1 - position + needed) * rate.period
