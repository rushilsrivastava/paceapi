"""The token bucket: a burst up to the limit, then a steady refill."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from paceapi.ratelimit.algorithms import TokenBucket
from paceapi.rates import Rate
from tests.ratelimit.replay import rates, replay, timelines

RATE = Rate(10, 10.0)  # one token a second


def test_a_fresh_bucket_is_full_and_refills_one_token_at_a_time() -> None:
    events = [(0.0, 1), (0.0, 9), (0.0, 1), (0.5, 1), (1.0, 1)]
    decisions = replay(TokenBucket(), RATE, events)
    assert [d.allowed for d in decisions] == [True, True, False, False, True]
    assert decisions[0].remaining == 9
    assert decisions[0].reset_after == pytest.approx(1.0)
    assert decisions[2].retry_after == pytest.approx(1.0)
    assert decisions[2].reset_after == pytest.approx(10.0)
    assert decisions[3].retry_after == pytest.approx(0.5)


def test_the_bucket_never_holds_more_than_the_limit() -> None:
    decisions = replay(TokenBucket(), RATE, [(0.0, 10), (1000.0, 0)])
    assert decisions[1].remaining == 10
    assert decisions[1].reset_after == 0.0


def test_force_can_put_the_bucket_into_debt_that_is_repaid_over_time() -> None:
    events = [(0.0, 10), (0.0, 3), (2.0, 0), (4.0, 1)]
    decisions = replay(TokenBucket(), RATE, events, force=True)
    assert [d.allowed for d in decisions] == [True, False, False, True]
    assert decisions[1].remaining == 0
    assert decisions[1].reset_after == pytest.approx(13.0)


def test_a_cost_above_the_limit_is_denied_and_asks_for_a_full_period() -> None:
    (decision,) = replay(TokenBucket(), RATE, [(0.0, 11)])
    assert not decision.allowed
    assert decision.retry_after == pytest.approx(10.0)


def test_time_moving_backwards_does_not_refill() -> None:
    decisions = replay(TokenBucket(), RATE, [(10.0, 10), (5.0, 1), (10.5, 1), (11.0, 1)])
    assert [d.allowed for d in decisions] == [True, False, False, True]


def test_time_moving_backwards_does_not_forget_what_was_used() -> None:
    decisions = replay(TokenBucket(), RATE, [(10.0, 9), (5.0, 1), (10.0, 1)])
    assert [d.allowed for d in decisions] == [True, True, False]


def test_waits_after_a_backward_step_are_measured_from_the_buckets_own_time() -> None:
    decisions = replay(TokenBucket(), RATE, [(10.0, 9), (5.0, 1), (5.0, 1)])
    assert decisions[1].reset_after == pytest.approx(15.0)  # full again at 20
    assert decisions[2].retry_after == pytest.approx(6.0)  # the next token arrives at 11


def test_a_token_that_is_due_is_not_lost_to_rounding() -> None:
    rate = Rate(3, 10.0)  # 0.3 tokens a second cannot be written exactly in binary
    decisions = replay(TokenBucket(), rate, [(0.0, 3), (10.0 / 3, 1), (20.0 / 3, 1), (10.0, 1)])
    assert [d.allowed for d in decisions] == [True, True, True, True]


def test_a_large_backward_clock_step_does_not_freeze_the_bucket() -> None:
    # The clock was set back by an hour. State that far ahead is discarded,
    # so the bucket is not stuck until the clock catches up.
    decisions = replay(TokenBucket(), RATE, [(7200.0, 10), (3600.0, 1)])
    assert [d.allowed for d in decisions] == [True, True]
    assert decisions[1].remaining == 9


@given(data=st.data())
def test_never_admits_more_than_the_burst_plus_the_refill_over_any_stretch(
    data: st.DataObject,
) -> None:
    rate = data.draw(rates())
    events = data.draw(timelines(rate))
    decisions = replay(TokenBucket(), rate, events)
    admitted = [(now, cost) for (now, cost), d in zip(events, decisions, strict=True) if d.allowed]
    for start, (started, _) in enumerate(admitted):
        total = 0
        for now, cost in admitted[start:]:
            total += cost
            assert total <= rate.limit + (now - started) * rate.limit / rate.period + 1e-6
