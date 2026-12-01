"""The rate-limiting algorithms.

Each one is a small, pure state machine that follows the rules set out on
:class:`paceapi.stores.limiting.Algorithm`.
"""

import math
from dataclasses import dataclass
from typing import ClassVar, final

from paceapi.rates import Rate
from paceapi.stores.limiting import Decision, State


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
