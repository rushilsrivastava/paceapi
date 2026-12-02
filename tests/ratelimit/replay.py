"""Shared helpers for the algorithm tests: a replay loop and hypothesis strategies."""

from collections.abc import Sequence

from hypothesis import strategies as st

from paceapi.rates import Rate
from paceapi.stores.limiting import Algorithm, BucketState, Decision

PERIODS = (1.0, 2.0, 10.0, 60.0)


def replay(
    algorithm: Algorithm,
    rate: Rate,
    events: Sequence[tuple[float, int]],
    *,
    force: bool = False,
    expire: bool = False,
) -> list[Decision]:
    """Run ``(now, cost)`` events through an algorithm the way a store would.

    State moves forward only when a step is allowed or forced. With ``expire``,
    state is also dropped once its ``reset_after`` has passed, as a store's
    time-to-live would drop it.
    """
    state: BucketState | None = None
    expires_at = 0.0
    decisions: list[Decision] = []
    for now, cost in events:
        if expire and expires_at <= now:
            state = None
        new_state, decision = algorithm.step(state, rate, now, cost, force=force)
        if decision.allowed or force:
            state, expires_at = new_state, now + decision.reset_after
        decisions.append(decision)
    return decisions


def rates() -> st.SearchStrategy[Rate]:
    return st.builds(Rate, st.integers(min_value=1, max_value=20), st.sampled_from(PERIODS))


@st.composite
def timelines(draw: st.DrawFn, rate: Rate) -> list[tuple[float, int]]:
    """Events in time order. Gaps are multiples of 1/8 s; costs run past the limit."""
    longest_gap = int(3 * rate.period * 8)
    gaps = draw(st.lists(st.integers(min_value=0, max_value=longest_gap), max_size=60))
    now = 0.0
    events: list[tuple[float, int]] = []
    for gap in gaps:
        now += gap / 8
        events.append((now, draw(st.integers(min_value=0, max_value=rate.limit + 2))))
    return events
