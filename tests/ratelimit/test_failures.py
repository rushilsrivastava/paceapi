"""A store that fails: when it is put in doubt, who finds out, and how long it is left alone."""

import asyncio
import traceback

import pytest

from paceapi import Limiter
from paceapi.errors import PaceError, StoreUnavailableError
from paceapi.testing import FrozenClock
from tests.ratelimit.failing import (
    FIRST_REST,
    Hands,
    Seen,
    Switchable,
    failing,
    hit,
    into_doubt,
    left_alone,
)

pytestmark = pytest.mark.anyio


async def test_one_or_two_failures_cost_only_themselves() -> None:
    # An error or two must not open the limiter for anyone else, for any length of time.
    store, clock = Switchable(), FrozenClock()
    store.fail_next = 2
    limiter = Limiter(store, clock=clock, store_cooldown=5.0)
    taken = await hit(limiter, 5, "2/minute")
    # Two failures are let through, and the next requests are counted as usual.
    assert [decision.allowed for decision in taken] == [True, True, True, True, False]
    assert store.calls == 5


async def test_the_answer_for_a_request_that_was_not_counted_is_about_its_first_rate() -> None:
    limiter, _, _, _ = failing()
    decision = await limiter.hit("user:1", "5/minute", "100/hour")
    assert (decision.allowed, decision.limit, decision.remaining) == (True, 5, 5)


async def test_a_success_between_failures_starts_the_count_again() -> None:
    store, clock = Switchable(), FrozenClock()
    limiter = Limiter(store, clock=clock, store_cooldown=5.0)
    for _ in range(4):  # two failures and a success, over and over: never three in a row
        store.fail_next = 2
        await hit(limiter, 3)
    store.gate = asyncio.Event()
    together = [asyncio.ensure_future(limiter.hit("user:1", "100/minute")) for _ in range(5)]
    await asyncio.sleep(0.01)
    assert store.calls == 12 + 5  # nobody is finding out: they all went to the store
    store.gate.set()
    await asyncio.gather(*together)


async def test_after_three_failures_in_a_row_one_request_finds_out_for_everyone() -> None:
    limiter, store, clock, seen = failing()
    await into_doubt(limiter)
    assert (store.calls, len(seen.errors)) == (3, 3)
    store.gate = asyncio.Event()  # the store is slow to say that it is still down
    waiting = [asyncio.ensure_future(limiter.hit("user:1", "5/minute")) for _ in range(20)]
    await asyncio.sleep(0.01)
    assert sum(request.done() for request in waiting) == 19  # nobody else waited for it
    # The one finding out takes longer than any rest would. Still nobody joins it.
    clock.advance(5.5)
    more = [asyncio.ensure_future(limiter.hit("user:1", "5/minute")) for _ in range(20)]
    await asyncio.sleep(0.01)
    assert all(request.done() for request in more)
    # Only when it has had its whole timeout and a cooldown on top, and so cannot be
    # coming back, may another request take its place.
    clock.advance(0.6)
    last = [asyncio.ensure_future(limiter.hit("user:1", "5/minute")) for _ in range(20)]
    await asyncio.sleep(0.01)
    assert store.calls == 5
    store.gate.set()
    taken = await asyncio.gather(*waiting, *more, *last)
    assert all(decision.allowed for decision in taken)


async def test_a_store_that_is_still_down_is_left_alone_longer_each_time() -> None:
    limiter, store, clock, seen = failing()
    await left_alone(limiter)
    assert store.calls == 4
    # A thirty-second of the cooldown at first, doubling up to the cooldown itself.
    rests = [5 / 32, 5 / 16, 5 / 8, 5 / 4, 5 / 2, 5.0, 5.0]
    for tried, rest in enumerate(rests, start=4):
        clock.advance(rest - 0.01)
        await hit(limiter, 3)
        assert store.calls == tried  # still resting: nobody went near it
        clock.advance(0.02)
        await hit(limiter, 3)
        assert store.calls == tried + 1  # one found out that it is still down
    assert len(seen.failed) == store.calls  # each call that failed is told of as one


async def test_requests_that_skip_the_store_follow_the_policy_too() -> None:
    denying, store, _, _ = failing(on_store_error="deny")
    taken = await hit(denying, 8)
    assert [decision.allowed for decision in taken] == [False] * 8
    assert store.calls == 4


async def test_with_raise_a_skipped_request_gets_an_error_of_its_own() -> None:
    raising, store, _, seen = failing(on_store_error="raise")
    for _ in range(4):
        with pytest.raises(RuntimeError, match="store is down"):
            await raising.hit("user:1", "5/minute")
    skipped: list[StoreUnavailableError] = []
    for _ in range(50):
        with pytest.raises(StoreUnavailableError, match="left alone") as caught:
            await raising.hit("user:1", "5/minute")
        skipped.append(caught.value)
    assert (store.calls, len(seen.failed)) == (4, 4)
    assert len(seen.errors) == 54  # and each request that went past the store told that it did
    assert len({id(error) for error in skipped}) == 50
    assert isinstance(skipped[0], PaceError)
    cause = skipped[-1].__cause__
    assert cause is not None
    assert cause is seen.errors[-1].error  # what the store last failed with
    # The store's error is never raised again, so its traceback stays as short as it was
    # and does not keep fifty requests alive.
    assert len(traceback.extract_tb(cause.__traceback__)) < 12
    assert len(traceback.extract_tb(skipped[-1].__traceback__)) < 12


async def test_a_store_that_is_back_is_used_again_straight_away() -> None:
    limiter, store, clock, seen = failing()
    await left_alone(limiter)
    store.down = False
    clock.advance(FIRST_REST)
    taken = await hit(limiter, 3, "2/minute")
    assert [decision.allowed for decision in taken] == [True, True, False]
    assert store.calls == 7
    assert len(seen.decisions) == 3


async def test_after_a_store_has_worked_the_rests_start_short_again() -> None:
    limiter, store, clock, _ = failing()
    await left_alone(limiter)
    clock.advance(FIRST_REST)
    await hit(limiter, 1)  # still down, so the next rest is twice as long
    store.down = False
    clock.advance(2 * FIRST_REST)
    await hit(limiter, 1)  # back
    store.down = True
    await left_alone(limiter)  # and down again
    calls = store.calls
    clock.advance(FIRST_REST)
    await hit(limiter, 1)
    assert store.calls == calls + 1  # the first rest again, not four times as long


async def test_a_call_already_under_way_that_succeeds_clears_everything() -> None:
    store, clock = Switchable(), FrozenClock()
    limiter = Limiter(store, clock=clock, store_cooldown=5.0)
    held = store.gate = asyncio.Event()
    under_way = asyncio.ensure_future(limiter.hit("user:0", "5/minute"))
    await asyncio.sleep(0.01)  # it is at the store, waiting for its answer
    store.gate, store.down = None, True
    await left_alone(limiter)
    assert store.calls == 5
    store.down = False
    held.set()
    assert (await under_way).remaining == 4  # an answer, so the store works
    # Everyone goes to the store again, although the rest had not run out.
    store.gate = asyncio.Event()
    together = [asyncio.ensure_future(limiter.hit("user:1", "100/minute")) for _ in range(5)]
    await asyncio.sleep(0.01)
    assert store.calls == 10
    store.gate.set()
    await asyncio.gather(*together)
    # The rest that was running is forgotten too. Three more failures put the store in
    # doubt, and the next request finds out at once instead of sitting out an old rest.
    store.gate, store.down = None, True
    await left_alone(limiter)
    assert store.calls == 14


async def test_another_call_ending_does_not_end_the_finding_out() -> None:
    store, clock = Switchable(), FrozenClock()
    limiter = Limiter(store, clock=clock, store_cooldown=5.0)
    held = store.gate = asyncio.Event()
    under_way = asyncio.ensure_future(limiter.hit("user:0", "5/minute"))
    await asyncio.sleep(0.01)
    store.gate, store.down = None, True
    await into_doubt(limiter)
    store.gate = asyncio.Event()
    finding_out = asyncio.ensure_future(limiter.hit("user:1", "5/minute"))
    await asyncio.sleep(0.01)
    assert store.calls == 5
    held.set()  # the call from before fails as well, while the other is still finding out
    await under_way
    await hit(limiter, 3)
    assert store.calls == 5  # nobody else took its place
    store.gate.set()
    await finding_out


async def test_a_request_that_was_finding_out_when_the_store_came_back_starts_no_rest() -> None:
    store, clock = Switchable(), FrozenClock()
    limiter = Limiter(store, clock=clock, store_cooldown=5.0)
    held = store.gate = asyncio.Event()
    under_way = asyncio.ensure_future(limiter.hit("user:0", "5/minute"))
    await asyncio.sleep(0.01)
    store.gate, store.down = None, True
    await into_doubt(limiter)
    slow = store.gate = asyncio.Event()
    finding_out = asyncio.ensure_future(limiter.hit("user:1", "5/minute"))
    await asyncio.sleep(0.01)
    store.down = False
    held.set()
    await under_way  # the store answered someone else: it works, and the doubt is over
    store.down = True
    slow.set()
    await finding_out  # this one fails after all, as any request might
    store.gate = None
    await hit(limiter, 2)  # with two more failures the store is in doubt again
    assert store.calls == 7
    await hit(limiter, 1)
    assert store.calls == 8  # and somebody finds out at once: no rest had been started


async def test_a_request_cancelled_while_finding_out_does_not_leave_the_store_shut_out() -> None:
    limiter, store, _, _ = failing()
    await into_doubt(limiter)
    store.gate = asyncio.Event()
    finding_out = asyncio.ensure_future(limiter.hit("user:1", "5/minute"))
    await asyncio.sleep(0.01)
    finding_out.cancel()
    with pytest.raises(asyncio.CancelledError):
        await finding_out
    store.gate, store.down = None, False
    taken = await hit(limiter, 2, "1/minute")
    assert [decision.allowed for decision in taken] == [True, False]
    assert store.calls == 6


async def test_a_cancelled_request_is_not_a_store_failure() -> None:
    store, seen = Switchable(), Seen()
    limiter = Limiter(store, observers=[seen])
    for _ in range(3):
        store.gate = asyncio.Event()
        request = asyncio.ensure_future(limiter.hit("user:1", "5/minute"))
        await asyncio.sleep(0.01)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
    assert seen.errors == []
    # Nothing is held against the store. Three failures would have put it in doubt, and
    # then one of these would go to it and the rest would be let through uncounted.
    store.gate = asyncio.Event()
    together = [asyncio.ensure_future(limiter.hit("user:1", "5/minute")) for _ in range(5)]
    await asyncio.sleep(0.01)
    assert store.calls == 8
    store.gate.set()
    assert sum(decision.allowed for decision in await asyncio.gather(*together)) == 5


async def test_leaving_a_store_alone_can_be_turned_off() -> None:
    limiter, store, _, seen = failing(store_cooldown=None)
    await hit(limiter, 8)
    assert (store.calls, len(seen.errors)) == (8, 8)
    # Nobody finds out on behalf of the others either: every request goes to the store.
    store.gate = asyncio.Event()
    together = [asyncio.ensure_future(limiter.hit("user:1", "5/minute")) for _ in range(5)]
    await asyncio.sleep(0.01)
    assert store.calls == 13
    store.gate.set()
    await asyncio.gather(*together)


async def test_without_a_clock_the_rest_runs_on_real_time_and_ends() -> None:
    store = Switchable()
    store.down = True
    limiter = Limiter(store, store_cooldown=0.64)  # so the first rest is 20 ms
    await hit(limiter, 6)
    assert store.calls == 4
    await asyncio.sleep(0.04)
    await hit(limiter, 1)
    assert store.calls == 5


async def test_a_clock_that_is_set_back_cannot_stretch_a_rest() -> None:
    store, hands = Switchable(), Hands()
    store.down = True
    limiter = Limiter(store, clock=hands, store_cooldown=5.0)
    await left_alone(limiter)
    hands.time -= 3600  # the wall clock was corrected by an hour
    await hit(limiter, 1)
    assert store.calls == 5  # tried, where it would otherwise wait an hour


async def test_with_no_timeout_a_request_that_never_comes_back_cannot_shut_the_store_out() -> None:
    limiter, store, clock, _ = failing(store_timeout=None)
    await into_doubt(limiter)
    store.gate = asyncio.Event()
    first = asyncio.ensure_future(limiter.hit("user:1", "100/minute"))
    await asyncio.sleep(0.01)  # finding out, and never coming back
    await hit(limiter, 3)
    assert store.calls == 4  # meanwhile the others leave the store alone
    clock.advance(5)  # a whole cooldown later, with nothing heard
    second_gate = store.gate = asyncio.Event()
    second = asyncio.ensure_future(limiter.hit("user:1", "100/minute"))
    await asyncio.sleep(0.01)
    await hit(limiter, 3)
    assert store.calls == 5  # one more may find out, and only one
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    await hit(limiter, 3)
    assert store.calls == 5  # the first one ending does not end the second one's turn
    store.down = False
    second_gate.set()
    assert (await second).remaining == 99


async def test_with_no_timeout_a_clock_set_back_cannot_keep_the_store_shut_out() -> None:
    store, hands = Switchable(), Hands()
    store.down = True
    limiter = Limiter(store, clock=hands, store_timeout=None, store_cooldown=5.0)
    await into_doubt(limiter)
    store.gate = asyncio.Event()
    stuck = asyncio.ensure_future(limiter.hit("user:1", "100/minute"))
    await asyncio.sleep(0.01)
    hands.time -= 3600
    another = asyncio.ensure_future(limiter.hit("user:1", "100/minute"))
    await asyncio.sleep(0.01)
    assert store.calls == 5
    store.gate.set()
    await asyncio.gather(stuck, another)


async def test_a_stores_error_reaches_the_observer_as_it_was_raised() -> None:
    limiter, _, _, seen = failing()
    await limiter.hit("user:1", "5/minute")
    error = seen.errors[0].error
    assert isinstance(error.__context__, ConnectionRefusedError)
    assert error.__cause__ is None
    assert not error.__suppress_context__
    assert "Connection refused" in "".join(traceback.format_exception(error))
