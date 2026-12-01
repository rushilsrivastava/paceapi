"""Properties every algorithm must have, whatever its arithmetic."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from paceapi.ratelimit.algorithms import FixedWindow, SlidingWindow, TokenBucket
from paceapi.stores.limiting import Algorithm
from tests.ratelimit.replay import rates, replay, timelines

ALGORITHMS: list[Algorithm] = [FixedWindow(), TokenBucket(), SlidingWindow()]
every_algorithm = pytest.mark.parametrize("algorithm", ALGORITHMS, ids=lambda a: a.name)


@every_algorithm
@given(data=st.data())
def test_decisions_are_well_formed(algorithm: Algorithm, data: st.DataObject) -> None:
    rate = data.draw(rates())
    for (_, cost), decision in zip(
        events := data.draw(timelines(rate)), replay(algorithm, rate, events), strict=True
    ):
        assert decision.rate == rate
        assert decision.remaining >= 0
        assert decision.reset_after >= 0.0
        if decision.allowed:
            assert decision.retry_after == 0.0
        elif cost > rate.limit:
            assert decision.retry_after == rate.period
        else:
            assert decision.retry_after > 0.0


@every_algorithm
@given(data=st.data())
def test_a_denied_request_changes_nothing_for_the_ones_after_it(
    algorithm: Algorithm, data: st.DataObject
) -> None:
    rate = data.draw(rates())
    events = data.draw(timelines(rate))
    decisions = replay(algorithm, rate, events)
    kept = [event for event, decision in zip(events, decisions, strict=True) if decision.allowed]
    assert replay(algorithm, rate, kept) == [d for d in decisions if d.allowed]


@every_algorithm
@given(data=st.data())
def test_state_can_be_dropped_once_reset_after_has_passed(
    algorithm: Algorithm, data: st.DataObject
) -> None:
    rate = data.draw(rates())
    events = data.draw(timelines(rate))
    kept_forever = replay(algorithm, rate, events)
    expired = replay(algorithm, rate, events, expire=True)
    assert [(d.allowed, d.remaining) for d in expired] == [
        (d.allowed, d.remaining) for d in kept_forever
    ]


@every_algorithm
@given(data=st.data())
def test_a_cost_of_zero_never_uses_anything_up(algorithm: Algorithm, data: st.DataObject) -> None:
    rate = data.draw(rates())
    events = data.draw(timelines(rate))
    decisions = replay(algorithm, rate, events)
    spending = [event for event in events if event[1] > 0]
    assert [(d.allowed, d.remaining) for d in replay(algorithm, rate, spending)] == [
        (d.allowed, d.remaining) for (_, cost), d in zip(events, decisions, strict=True) if cost > 0
    ]
