"""Review 23: tests that kill the mutants of the line's log that survived."""

import asyncio
import logging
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

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        await asyncio.sleep(self.seconds)
        return await self.inner.apply(buckets, cost=cost, force=force, now=now)


async def test_the_time_a_call_takes_is_not_time_spent_in_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # W4: the second waits a tenth of a second in line, which a call may take, and its
    # own call takes another tenth.
    limiter = Limiter(Queued(Steady(0.1), room=1), store_timeout=0.15)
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
    assert "deadline passed after 0.03 seconds in line for the rate-limit store" in said
    assert caplog.records[0].levelno == logging.WARNING


async def test_a_deadline_that_passes_at_the_front_of_the_line_is_said_as_the_lines_doing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # It waited 0.04 seconds for its turn, and its time was up 0.01 seconds into its call.
    seen = Seen()
    store = Queued(Steady(0.04), room=1)
    limiter = Limiter(store, store_timeout=5, observers=[seen])
    with caplog.at_level(logging.WARNING, logger="paceapi"):
        first = asyncio.ensure_future(limiter.hit("user:1", "100/minute"))
        await asyncio.sleep(0)
        assert await under_a_deadline(limiter, 0.05) is None
        assert (await first).allowed
    assert seen.errors == []
    (said,) = [record.getMessage() for record in caplog.records]
    assert "deadline passed after 0.04 seconds in line for the rate-limit store" in said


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
