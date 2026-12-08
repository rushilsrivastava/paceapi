"""A cache given its clock after it was made, as a test gives one made at import."""

import re
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from paceapi import Cache, MemoryStore
from paceapi.testing import FrozenClock

if TYPE_CHECKING:
    from paceapi.clock import Clock

pytestmark = pytest.mark.anyio


async def test_a_cache_keeps_time_by_the_clock_it_is_given_later() -> None:
    cache = Cache(ttl=60)
    users = cache.namespace("user")
    clock = FrozenClock()
    cache.clock = clock
    cache.store = MemoryStore()
    await users.set("profile", "Ada")
    clock.advance(59)
    assert await users.get("profile") == "Ada"
    clock.advance(2)
    assert await users.get("profile") is None  # its minute is over


def test_a_cache_says_which_clock_it_keeps_time_by() -> None:
    given, later = FrozenClock(), FrozenClock()
    assert Cache().clock is None  # the store's own
    cache = Cache(clock=given)
    assert cache.clock is given
    cache.clock = later
    assert cache.clock is later


async def test_a_cache_given_no_clock_again_keeps_time_by_the_stores_own() -> None:
    clock = FrozenClock()
    cache = Cache(ttl=60, clock=clock)
    cache.clock = None
    cache.store = MemoryStore()
    assert cache.clock is None
    users = cache.namespace("user")
    await users.set("profile", "Ada")
    clock.advance(3600)
    assert await users.get("profile") == "Ada"  # that clock is not asked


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
async def test_a_cache_refuses_to_be_given_what_is_not_a_clock(given: object, says: str) -> None:
    clock = FrozenClock()
    cache = Cache(ttl=60, clock=clock)
    users = cache.namespace("user")
    await users.set("profile", "Ada")
    with pytest.raises(TypeError, match=re.escape(says)):
        cache.clock = cast("Clock", given)
    assert cache.clock is clock
    clock.advance(61)
    assert await users.get("profile") is None  # and still keeps time by it
    with pytest.raises(TypeError, match=re.escape(says)):
        Cache(clock=cast("Clock", given))  # nor is it taken when a cache is made
