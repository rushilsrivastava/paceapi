"""Review 23: tests that kill the mutants of the line's log that survived."""

import asyncio
import logging
import re
import time
from collections.abc import Sequence

import pytest

from paceapi import Decision, Limiter, MemoryStore
from paceapi._deadlines import under
from paceapi.stores.limiting import Bucket
from tests.ratelimit.failing import Hands, HungStore, Queued, Seen, Switchable
from tests.ratelimit.test_line import Gated, behind_a_slow_call

pytestmark = pytest.mark.anyio


@pytest.fixture
def uptime(monkeypatch: pytest.MonkeyPatch) -> Hands:
    """The clock that paces the log, in the test's hands."""
    hands = Hands()
    monkeypatch.setattr("paceapi.ratelimit._reporting.monotonic", hands.now)
    return hands


async def test_a_long_line_is_said_again_once_a_minute_has_passed(
    caplog: pytest.LogCaptureFixture, uptime: Hands
) -> None:
    # R3: said once and never again.
    slow = Gated()
    store = Queued(slow, room=1)
    limiter = Limiter(store, store_timeout=0.03)
    with caplog.at_level(logging.WARNING, logger="paceapi"):
        await behind_a_slow_call(limiter, store, slow, for_seconds=0.08)
        uptime.time += 59.0
        await behind_a_slow_call(limiter, store, slow, for_seconds=0.08)
        assert len(caplog.records) == 1
        uptime.time += 1.0
        await behind_a_slow_call(limiter, store, slow, for_seconds=0.08)
    assert len(caplog.records) == 2


async def test_a_long_line_at_the_fallback_is_said_and_keeps_time_of_its_own(
    caplog: pytest.LogCaptureFixture, uptime: Hands
) -> None:
    # G1: the line was the fallback's. R5: an outage was said a moment ago.
    slow, first = Gated(), Switchable()
    store = Queued(slow, room=1)
    first.down = True
    limiter = Limiter(first, fallback=store, store_timeout=0.03, store_cooldown=None)
    slow.gate.set()
    with caplog.at_level(logging.WARNING, logger="paceapi"):
        await limiter.hit("user:0", "100/minute")  # the first store's outage is said here
        await behind_a_slow_call(limiter, store, slow, for_seconds=0.08)
    said = [record.getMessage() for record in caplog.records]
    assert sum("rate-limit store failed" in line for line in said) == 1
    assert sum("in line for the rate-limit store" in line for line in said) == 1


class Steady:
    """A store that answers every call, each after so long."""

    def __init__(self, seconds: float) -> None:
        self.inner = MemoryStore()
        self.seconds = seconds
        self.calls = 0

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        self.calls += 1
        await asyncio.sleep(self.seconds)
        return await self.inner.apply(buckets, cost=cost, force=force, now=now)


async def test_the_time_a_call_takes_is_not_time_spent_in_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # W4: the second waits a tenth of a second in line, which a call may take, and its
    # own call takes another tenth. Nearly two tenths are allowed, so that a machine
    # that stalls for a moment does not make the wait too long by itself.
    limiter = Limiter(Queued(Steady(0.1), room=1), store_timeout=0.19)
    with caplog.at_level(logging.WARNING, logger="paceapi"):
        await asyncio.gather(*(limiter.hit(f"user:{n}", "100/minute") for n in range(2)))
    assert caplog.records == []


async def test_a_wait_only_a_little_longer_than_a_call_may_take_is_said(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # W6: the test there is waits nearly three times the timeout.
    slow = Gated()
    store = Queued(slow, room=1)
    with caplog.at_level(logging.WARNING, logger="paceapi"):
        await behind_a_slow_call(Limiter(store, store_timeout=0.06), store, slow, for_seconds=0.08)
    assert len(caplog.records) == 1


async def test_a_store_that_does_not_answer_is_not_said_to_be_answering(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Whoever is in line behind a call that hangs has waited as long as the timeout by
    # the time it is given up on, and nothing has been heard from the store.
    limiter = Limiter(Queued(HungStore(), room=1), store_timeout=0.03, store_cooldown=5)
    with caplog.at_level(logging.WARNING, logger="paceapi"):
        await asyncio.gather(*(limiter.hit("user:1", "100/minute") for _ in range(4)))
    said = [record.getMessage() for record in caplog.records]
    assert not any("in line for the rate-limit store" in line for line in said), said


async def under_a_deadline(limiter: Limiter, seconds: float) -> bool | None:
    """Count one request that has only so long, as `DeadlineMiddleware` gives each."""
    try:
        async with asyncio.timeout(seconds) as running:
            with under(running):
                return (await limiter.hit("user:2", "100/minute")).allowed
    except TimeoutError:
        return None  # answered 504


async def test_a_deadline_that_passes_in_line_is_said_and_is_not_the_stores_doing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    slow, seen = Gated(), Seen()
    store = Queued(slow, room=1)
    limiter = Limiter(store, store_timeout=5, observers=[seen])
    at_the_store = asyncio.ensure_future(limiter.hit("user:1", "100/minute"))
    await asyncio.sleep(0.005)
    with caplog.at_level(logging.WARNING, logger="paceapi"):
        assert await under_a_deadline(limiter, 0.03) is None
        assert await under_a_deadline(limiter, 0.03) is None
    slow.gate.set()
    await at_the_store
    assert slow.calls == 1  # neither of them ever had the store
    assert seen.errors == []
    (said,) = [record.getMessage() for record in caplog.records]  # once, for the two
    assert re.search(
        r"deadline passed after 0\.\d\d seconds in line for the rate-limit store", said
    )
    # True of one that never left the line, and all that is claimed.
    assert "One that runs out of time in line is stopped before it is counted." in said
    assert caplog.records[0].levelno == logging.WARNING


async def test_a_deadline_that_passes_at_the_front_of_the_line_is_said_as_the_lines_doing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # It waited sixteen hundredths of a second for its turn, more than half of its
    # time, and its time was up fourteen hundredths into its call, less than half.
    seen, steady = Seen(), Steady(0.16)
    store = Queued(steady, room=1)
    limiter = Limiter(store, store_timeout=5, observers=[seen])
    with caplog.at_level(logging.WARNING, logger="paceapi"):
        first = asyncio.ensure_future(limiter.hit("user:1", "100/minute"))
        await asyncio.sleep(0)
        assert await under_a_deadline(limiter, 0.3) is None
        assert (await first).allowed
    assert steady.calls == 2  # it did reach the store, and was stopped there
    assert seen.errors == []
    (said,) = [record.getMessage() for record in caplog.records]
    assert re.search(
        r"deadline passed after 0\.\d\d seconds in line for the rate-limit store", said
    )
    # It may have been counted by the time it was stopped: nothing says it was not.
    assert "is not counted" not in said


async def test_a_request_that_leaves_the_line_for_a_reason_of_its_own_says_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    slow = Gated()
    store = Queued(slow, room=1)
    limiter = Limiter(store, store_timeout=5)
    at_the_store = asyncio.ensure_future(limiter.hit("user:1", "100/minute"))
    await asyncio.sleep(0.005)
    with caplog.at_level(logging.WARNING, logger="paceapi"):
        waiting = asyncio.ensure_future(limiter.hit("user:2", "100/minute"))
        await asyncio.sleep(0.01)
        waiting.cancel()  # its caller hung up
        with pytest.raises(asyncio.CancelledError):
            await waiting
    slow.gate.set()
    await at_the_store
    assert caplog.records == []


async def test_a_deadline_that_passes_at_the_store_says_nothing_of_a_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # It waited for nobody. What stopped it is said of the store, and only of the store.
    limiter = Limiter(Queued(HungStore(), room=1), store_timeout=30)
    with caplog.at_level(logging.WARNING, logger="paceapi"):
        assert await under_a_deadline(limiter, 0.03) is None
    said = [record.getMessage() for record in caplog.records]
    assert len(said) == 1
    assert "stopped by their deadline" in said[0]


async def test_a_request_that_came_late_to_the_store_says_nothing_of_a_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # It stood in no line. Its time went on work of its own, and that is nobody's
    # doing but the request's.
    limiter = Limiter(Queued(Steady(0.05), room=4), store_timeout=30)

    async def request() -> None:
        async with asyncio.timeout(0.1) as running:
            with under(running):
                await asyncio.sleep(0.08)
                await limiter.hit("user:2", "100/minute")

    with caplog.at_level(logging.WARNING, logger="paceapi"), pytest.raises(TimeoutError):
        await request()
    assert caplog.records == []


async def test_a_request_out_of_time_before_it_asked_says_nothing_of_a_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Its own work held the loop until its time was up. Nobody was in line, and it was
    # stopped at its first wait at the store: neither the line nor the store took its time.
    seen, steady = Seen(), Steady(0.01)
    limiter = Limiter(Queued(steady, room=1), store_timeout=5, observers=[seen])

    async def request() -> None:
        async with asyncio.timeout(0.02) as running:
            with under(running):
                time.sleep(0.03)  # noqa: ASYNC251 - a held loop is what this is about
                await limiter.hit("user:1", "100/minute")

    with caplog.at_level(logging.WARNING, logger="paceapi"), pytest.raises(TimeoutError):
        await request()
    assert steady.calls == 1
    assert seen.errors == []
    assert caplog.records == []


class WhatWasHeld(logging.Handler):
    """Notes whether the store's one place was taken as each line of the log was written."""

    def __init__(self, store: Queued) -> None:
        super().__init__()
        self.store = store
        self.taken: list[bool] = []

    def emit(self, record: logging.LogRecord) -> None:
        del record
        self.taken.append(self.store.full)


async def test_a_long_line_is_said_once_the_place_at_the_store_is_given_up() -> None:
    # Writing to the log can take a while, and whoever is next in line is not kept for it.
    slow = Gated()
    store = Queued(slow, room=1)
    limiter = Limiter(store, store_timeout=0.03)
    log, noting = logging.getLogger("paceapi"), WhatWasHeld(store)
    log.addHandler(noting)
    try:
        await behind_a_slow_call(limiter, store, slow, for_seconds=0.08)
    finally:
        log.removeHandler(noting)
    assert noting.taken == [False]


async def test_a_request_that_came_late_to_a_line_says_nothing_of_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Four fifths of its time on work of its own, and stopped in line a moment after it
    # joined. The line had a fifth of its time: it is not what the request ran out of.
    slow, seen = Gated(), Seen()
    limiter = Limiter(Queued(slow, room=1), store_timeout=5, observers=[seen])
    at_the_store = asyncio.ensure_future(limiter.hit("user:1", "100/minute"))
    await asyncio.sleep(0.005)

    async def request() -> None:
        async with asyncio.timeout(0.1) as running:
            with under(running):
                await asyncio.sleep(0.08)
                await limiter.hit("user:2", "100/minute")

    with caplog.at_level(logging.WARNING, logger="paceapi"), pytest.raises(TimeoutError):
        await request()
    slow.gate.set()
    await at_the_store
    assert slow.calls == 1  # it never had the store
    assert seen.errors == []
    assert caplog.records == []
