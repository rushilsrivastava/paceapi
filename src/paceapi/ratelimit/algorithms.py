"""The rate-limiting algorithms.

Each one is a small, pure state machine that follows the rules set out on
:class:`paceapi.stores.limiting.Algorithm`.
"""

import math
from dataclasses import dataclass
from typing import ClassVar, Final, final

from paceapi.rates import Rate
from paceapi.stores.limiting import Decision, State

_TOLERANCE: Final = 1e-9
"""Amounts closer together than this count as equal.

Fractions such as 0.3 tokens a second cannot be written exactly in binary, so
a token that is due can come out a hair short. The tolerance stops that
rounding from turning into a denial.
"""


def _retry_after(*, fits: bool, cost: int, rate: Rate, wait: float) -> float:
    """How long until the cost would fit: never, a full period, or ``wait``."""
    if fits:
        return 0.0
    return rate.period if cost > rate.limit else wait


@final
@dataclass(frozen=True, slots=True)
class FixedWindow:
    """Count what is used in fixed windows that all callers share.

    Time is cut into windows one period long, aligned to the clock, and each
    window allows the limit. It is exact per window and needs two numbers of
    state, but a burst at the end of one window and the start of the next can
    add up to twice the limit in a short time.
    """

    name: ClassVar[str] = "fixed-window"

    def step(
        self, state: State | None, rate: Rate, now: float, cost: int, *, force: bool
    ) -> tuple[State, Decision]:
        """Apply a cost. See :meth:`paceapi.stores.limiting.Algorithm.step`."""
        window, used = float(math.floor(now / rate.period)), 0.0
        if state is not None and state[0] >= window:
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

    The bucket starts full with ``limit`` tokens and gains ``limit / period``
    tokens a second. Each unit of cost takes one token. It smooths traffic to
    the rate and needs two numbers of state. A forced cost can take the bucket
    below zero, and that debt is repaid by the refill before anything else fits.
    """

    name: ClassVar[str] = "token-bucket"

    def step(
        self, state: State | None, rate: Rate, now: float, cost: int, *, force: bool
    ) -> tuple[State, Decision]:
        """Apply a cost. See :meth:`paceapi.stores.limiting.Algorithm.step`."""
        refill = rate.limit / rate.period
        tokens, updated = float(rate.limit), now
        if state is not None:
            tokens, updated = state
            tokens = min(float(rate.limit), tokens + max(0.0, now - updated) * refill)
            updated = max(now, updated)

        fits = tokens + _TOLERANCE >= cost
        wait = (cost - tokens) / refill
        retry_after = _retry_after(fits=fits, cost=cost, rate=rate, wait=wait)
        if fits or force:
            tokens -= cost

        decision = Decision(
            allowed=fits,
            rate=rate,
            remaining=max(0, math.floor(tokens + _TOLERANCE)),
            reset_after=max(0.0, (rate.limit - tokens) / refill),
            retry_after=retry_after,
        )
        return (tokens, updated), decision
