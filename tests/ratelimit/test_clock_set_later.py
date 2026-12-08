"""A limiter given its clock after it was made, as a test gives one made at import."""

import re
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from paceapi import Limiter, MemoryStore
from paceapi.testing import FrozenClock
from tests.ratelimit.failing import Switchable, failing, hit, left_alone

if TYPE_CHECKING:
    from paceapi.clock import Clock
    from paceapi.stores.limiting import LimiterStore

pytestmark = pytest.mark.anyio


async def test_a_limiter_counts_by_the_clock_it_is_given_later() -> None:
    limiter = Limiter()
    clock = FrozenClock()
    limiter.clock = clock
    limiter.store = MemoryStore()
    assert (await limiter.hit("user:1", "1/minute")).allowed
    assert not (await limiter.hit("user:1", "1/minute")).allowed
    clock.advance(120)
    assert (await limiter.hit("user:1", "1/minute")).allowed  # that minute is long over


def test_a_limiter_says_which_clock_it_counts_by() -> None:
    given, later = FrozenClock(), FrozenClock()
    assert Limiter().clock is None  # the store's own
    limiter = Limiter(clock=given)
    assert limiter.clock is given
    limiter.clock = later
    assert limiter.clock is later


async def test_a_limiter_given_no_clock_again_counts_by_the_stores_own() -> None:
    clock = FrozenClock()
    limiter = Limiter(clock=clock)
    limiter.clock = None
    limiter.store = MemoryStore()
    assert limiter.clock is None
    assert (await limiter.hit("user:1", "1/hour")).allowed
    clock.advance(7200)
    assert not (await limiter.hit("user:1", "1/hour")).allowed  # that clock is not asked


NOT_A_CLOCK = "clock must be a clock, as FrozenClock is; "


@pytest.mark.parametrize(
    ("given", "says"),
    [
        (FrozenClock, "clock must be an instance, not a class; write FrozenClock()."),
        (object(), f"{NOT_A_CLOCK}object has no now() to call."),
        (0.0, f"{NOT_A_CLOCK}float has no now() to call."),
        (SimpleNamespace(now=5.0), f"{NOT_A_CLOCK}SimpleNamespace has no now() to call."),
    ],
)
async def test_a_limiter_refuses_to_be_given_what_is_not_a_clock(given: object, says: str) -> None:
    clock = FrozenClock()
    limiter = Limiter(clock=clock)
    await limiter.hit("user:1", "1/minute")
    with pytest.raises(TypeError, match=re.escape(says)):
        limiter.clock = cast("Clock", given)
    assert limiter.clock is clock
    clock.advance(120)
    assert (await limiter.hit("user:1", "1/minute")).allowed  # and still counts by it
    with pytest.raises(TypeError, match=re.escape(says)):
        Limiter(clock=cast("Clock", given))  # nor is it taken when a limiter is made


async def test_a_failing_store_is_left_alone_by_the_clock_given_later() -> None:
    store = Switchable()
    store.down = True
    limiter = Limiter(store, store_cooldown=5.0)
    clock = FrozenClock()
    limiter.clock = clock
    await left_alone(limiter)
    asked = store.calls
    await hit(limiter, 3)
    assert store.calls == asked  # resting, by a clock that has not moved
    clock.advance(5.0)
    await hit(limiter, 1)
    assert store.calls == asked + 1  # the rest is over by that clock


async def test_what_a_store_did_by_the_last_clock_is_not_held_against_it() -> None:
    limiter, down, _, _ = failing()
    await left_alone(limiter)
    asked = down.calls
    limiter.clock = FrozenClock()
    await hit(limiter, 1)
    assert down.calls == asked + 1  # asked at once: its rest was by another clock


async def test_the_fallback_is_kept_and_timed_by_the_clock_given_later() -> None:
    limiter, down, _, _ = failing(fallback=MemoryStore())
    clock = FrozenClock()
    limiter.clock = clock
    first, second = await hit(limiter, 2, "1/minute")
    assert (first.allowed, second.allowed) == (True, False)  # the fallback still counts
    clock.advance(120)
    (third,) = await hit(limiter, 1, "1/minute")
    assert third.allowed
    assert down.calls >= 1


async def test_a_clock_given_after_a_store_counts_in_that_store() -> None:
    limiter, store = Limiter(), Switchable()
    limiter.store = store
    limiter.clock = FrozenClock()
    await hit(limiter, 1)
    assert store.calls == 1


async def test_what_the_fallback_did_by_the_last_clock_is_not_held_against_it() -> None:
    fallback = Switchable()
    fallback.down = True
    limiter, _, _, _ = failing(fallback=fallback)
    await left_alone(limiter)
    asked = fallback.calls
    await hit(limiter, 1)
    assert fallback.calls == asked  # resting, as the store before it is
    limiter.clock = FrozenClock()
    await hit(limiter, 1)
    assert fallback.calls == asked + 1  # asked at once: its rest was by another clock


class NoTurnYet(Switchable):
    """A store that cannot say whether its calls wait in line until its client is made."""

    ready = False

    @property
    def turn(self) -> object:
        if not self.ready:
            msg = "no pool yet"
            raise RuntimeError(msg)
        raise AttributeError  # and its calls do not wait in line, once it can say


async def test_a_store_that_was_refused_is_not_asked_when_a_clock_is_given() -> None:
    limiter = Limiter()
    before, refused = limiter.store, NoTurnYet()
    with pytest.raises(RuntimeError, match="no pool yet"):
        limiter.store = cast("LimiterStore", refused)
    clock = FrozenClock()
    limiter.clock = clock  # the refused store is not asked again whether its calls wait
    assert limiter.clock is clock
    refused.ready = True
    limiter.clock = FrozenClock()
    await hit(limiter, 1)
    assert limiter.store is before
    assert refused.calls == 0  # nor counted in, now that it could be
