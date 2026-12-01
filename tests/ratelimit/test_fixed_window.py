"""The fixed window: an exact count per aligned window."""

import math

import pytest
from hypothesis import given
from hypothesis import strategies as st

from paceapi.ratelimit.algorithms import FixedWindow
from paceapi.rates import Rate
from tests.ratelimit.replay import rates, replay, timelines

RATE = Rate(3, 10.0)


def test_counts_down_then_denies_until_the_window_ends() -> None:
    decisions = replay(FixedWindow(), RATE, [(0.0, 1), (1.0, 1), (2.0, 1), (3.0, 1), (10.0, 1)])
    assert [d.allowed for d in decisions] == [True, True, True, False, True]
    assert [d.remaining for d in decisions] == [2, 1, 0, 0, 2]
    assert decisions[0].reset_after == pytest.approx(10.0)
    assert decisions[0].retry_after == 0.0
    assert decisions[3].retry_after == pytest.approx(7.0)
    assert decisions[3].reset_after == pytest.approx(7.0)
    assert decisions[3].limit == 3
    assert decisions[3].rate == RATE


def test_a_cost_of_zero_peeks_without_consuming() -> None:
    decisions = replay(FixedWindow(), RATE, [(0.0, 3), (1.0, 0), (2.0, 0)])
    assert [d.allowed for d in decisions] == [True, True, True]
    assert [d.remaining for d in decisions] == [0, 0, 0]


def test_an_untouched_window_needs_no_state_kept() -> None:
    (decision,) = replay(FixedWindow(), RATE, [(4.0, 0)])
    assert decision.remaining == 3
    assert decision.reset_after == 0.0


def test_a_cost_above_the_limit_is_denied_and_asks_for_a_full_period() -> None:
    (decision,) = replay(FixedWindow(), RATE, [(4.0, 5)])
    assert not decision.allowed
    assert decision.retry_after == pytest.approx(10.0)
    assert decision.remaining == 3


def test_force_applies_the_cost_even_when_it_does_not_fit() -> None:
    decisions = replay(FixedWindow(), RATE, [(0.0, 3), (1.0, 2), (2.0, 0)], force=True)
    assert [d.allowed for d in decisions] == [True, False, False]
    assert decisions[2].remaining == 0


def test_time_moving_backwards_does_not_open_a_new_window() -> None:
    decisions = replay(FixedWindow(), RATE, [(12.0, 3), (8.0, 1)])
    assert [d.allowed for d in decisions] == [True, False]
    assert decisions[1].retry_after == pytest.approx(12.0)  # the window it reached ends at 20


def test_windows_are_right_at_epoch_scale() -> None:
    rate, base = Rate(1, 60.0), 1_800_000_000.0
    events = [(base + 59.9, 1), (base + 59.95, 1), (base + 60.0, 1)]
    decisions = replay(FixedWindow(), rate, events)
    assert [d.allowed for d in decisions] == [True, False, True]
    assert decisions[1].retry_after == pytest.approx(0.05, abs=1e-6)


def test_a_large_backward_clock_step_does_not_freeze_the_bucket() -> None:
    # The clock was set back by an hour. State that far ahead is discarded,
    # so the bucket is not stuck until the clock catches up.
    decisions = replay(FixedWindow(), RATE, [(7200.0, 3), (3600.0, 1)])
    assert [d.allowed for d in decisions] == [True, True]
    assert decisions[1].remaining == 2


@given(data=st.data())
def test_never_admits_more_than_the_limit_in_any_window(data: st.DataObject) -> None:
    rate = data.draw(rates())
    events = data.draw(timelines(rate))
    admitted: dict[int, int] = {}
    for (now, cost), decision in zip(events, replay(FixedWindow(), rate, events), strict=True):
        if decision.allowed:
            window = math.floor(now / rate.period)
            admitted[window] = admitted.get(window, 0) + cost
    assert all(total <= rate.limit for total in admitted.values())
