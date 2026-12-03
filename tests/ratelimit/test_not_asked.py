"""Requests answered while a store is being left alone, and what they tell."""

import asyncio

import pytest

from paceapi import MemoryStore
from paceapi.errors import StoreUnavailableError
from paceapi.observe import StoreErrorEvent
from paceapi.policies import StoreErrorPolicy
from tests.ratelimit.failing import FIRST_REST, Switchable, failing, hit
from tests.ratelimit.test_line import Gated

pytestmark = pytest.mark.anyio


def test_an_event_is_of_a_store_that_was_asked_unless_it_says_otherwise() -> None:
    assert StoreErrorEvent(ConnectionError("down"), "allow").asked is True


@pytest.mark.parametrize("policy", ["allow", "deny"])
async def test_a_request_answered_without_asking_the_store_says_so(
    policy: StoreErrorPolicy,
) -> None:
    # Told nothing, most of the requests an outage touches would show up nowhere.
    limiter, store, _, seen = failing(on_store_error=policy)
    await hit(limiter, 8)
    assert store.calls == 4  # three failures and one finding out; then it is left alone
    assert [event.asked for event in seen.errors] == [True] * 4 + [False] * 4
    last = seen.errors[-1]
    # What was last seen of the store, and what became of this request.
    assert (type(last.error), str(last.error), last.outcome) == (
        RuntimeError,
        "store is down",
        policy,
    )


async def test_a_request_raised_for_without_asking_the_store_says_so() -> None:
    limiter, store, _, seen = failing(on_store_error="raise")
    for _ in range(4):
        with pytest.raises(RuntimeError, match="store is down"):
            await limiter.hit("user:1", "100/minute")
    with pytest.raises(StoreUnavailableError, match="left alone"):
        await limiter.hit("user:1", "100/minute")
    assert store.calls == 4
    assert [(event.asked, event.outcome) for event in seen.errors] == [(True, "raise")] * 4 + [
        (False, "raise")
    ]


async def test_a_request_the_fallback_counted_says_the_first_store_was_not_asked() -> None:
    limiter, store, _, seen = failing(fallback=MemoryStore())
    await hit(limiter, 6, "5/minute")
    assert store.calls == 4
    assert [(event.asked, event.outcome) for event in seen.errors] == [(True, "fallback")] * 4 + [
        (False, "fallback")
    ] * 2
    assert len(seen.decisions) == 6  # each was counted, and its decision follows


async def test_each_store_that_did_not_count_a_request_is_told_of() -> None:
    fallback = Switchable()
    fallback.down = True
    limiter, store, _, seen = failing(fallback=fallback)
    await hit(limiter, 4)
    assert (store.calls, fallback.calls) == (4, 4)
    assert all(event.asked for event in seen.errors)
    del seen.errors[:]
    await hit(limiter, 1)  # both are left alone by now
    assert (store.calls, fallback.calls) == (4, 4)
    assert [(event.asked, event.outcome) for event in seen.errors] == [(False, "allow")] * 2


async def test_a_store_that_failed_when_asked_and_one_left_alone_are_told_apart() -> None:
    fallback = Switchable()
    fallback.down = True
    limiter, store, clock, seen = failing(fallback=fallback)
    await hit(limiter, 4)  # both are in doubt, and resting
    store.down = False
    clock.advance(FIRST_REST)
    await hit(limiter, 1)  # the first store is back, and the fallback is not asked
    store.down = True
    await hit(limiter, 1)  # the first fails once; the fallback is found still down, and rests
    del seen.errors[:]
    await hit(limiter, 1)
    assert (store.calls, fallback.calls) == (7, 5)
    assert [(event.asked, event.outcome) for event in seen.errors] == [
        (True, "allow"),
        (False, "allow"),
    ]


async def test_a_request_cancelled_at_the_fallback_tells_of_a_first_store_left_alone() -> None:
    # It goes no further, so nothing is done about the first store. It is told all the
    # same, or nobody would hear why the fallback was asked at all.
    slow = Gated()
    limiter, store, _, seen = failing(fallback=slow)
    slow.gate.set()
    await hit(limiter, 4)  # the first store is in doubt and resting; the fallback counts
    slow.gate.clear()
    del seen.errors[:]
    asking = asyncio.ensure_future(limiter.hit("user:1", "100/minute"))
    for _ in range(200):
        if slow.calls == 5:
            break
        await asyncio.sleep(0.001)
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking
    assert store.calls == 4  # not asked for this one
    assert [(event.asked, event.outcome) for event in seen.errors] == [(False, "raise")]
