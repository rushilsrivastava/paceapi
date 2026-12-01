"""The sliding window: two counters that approximate a window ending now."""

import math

import pytest
from hypothesis import given
from hypothesis import strategies as st

from paceapi.ratelimit.algorithms import SlidingWindow
from paceapi.rates import Rate
from tests.ratelimit.replay import rates, replay, timelines

RATE = Rate(10, 10.0)


def test_the_previous_window_counts_less_as_the_current_one_progresses() -> None:
    decisions = replay(SlidingWindow(), RATE, [(0.0, 10), (10.0, 1), (15.0, 1)])
    assert [d.allowed for d in decisions] == [True, False, True]
    assert decisions[1].retry_after == pytest.approx(1.0)
    assert decisions[1].reset_after == pytest.approx(10.0)
    assert decisions[2].remaining == 4
    assert decisions[2].reset_after == pytest.approx(15.0)


def test_a_full_current_window_waits_for_the_next_one() -> None:
    decisions = replay(SlidingWindow(), RATE, [(10.0, 10), (12.0, 1)])
    assert not decisions[1].allowed
    assert decisions[1].retry_after == pytest.approx(9.0)


def test_state_older_than_two_windows_is_forgotten() -> None:
    decisions = replay(SlidingWindow(), RATE, [(0.0, 10), (25.0, 1)])
    assert decisions[1].allowed
    assert decisions[1].remaining == 9


def test_a_peek_in_a_new_window_reports_what_the_old_one_still_holds() -> None:
    decisions = replay(SlidingWindow(), RATE, [(0.0, 10), (15.0, 0)])
    assert decisions[1].allowed
    assert decisions[1].remaining == 5
    assert decisions[1].reset_after == pytest.approx(5.0)


def test_an_untouched_bucket_needs_no_state_kept() -> None:
    (decision,) = replay(SlidingWindow(), RATE, [(4.0, 0)])
    assert decision.remaining == 10
    assert decision.reset_after == 0.0


def test_a_cost_above_the_limit_is_denied_and_asks_for_a_full_period() -> None:
    (decision,) = replay(SlidingWindow(), RATE, [(0.0, 11)])
    assert not decision.allowed
    assert decision.retry_after == pytest.approx(10.0)
    assert decision.remaining == 10


def test_force_applies_the_cost_even_when_it_does_not_fit() -> None:
    decisions = replay(SlidingWindow(), RATE, [(0.0, 10), (1.0, 5), (2.0, 0)], force=True)
    assert [d.allowed for d in decisions] == [True, False, False]
    assert decisions[2].remaining == 0


def test_time_moving_backwards_does_not_reopen_an_earlier_window() -> None:
    decisions = replay(SlidingWindow(), RATE, [(12.0, 10), (8.0, 1)])
    assert [d.allowed for d in decisions] == [True, False]


@given(data=st.data())
def test_is_exact_per_aligned_window_and_under_twice_the_limit_in_any_trailing_one(
    data: st.DataObject,
) -> None:
    rate = data.draw(rates())
    events = data.draw(timelines(rate))
    decisions = replay(SlidingWindow(), rate, events)
    admitted = [(now, cost) for (now, cost), d in zip(events, decisions, strict=True) if d.allowed]
    aligned: dict[int, int] = {}
    for now, cost in admitted:
        window = math.floor(now / rate.period)
        aligned[window] = aligned.get(window, 0) + cost
        trailing = sum(c for t, c in admitted if now - rate.period < t <= now)
        assert trailing <= 2 * rate.limit
    assert all(total <= rate.limit for total in aligned.values())
