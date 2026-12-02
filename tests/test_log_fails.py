"""A line of the log that cannot be written changes nothing a limiter or a cache does."""

import logging
from collections.abc import Iterator

import pytest

from paceapi import Cache, Limiter
from paceapi.observe import DecisionEvent, StoreErrorEvent
from tests.cache.test_events import Raising
from tests.ratelimit.failing import Queued, Switchable, failing, hit
from tests.ratelimit.test_line import Gated, behind_a_slow_call

pytestmark = pytest.mark.anyio


class Broken(logging.Handler):
    """A handler of an app's own that cannot write what it is given, and says so by raising."""

    def __init__(self) -> None:
        super().__init__()
        self.given = 0

    def emit(self, record: logging.LogRecord) -> None:
        del record
        self.given += 1
        msg = "no space left on device"
        raise OSError(msg)


@pytest.fixture
def broken() -> Iterator[Broken]:
    """The `paceapi` logger with a handler that raises on every line."""
    log, handler = logging.getLogger("paceapi"), Broken()
    log.addHandler(handler)
    try:
        yield handler
    finally:
        log.removeHandler(handler)


async def test_a_store_that_fails_is_answered_by_the_policy_all_the_same(broken: Broken) -> None:
    limiter, store, _, seen = failing()
    taken = await hit(limiter, 3)
    assert [decision.allowed for decision in taken] == [True] * 3
    assert (store.calls, len(seen.failed)) == (3, 3)
    assert broken.given == 1  # the outage was to be logged, once


async def test_a_long_line_leaves_the_stores_answer_as_it_was(broken: Broken) -> None:
    # Taken for the store failing, the line that could not be written would send a
    # request the store has counted to the fallback, to be counted again.
    slow, fallback = Gated(), Switchable()
    store = Queued(slow, room=1)
    limiter = Limiter(store, fallback=fallback, store_timeout=0.03)
    decision = await behind_a_slow_call(limiter, store, slow, for_seconds=0.08)
    assert decision.allowed
    assert fallback.calls == 0
    assert broken.given == 1  # the long wait was to be logged


class Raises:
    """An observer that raises, which is logged."""

    def on_decision(self, event: DecisionEvent) -> None:
        del event
        msg = "an observer of the app's own"
        raise ValueError(msg)

    def on_store_error(self, event: StoreErrorEvent) -> None:
        del event


async def test_an_observer_that_raises_is_gone_past_all_the_same(broken: Broken) -> None:
    limiter = Limiter(observers=[Raises()])
    assert (await limiter.hit("user:1", "5/minute")).allowed
    assert broken.given == 1


async def test_a_cache_observer_that_raises_is_gone_past_all_the_same(broken: Broken) -> None:
    users = Cache(ttl=60, observers=[Raising()]).namespace("user")
    await users.set("count", 1)
    assert await users.get("count") == 1
    assert broken.given == 1
