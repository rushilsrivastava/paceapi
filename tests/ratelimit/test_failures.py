"""A store in trouble: slow, down, back again, and what a limiter does meanwhile."""

import asyncio
import inspect
import logging
import traceback
from collections.abc import Sequence
from typing import cast

import pytest

from paceapi import Decision, Limiter, MemoryStore
from paceapi.errors import PaceError, StoreUnavailableError
from paceapi.observe import DecisionEvent, StoreErrorEvent, StoreErrorPolicy
from paceapi.stores.limiting import Bucket
from paceapi.testing import FrozenClock

pytestmark = pytest.mark.anyio


class HungStore:
    """A store that never answers, as a server that has stopped responding does."""

    def __init__(self) -> None:
        self.calls = 0
        self.abandoned = 0

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        self.calls += 1
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.abandoned += 1
            raise
        raise AssertionError


class Switchable:
    """A real store that counts its calls, can be taken down, and can be made to wait."""

    def __init__(self) -> None:
        self.inner = MemoryStore()
        self.calls = 0
        self.down = False
        self.fail_next = 0
        self.gate: asyncio.Event | None = None

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.down or self.fail_next:
            self.fail_next = max(0, self.fail_next - 1)
            try:
                raise ConnectionRefusedError(61, "Connection refused")
            except OSError:
                # As a client library does: its own error, raised while handling the system's.
                msg = "store is down"
                raise RuntimeError(msg)  # noqa: B904 - the implicit context is the point
        return await self.inner.apply(buckets, cost=cost, force=force, now=now)


class Seen:
    """An observer that keeps what it is told."""

    def __init__(self) -> None:
        self.decisions: list[DecisionEvent] = []
        self.errors: list[StoreErrorEvent] = []

    def on_decision(self, event: DecisionEvent) -> None:
        self.decisions.append(event)

    def on_store_error(self, event: StoreErrorEvent) -> None:
        self.errors.append(event)

    @property
    def outcomes(self) -> list[str]:
        return [event.outcome for event in self.errors]


class Hands:
    """A clock a test can set to any time, even an earlier one."""

    def __init__(self) -> None:
        self.time = 1000.0

    def now(self) -> float:
        return self.time


# A store that takes too long


async def test_a_store_that_hangs_is_given_up_on() -> None:
    store, seen = HungStore(), Seen()
    limiter = Limiter(store, store_timeout=0.02, observers=[seen])
    decision = await asyncio.wait_for(limiter.hit("user:1", "5/minute"), timeout=5)
    assert decision.allowed  # the default is to let the request through
    assert store.abandoned == 1
    assert [type(event.error) for event in seen.errors] == [TimeoutError]
    assert seen.outcomes == ["allow"]


async def test_giving_up_follows_the_policy_for_a_failed_store() -> None:
    denying = Limiter(HungStore(), store_timeout=0.02, on_store_error="deny")
    assert not (await denying.hit("user:1", "5/minute")).allowed
    raising = Limiter(HungStore(), store_timeout=0.02, on_store_error="raise")
    with pytest.raises(TimeoutError):
        await raising.hit("user:1", "5/minute")


class Entered(Exception):  # noqa: N818 - a signal for one test, not an error
    """Raised in place of starting a timeout, to show that one was asked for."""


def no_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(delay: float | None) -> None:
        raise Entered(delay)

    monkeypatch.setattr("paceapi.ratelimit._guard.asyncio.timeout", refuse)


async def test_without_a_timeout_no_timer_is_started(monkeypatch: pytest.MonkeyPatch) -> None:
    no_timeouts(monkeypatch)
    store = Switchable()
    limiter = Limiter(store, store_timeout=None, on_store_error="raise")
    assert (await limiter.hit("user:1", "5/minute")).allowed
    timed = Limiter(Switchable(), store_timeout=0.5, on_store_error="raise")
    with pytest.raises(Entered):
        await timed.hit("user:1", "5/minute")


async def test_the_memory_store_is_never_timed(monkeypatch: pytest.MonkeyPatch) -> None:
    # It answers without waiting for anything, so a timer would be cost for nothing. It also
    # keeps a limiter on the memory store free of anything that needs asyncio.
    no_timeouts(monkeypatch)
    for limiter in (
        Limiter(on_store_error="raise"),
        Limiter(MemoryStore(), on_store_error="raise"),
    ):
        assert (await limiter.hit("user:1", "5/minute")).allowed


async def test_a_cancelled_request_is_not_a_store_failure() -> None:
    store, seen = Switchable(), Seen()
    store.gate = asyncio.Event()
    limiter = Limiter(store, observers=[seen])
    request = asyncio.ensure_future(limiter.hit("user:1", "5/minute"))
    await asyncio.sleep(0.01)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert seen.errors == []
    # Nothing is held against the store: the next requests all go to it together. If it
    # were in doubt, one would go and the rest would be let through uncounted.
    together = [asyncio.ensure_future(limiter.hit("user:1", "5/minute")) for _ in range(5)]
    await asyncio.sleep(0.01)
    assert store.calls == 6
    store.gate.set()
    assert sum(decision.allowed for decision in await asyncio.gather(*together)) == 5


def test_a_store_gets_one_second_unless_told_otherwise() -> None:
    assert inspect.signature(Limiter).parameters["store_timeout"].default == 1.0
    assert inspect.signature(Limiter).parameters["store_cooldown"].default == 1.0


@pytest.mark.parametrize("value", [0, -1, 0.0, float("nan"), float("inf")])
def test_a_length_of_time_that_makes_no_sense_is_refused(value: float) -> None:
    with pytest.raises(ValueError, match="store_timeout"):
        Limiter(store_timeout=value)
    with pytest.raises(ValueError, match="store_cooldown"):
        Limiter(store_cooldown=value)


@pytest.mark.parametrize("value", ["1", True])
def test_a_length_of_time_that_is_not_a_number_is_refused(value: object) -> None:
    # cast: values the type checker would reject, as untyped code can still pass them.
    with pytest.raises(TypeError, match="store_timeout"):
        Limiter(store_timeout=cast("float", value))


# A store that fails


def failing(**options: object) -> tuple[Limiter, Switchable, FrozenClock, Seen]:
    """A limiter whose store has just gone down, on a clock the test controls."""
    store, clock, seen = Switchable(), FrozenClock(), Seen()
    store.down = True
    limiter = Limiter(
        store,
        clock=clock,
        observers=[seen],
        on_store_error=cast("StoreErrorPolicy", options.get("on_store_error", "allow")),
        store_cooldown=cast("float | None", options.get("store_cooldown", 5.0)),
        fallback=cast("MemoryStore | None", options.get("fallback")),
    )
    return limiter, store, clock, seen


async def test_one_failure_alone_costs_the_limiter_almost_nothing() -> None:
    # A single error must not open the limiter for everyone for a whole pause.
    store, clock = Switchable(), FrozenClock()
    store.fail_next = 1
    limiter = Limiter(store, clock=clock, store_cooldown=5.0)
    assert (await limiter.hit("user:1", "2/minute")).allowed  # the failure: let through
    taken = [await limiter.hit("user:1", "2/minute") for _ in range(3)]
    assert [decision.allowed for decision in taken] == [True, True, False]  # counted again
    assert store.calls == 4


async def test_a_store_that_fails_twice_running_is_left_alone_for_a_while() -> None:
    limiter, store, clock, seen = failing()
    await limiter.hit("user:1", "5/minute")
    await limiter.hit("user:1", "5/minute")  # this one found out it is really down
    assert (store.calls, len(seen.errors)) == (2, 2)
    clock.advance(4.9)
    later = [await limiter.hit("user:1", "5/minute") for _ in range(3)]
    assert all(decision.allowed for decision in later)
    assert (store.calls, len(seen.errors)) == (2, 2)  # not tried, so nothing new went wrong


async def test_requests_that_skip_the_store_follow_the_policy_too() -> None:
    denying, store, _, _ = failing(on_store_error="deny")
    assert [(await denying.hit("user:1", "5/minute")).allowed for _ in range(5)] == [False] * 5
    assert store.calls == 2


async def test_with_raise_a_skipped_request_gets_an_error_of_its_own() -> None:
    raising, store, _, seen = failing(on_store_error="raise")
    for _ in range(2):
        with pytest.raises(RuntimeError, match="store is down"):
            await raising.hit("user:1", "5/minute")
    skipped: list[StoreUnavailableError] = []
    for _ in range(50):
        with pytest.raises(StoreUnavailableError, match="left alone") as caught:
            await raising.hit("user:1", "5/minute")
        skipped.append(caught.value)
    assert (store.calls, len(seen.errors)) == (2, 2)
    assert len({id(error) for error in skipped}) == 50
    assert isinstance(skipped[0], PaceError)
    cause = skipped[-1].__cause__
    assert isinstance(cause, RuntimeError)
    # The store's error is never raised again, so its traceback stays as short as it was
    # and does not keep fifty requests alive.
    assert len(traceback.extract_tb(cause.__traceback__)) < 12
    assert len(traceback.extract_tb(skipped[-1].__traceback__)) < 12


async def test_the_store_is_tried_again_when_the_pause_is_over() -> None:
    limiter, store, clock, seen = failing()
    await limiter.hit("user:1", "5/minute")
    await limiter.hit("user:1", "5/minute")
    clock.advance(5)
    await limiter.hit("user:1", "5/minute")
    assert (store.calls, len(seen.errors)) == (3, 3)  # still down, so the pause starts again
    await limiter.hit("user:1", "5/minute")
    assert store.calls == 3


async def test_only_one_request_at_a_time_finds_out_whether_the_store_is_back() -> None:
    limiter, store, clock, _ = failing()
    await limiter.hit("user:1", "5/minute")
    store.gate = asyncio.Event()  # the store is slow to say it is still down
    waiting = [asyncio.ensure_future(limiter.hit("user:1", "5/minute")) for _ in range(20)]
    await asyncio.sleep(0.01)
    assert sum(request.done() for request in waiting) == 19  # nobody else waited for it
    # The one that is finding out takes longer than a whole pause. Still nobody joins it.
    clock.advance(60)
    more = [asyncio.ensure_future(limiter.hit("user:1", "5/minute")) for _ in range(20)]
    await asyncio.sleep(0.01)
    assert all(request.done() for request in more)
    store.gate.set()
    assert all(decision.allowed for decision in await asyncio.gather(*waiting, *more))
    assert store.calls == 2


async def test_a_request_cancelled_while_finding_out_does_not_leave_the_store_shut_out() -> None:
    limiter, store, _, _ = failing()
    await limiter.hit("user:1", "5/minute")
    store.gate = asyncio.Event()
    finding_out = asyncio.ensure_future(limiter.hit("user:1", "5/minute"))
    await asyncio.sleep(0.01)
    finding_out.cancel()
    with pytest.raises(asyncio.CancelledError):
        await finding_out
    store.gate, store.down = None, False
    assert [(await limiter.hit("user:1", "1/minute")).allowed for _ in range(2)] == [True, False]
    assert store.calls == 4


async def test_a_store_that_is_back_is_used_again_straight_away() -> None:
    limiter, store, clock, seen = failing()
    await limiter.hit("user:1", "2/minute")
    await limiter.hit("user:1", "2/minute")
    store.down = False
    clock.advance(5)
    taken = [await limiter.hit("user:1", "2/minute") for _ in range(3)]
    assert [decision.allowed for decision in taken] == [True, True, False]
    assert store.calls == 5
    assert len(seen.decisions) == 3


async def test_the_pause_can_be_turned_off() -> None:
    limiter, store, _, seen = failing(store_cooldown=None)
    for _ in range(4):
        await limiter.hit("user:1", "5/minute")
    assert (store.calls, len(seen.errors)) == (4, 4)


async def test_without_a_clock_the_pause_runs_on_real_time_and_ends() -> None:
    store = Switchable()
    store.down = True
    limiter = Limiter(store, store_cooldown=0.05)
    for _ in range(4):
        await limiter.hit("user:1", "5/minute")
    assert store.calls == 2
    await asyncio.sleep(0.08)
    await limiter.hit("user:1", "5/minute")
    assert store.calls == 3


async def test_a_clock_that_is_set_back_cannot_stretch_the_pause() -> None:
    store, hands = Switchable(), Hands()
    store.down = True
    limiter = Limiter(store, clock=hands, store_cooldown=5.0)
    await limiter.hit("user:1", "5/minute")
    await limiter.hit("user:1", "5/minute")
    hands.time -= 3600  # the wall clock was corrected by an hour
    await limiter.hit("user:1", "5/minute")
    assert store.calls == 3  # tried, where it would otherwise wait an hour and five seconds


async def test_a_stores_error_reaches_the_observer_as_it_was_raised() -> None:
    limiter, _, _, seen = failing()
    await limiter.hit("user:1", "5/minute")
    error = seen.errors[0].error
    assert isinstance(error.__context__, ConnectionRefusedError)
    assert error.__cause__ is None
    assert not error.__suppress_context__
    assert "Connection refused" in "".join(traceback.format_exception(error))


# Somewhere else to count


async def test_a_fallback_store_keeps_limiting_while_the_first_is_down() -> None:
    limiter, store, _, seen = failing(fallback=MemoryStore())
    taken = [await limiter.hit("user:1", "3/minute") for _ in range(4)]
    assert [decision.allowed for decision in taken] == [True, True, True, False]
    assert store.calls == 2  # then the first store is left alone
    assert [(type(event.error), event.outcome) for event in seen.errors] == [
        (RuntimeError, "fallback"),
        (RuntimeError, "fallback"),
    ]
    assert len(seen.decisions) == 4  # counted for real, so observers hear of each


async def test_the_first_store_takes_over_again_when_it_is_back() -> None:
    fallback = MemoryStore()
    limiter, store, clock, _ = failing(fallback=fallback)
    assert [(await limiter.hit("user:1", "2/minute")).allowed for _ in range(3)] == [
        True,
        True,
        False,
    ]
    store.down = False
    clock.advance(5)
    again = [await limiter.hit("user:1", "2/minute") for _ in range(3)]
    assert [decision.allowed for decision in again] == [True, True, False]  # its own fresh count
    assert store.calls == 5
    assert len(fallback) == 1  # what the fallback counted is left to expire by itself


@pytest.mark.parametrize(("policy", "allowed"), [("allow", True), ("deny", False)])
async def test_a_fallback_that_fails_too_leaves_it_to_the_policy(
    policy: StoreErrorPolicy, *, allowed: bool
) -> None:
    second = Switchable()
    second.down = True
    limiter, store, _, seen = failing(fallback=second, on_store_error=policy)
    taken = [await limiter.hit("user:1", "2/minute") for _ in range(5)]
    assert [decision.allowed for decision in taken] == [allowed] * 5
    assert (store.calls, second.calls) == (2, 2)  # each is left alone after failing twice
    # No request was counted anywhere, and no event says that one was.
    assert seen.outcomes == [policy] * 4


async def test_with_raise_and_both_stores_down_the_last_error_is_raised_untouched() -> None:
    second = Switchable()
    second.down = True
    limiter, _, _, _ = failing(fallback=second, on_store_error="raise")
    with pytest.raises(RuntimeError, match="store is down") as caught:
        await limiter.hit("user:1", "2/minute")
    assert isinstance(caught.value.__context__, ConnectionRefusedError)
    assert not caught.value.__suppress_context__
    assert any("first store" in note for note in caught.value.__notes__)


async def test_with_raise_a_fallback_that_fails_later_raises_its_own_error() -> None:
    second = Switchable()
    limiter, _, _, seen = failing(fallback=second, on_store_error="raise")
    await limiter.hit("user:1", "5/minute")
    await limiter.hit("user:1", "5/minute")  # the first store is now being left alone
    second.down = True
    with pytest.raises(RuntimeError, match="store is down") as caught:
        await limiter.hit("user:1", "5/minute")
    assert not hasattr(caught.value, "__notes__")  # the first store did not fail just now
    assert seen.outcomes == ["fallback", "fallback", "raise"]


async def test_a_fallback_that_hangs_is_given_up_on_as_well() -> None:
    store, seen = Switchable(), Seen()
    store.down = True
    limiter = Limiter(store, fallback=HungStore(), store_timeout=0.02, observers=[seen])
    decision = await asyncio.wait_for(limiter.hit("user:1", "2/minute"), timeout=5)
    assert decision.allowed
    assert [type(event.error) for event in seen.errors] == [RuntimeError, TimeoutError]
    assert seen.outcomes == ["allow", "allow"]


async def test_a_fallback_is_not_touched_while_the_first_store_works() -> None:
    fallback = MemoryStore()
    limiter = Limiter(Switchable(), fallback=fallback)
    assert (await limiter.hit("user:1", "2/minute")).allowed
    assert len(fallback) == 0


def test_a_fallback_must_be_a_store_and_not_a_class() -> None:
    with pytest.raises(TypeError, match=r"fallback must be an instance.*MemoryStore\(\)"):
        Limiter(fallback=cast("MemoryStore", MemoryStore))


# What the log says


@pytest.fixture
def uptime(monkeypatch: pytest.MonkeyPatch) -> Hands:
    """The clock that paces the log, in the test's hands."""
    hands = Hands()
    monkeypatch.setattr("paceapi.ratelimit._reporting.monotonic", hands.now)
    return hands


async def test_the_log_says_when_the_fallback_is_counting(
    caplog: pytest.LogCaptureFixture, uptime: Hands
) -> None:
    limiter, _, _, _ = failing(fallback=MemoryStore())
    with caplog.at_level(logging.INFO, logger="paceapi"):
        for _ in range(3):
            await limiter.hit("user:1", "5/minute")
    assert [record.levelname for record in caplog.records] == ["ERROR"]
    assert "counted by the fallback store" in caplog.records[0].getMessage()


async def test_the_log_says_so_when_the_fallback_fails_as_well(
    caplog: pytest.LogCaptureFixture, uptime: Hands
) -> None:
    second = Switchable()
    second.down = True
    limiter, _, _, _ = failing(fallback=second, store_cooldown=None)
    with caplog.at_level(logging.INFO, logger="paceapi"):
        for _ in range(5):
            await limiter.hit("user:1", "5/minute")
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 2  # one line for each store, however many requests there were
    assert "fallback" not in messages[0]
    assert "allowed" in messages[0]  # nothing is being counted, and the log does not say it is
    assert "fallback rate-limit store failed" in messages[1]


async def test_recovery_means_the_first_store_and_not_the_fallback(
    caplog: pytest.LogCaptureFixture, uptime: Hands
) -> None:
    limiter, store, clock, _ = failing(fallback=MemoryStore(), store_cooldown=None)
    with caplog.at_level(logging.INFO, logger="paceapi"):
        await limiter.hit("user:1", "100/minute")
        store.down = True
        uptime.time += 120
        await limiter.hit("user:1", "100/minute")  # the fallback counted this one
        assert "recovered" not in caplog.text
        store.down = False
        clock.advance(1)
        uptime.time += 120
        await limiter.hit("user:1", "100/minute")
    assert caplog.records[-1].getMessage() == "The rate-limit store has recovered."
