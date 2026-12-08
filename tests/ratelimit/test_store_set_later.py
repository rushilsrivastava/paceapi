"""A limiter given its store after it was made: at startup, and afresh in each test."""

import asyncio
import re
from typing import TYPE_CHECKING, cast

import pytest

from paceapi import Decision, Limiter, MemoryStore
from tests.ratelimit.failing import Seen, Switchable, failing, hit, left_alone
from tests.ratelimit.test_charged import at_the_store, let_through
from tests.ratelimit.test_line import Gated

if TYPE_CHECKING:
    from paceapi.stores.limiting import LimiterStore

pytestmark = pytest.mark.anyio


async def test_a_limiter_counts_in_the_store_it_is_given_later() -> None:
    limiter = Limiter()
    assert (await limiter.hit("user:1", "1/minute")).allowed
    assert not (await limiter.hit("user:1", "1/minute")).allowed
    fresh = MemoryStore()
    limiter.store = fresh
    assert (await limiter.hit("user:1", "1/minute")).allowed  # nothing is counted there yet
    assert not (await limiter.hit("user:1", "1/minute")).allowed
    # It is in that store the count is: another limiter on it finds the rate spent.
    assert not (await Limiter(fresh).hit("user:1", "1/minute")).allowed


def test_a_limiter_says_which_store_it_counts_in() -> None:
    given, later = MemoryStore(), MemoryStore()
    limiter = Limiter(given)
    assert limiter.store is given
    limiter.store = later
    assert limiter.store is later
    assert isinstance(Limiter().store, MemoryStore)  # the one it made for itself


NOT_A_STORE = "store must be a limiter's store, as MemoryStore and RedisStore are; "


@pytest.mark.parametrize(
    ("given", "says"),
    [
        (MemoryStore, "store must be an instance, not a class; write MemoryStore()."),
        (object(), f"{NOT_A_STORE}object has no apply."),
        (None, f"{NOT_A_STORE}NoneType has no apply."),
    ],
)
async def test_a_limiter_refuses_to_be_given_what_is_not_a_store(given: object, says: str) -> None:
    limiter = Limiter()
    before = limiter.store
    await limiter.hit("user:1", "1/minute")
    with pytest.raises(TypeError, match=re.escape(says)):
        limiter.store = cast("LimiterStore", given)
    assert limiter.store is before
    assert not (await limiter.hit("user:1", "1/minute")).allowed  # and still counts in it


async def test_a_store_given_later_is_not_left_alone_for_what_the_last_one_did() -> None:
    limiter, down, _, _ = failing()
    await left_alone(limiter)
    asked = down.calls
    working = Switchable()
    limiter.store = working
    first, second = await hit(limiter, 2, "1/minute")
    assert (first.allowed, second.allowed) == (True, False)  # counted, and at once
    assert working.calls == 2
    assert down.calls == asked


async def test_the_fallback_stays_when_another_store_is_given() -> None:
    limiter = Limiter(fallback=MemoryStore())
    down = Switchable()
    down.down = True
    limiter.store = down
    first, second = await hit(limiter, 2, "1/minute")
    assert (first.allowed, second.allowed) == (True, False)  # counted by the fallback
    assert down.calls == 2


async def test_a_forced_cost_is_carried_through_at_a_store_given_later_that_waits() -> None:
    # In memory nothing can come between a count and its answer, and a limiter made
    # with nothing else goes by that. The store it is given may be another matter.
    slow = Gated()
    limiter = Limiter(store_timeout=5)
    limiter.store = slow
    asking = asyncio.ensure_future(limiter.hit("user:1", "10/minute", cost=4, force=True))
    await at_the_store(slow)
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking
    await let_through(slow)
    assert (await limiter.hit("user:1", "10/minute", cost=0)).remaining == 6


async def test_a_forced_cost_needs_no_task_once_the_store_is_in_memory() -> None:
    limiter = Limiter(Switchable())
    limiter.store = MemoryStore()
    request = limiter.hit("user:1", "5/minute", force=True)
    with pytest.raises(StopIteration) as finished:
        request.send(None)  # answered without a turn of the loop, so nothing carried it
    assert cast("Decision", finished.value.value).remaining == 4


async def test_a_store_given_later_is_timed_unless_it_is_in_memory() -> None:
    seen = Seen()
    limiter = Limiter(observers=[seen])
    await limiter.hit("user:1", "5/minute")
    limiter.store = Switchable()
    await limiter.hit("user:1", "5/minute")
    limiter.store = MemoryStore()
    await limiter.hit("user:1", "5/minute")
    assert [event.store_seconds is None for event in seen.decisions] == [True, False, True]


class NoTurnYet:
    """A store whose queue cannot be asked for yet."""

    def __init__(self) -> None:
        self.apply = MemoryStore().apply

    @property
    def turn(self) -> object:
        msg = "no pool yet"
        raise RuntimeError(msg)


async def test_a_store_that_cannot_be_taken_leaves_the_limiter_as_it_was() -> None:
    limiter = Limiter()
    before = limiter.store
    assert (await limiter.hit("user:1", "1/minute")).allowed
    with pytest.raises(RuntimeError, match="no pool yet"):
        limiter.store = cast("LimiterStore", NoTurnYet())
    assert limiter.store is before
    assert not (await limiter.hit("user:1", "1/minute")).allowed  # and still counts in it
