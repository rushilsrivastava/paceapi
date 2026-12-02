"""The most a caller can get near a boundary, which is what the Algorithms page says of each."""

import pytest

from paceapi import FixedWindow, Limiter, SlidingWindow, TokenBucket
from paceapi.stores.limiting import Algorithm
from paceapi.testing import FrozenClock

pytestmark = pytest.mark.anyio

LIMIT, PERIOD = 10, 60.0


async def let_through(algorithm: Algorithm) -> list[float]:
    """When a caller is let through who uses a whole allowance at once, then asks without pause."""
    clock = FrozenClock(start=0.0)
    limiter = Limiter(algorithm=algorithm, clock=clock)
    # The whole allowance just before the first minute is out, then twenty asks a second.
    asks = [59.9] * LIMIT + [60.0 + step * 0.05 for step in range(int(2 * PERIOD / 0.05))]
    times: list[float] = []
    now = 0.0
    for when in asks:
        clock.advance(when - now)
        now = when
        if (await limiter.hit("caller", f"{LIMIT}/minute")).allowed:
            times.append(when)
    return times


def most_within(times: list[float], stretch: float) -> int:
    return max(sum(1 for other in times if start <= other < start + stretch) for start in times)


async def test_a_fixed_window_lets_twice_the_limit_through_within_moments() -> None:
    times = await let_through(FixedWindow())
    assert most_within(times, 2.0) == 2 * LIMIT


@pytest.mark.parametrize("algorithm", [SlidingWindow(), TokenBucket()])
async def test_the_other_two_never_let_a_second_burst_follow_the_first(
    algorithm: Algorithm,
) -> None:
    times = await let_through(algorithm)
    assert most_within(times, 2.0) == LIMIT  # the burst, and nothing on its heels
    # Across one whole period it comes to nearly twice: the burst, and what comes back.
    assert LIMIT < most_within(times, PERIOD) < 2 * LIMIT
