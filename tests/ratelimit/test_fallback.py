"""Somewhere else to count while the first store is failing, and what the log says."""

import asyncio
import logging
from collections.abc import Sequence
from typing import cast

import pytest

from paceapi import Decision, Limiter, MemoryStore
from paceapi.errors import StoreUnavailableError
from paceapi.policies import StoreErrorPolicy
from paceapi.stores.limiting import Bucket
from tests.ratelimit.failing import (
    FIRST_REST,
    Hands,
    HungStore,
    Seen,
    Switchable,
    failing,
    hit,
    left_alone,
)

pytestmark = pytest.mark.anyio


async def test_a_fallback_store_keeps_limiting_while_the_first_is_down() -> None:
    limiter, store, _, seen = failing(fallback=MemoryStore())
    taken = await hit(limiter, 6, "5/minute")
    assert [decision.allowed for decision in taken] == [True] * 5 + [False]
    assert store.calls == 4  # three failures and one finding out; then it is left alone
    assert [(type(event.error), event.outcome) for event in seen.failed] == [
        (RuntimeError, "fallback")
    ] * 4
    assert len(seen.decisions) == 6  # counted for real, so observers hear of each


async def test_the_first_store_takes_over_again_when_it_is_back() -> None:
    fallback = MemoryStore()
    limiter, store, clock, _ = failing(fallback=fallback)
    taken = await hit(limiter, 5, "4/minute")
    assert [decision.allowed for decision in taken] == [True] * 4 + [False]
    store.down = False
    clock.advance(FIRST_REST)
    again = await hit(limiter, 5, "4/minute")
    assert [decision.allowed for decision in again] == [True] * 4 + [False]  # its own fresh count
    assert store.calls == 9
    assert len(fallback) == 1  # what the fallback counted is left to expire by itself


@pytest.mark.parametrize(("policy", "allowed"), [("allow", True), ("deny", False)])
async def test_a_fallback_that_fails_too_leaves_it_to_the_policy(
    policy: StoreErrorPolicy, *, allowed: bool
) -> None:
    second = Switchable()
    second.down = True
    limiter, store, _, seen = failing(fallback=second, on_store_error=policy)
    taken = await hit(limiter, 7, "2/minute")
    assert [decision.allowed for decision in taken] == [allowed] * 7
    assert (store.calls, second.calls) == (4, 4)  # each is left alone in its own right
    # No request was counted anywhere, and no event says that one was. Four requests
    # asked both stores, and three asked neither.
    assert seen.outcomes == [policy] * 14
    assert len(seen.failed) == 8


async def test_with_raise_and_both_stores_down_the_fallbacks_error_is_raised() -> None:
    second = Switchable()
    second.down = True
    limiter, _, _, _ = failing(fallback=second, on_store_error="raise")
    with pytest.raises(RuntimeError, match="store is down") as caught:
        await limiter.hit("user:1", "2/minute")
    assert isinstance(caught.value.__context__, ConnectionRefusedError)
    assert not caught.value.__suppress_context__
    assert any("first store" in note for note in caught.value.__notes__)


class Stuck:
    """A store that raises the very same exception object every time."""

    def __init__(self) -> None:
        self.error = RuntimeError("the fallback is down")

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        raise self.error


async def test_the_note_about_the_first_store_is_added_only_once() -> None:
    stuck = Stuck()
    limiter, _, _, _ = failing(fallback=stuck, on_store_error="raise", store_cooldown=None)
    for _ in range(5):
        with pytest.raises(RuntimeError, match="the fallback is down"):
            await limiter.hit("user:1", "2/minute")
    assert len(stuck.error.__notes__) == 1


async def test_with_raise_a_fallback_that_fails_later_raises_its_own_error() -> None:
    second = Switchable()
    limiter, _, _, seen = failing(fallback=second, on_store_error="raise")
    await left_alone(limiter)  # the fallback counted these, and the first store is now left alone
    second.down = True
    with pytest.raises(RuntimeError, match="store is down") as caught:
        await limiter.hit("user:1", "5/minute")
    assert not hasattr(caught.value, "__notes__")  # the first store did not fail just now
    # The first store was not asked by then, and the fallback failed when it was.
    assert [(event.asked, event.outcome) for event in seen.errors] == [(True, "fallback")] * 4 + [
        (False, "raise"),
        (True, "raise"),
    ]


async def test_with_raise_and_both_stores_left_alone_the_cause_is_the_first_stores_failure() -> (
    None
):
    second = Switchable()
    second.down = True
    limiter, _, _, seen = failing(fallback=second, on_store_error="raise")
    for _ in range(4):
        with pytest.raises(RuntimeError):
            await limiter.hit("user:1", "5/minute")
    with pytest.raises(StoreUnavailableError) as caught:
        await limiter.hit("user:1", "5/minute")
    first_stores, fallbacks = seen.errors[-2].error, seen.errors[-1].error
    assert first_stores is not fallbacks
    assert caught.value.__cause__ is first_stores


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


async def test_with_raise_nothing_is_logged_because_the_caller_has_the_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    limiter, _, _, _ = failing(on_store_error="raise")
    with caplog.at_level(logging.INFO, logger="paceapi"), pytest.raises(RuntimeError):
        await limiter.hit("user:1", "5/minute")
    assert caplog.records == []


async def test_the_log_says_when_the_fallback_is_counting(
    caplog: pytest.LogCaptureFixture, uptime: Hands
) -> None:
    limiter, _, _, _ = failing(fallback=MemoryStore())
    with caplog.at_level(logging.INFO, logger="paceapi"):
        await hit(limiter, 6)
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert "counted by the fallback store" in caplog.records[0].getMessage()


async def test_the_log_says_so_when_the_fallback_fails_as_well(
    caplog: pytest.LogCaptureFixture, uptime: Hands
) -> None:
    second = Switchable()
    second.down = True
    limiter, _, _, _ = failing(fallback=second, store_cooldown=None)
    with caplog.at_level(logging.INFO, logger="paceapi"):
        await hit(limiter, 5)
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


async def test_recovery_is_timed_from_the_first_stores_own_last_failure(
    caplog: pytest.LogCaptureFixture, uptime: Hands
) -> None:
    second = Switchable()
    limiter, store, clock, _ = failing(fallback=second)
    with caplog.at_level(logging.INFO, logger="paceapi"):
        await left_alone(limiter)  # the first store's last failure, at this moment
        uptime.time += 50
        second.down = True
        await hit(limiter, 1)  # only the fallback fails here: the first store is not tried
        store.down = second.down = False
        clock.advance(FIRST_REST)
        uptime.time += 20
        await hit(limiter, 1)  # the first store answers, 70 seconds after it last failed
    assert caplog.records[-1].getMessage() == "The rate-limit store has recovered."


async def test_after_a_recovery_a_fallback_that_fails_again_is_logged_at_once(
    caplog: pytest.LogCaptureFixture, uptime: Hands
) -> None:
    # Its failure was last logged less than a minute ago, in an outage that is over.
    # This is a new one, and the first line of a new outage is not held back.
    second = Switchable()
    limiter, store, clock, _ = failing(fallback=second)
    with caplog.at_level(logging.INFO, logger="paceapi"):
        await left_alone(limiter)
        uptime.time += 50
        second.down = True
        await hit(limiter, 1)  # the fallback's failure is logged here
        store.down = second.down = False
        clock.advance(FIRST_REST)
        uptime.time += 20
        await hit(limiter, 1)
        assert caplog.records[-1].getMessage() == "The rate-limit store has recovered."
        caplog.clear()
        uptime.time += 1
        store.down = second.down = True
        await hit(limiter, 1)
    said = [record.getMessage() for record in caplog.records]
    assert [line.split(";")[0] for line in said] == [
        "The rate-limit store failed",
        "The fallback rate-limit store failed as well",
    ]
