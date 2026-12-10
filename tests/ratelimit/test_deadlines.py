"""A request stopped by its own deadline while the store was being asked."""

import asyncio
import logging

import pytest

from paceapi import Limiter
from paceapi._deadlines import given, under
from tests.ratelimit.failing import HungStore, Seen, Switchable

pytestmark = pytest.mark.anyio


def passed() -> bool:
    """Whether a deadline this task runs under has passed just now."""
    return given() is not None


async def under_a_deadline(limiter: Limiter, seconds: float) -> None:
    async with asyncio.timeout(seconds) as running:
        with under(running):
            await limiter.hit("user:1", "5/minute")


async def stopped_at_the_store(limiter: Limiter) -> None:
    """Ask a limiter under a deadline that passes while its store is being asked."""
    with pytest.raises(TimeoutError):
        await under_a_deadline(limiter, 0.01)


async def test_a_deadline_that_passes_at_the_store_counts_against_the_store(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A deadline shorter than the store's own timeout. Were these cancellations to say
    # nothing, a store that has hung would be asked by every request for ever.
    store, seen = HungStore(), Seen()
    limiter = Limiter(store, store_timeout=30, store_cooldown=30, observers=[seen])
    with caplog.at_level(logging.ERROR, logger="paceapi"):
        for _ in range(3):
            await stopped_at_the_store(limiter)
    assert store.calls == 3
    assert [type(event.error) for event in seen.errors] == [TimeoutError] * 3
    assert [event.outcome for event in seen.errors] == ["raise"] * 3
    assert "deadline passed while the store was being asked" in str(seen.errors[0].error)
    logged = [record.getMessage() for record in caplog.records]
    assert len(logged) == 1  # once, as any outage is
    assert "rate-limit store failed; requests are being stopped by their deadline" in logged[0]
    # The store is in doubt now: one request finds out, and the rest are not kept waiting.
    finding_out = asyncio.ensure_future(limiter.hit("user:1", "5/minute"))
    await asyncio.sleep(0.01)
    assert store.calls == 4
    decisions = [await limiter.hit("user:1", "5/minute") for _ in range(5)]
    assert all(decision.allowed for decision in decisions)
    assert store.calls == 4  # none of them was sent to it
    finding_out.cancel()
    with pytest.raises(asyncio.CancelledError):
        await finding_out


async def test_a_request_that_is_cancelled_under_a_deadline_that_has_not_passed_says_nothing() -> (
    None
):
    store, seen = HungStore(), Seen()
    limiter = Limiter(store, store_timeout=30, observers=[seen])

    for _ in range(3):
        request = asyncio.ensure_future(under_a_deadline(limiter, 30))
        await asyncio.sleep(0.01)
        request.cancel()  # its client went away
        with pytest.raises(asyncio.CancelledError):
            await request
    assert seen.errors == []
    together = [asyncio.ensure_future(limiter.hit("user:1", "5/minute")) for _ in range(3)]
    await asyncio.sleep(0.01)
    assert store.calls == 6  # all three were sent to the store: it is not in doubt
    for asked in together:
        asked.cancel()
    await asyncio.gather(*together, return_exceptions=True)


async def test_a_deadline_is_known_to_have_passed_only_inside_it_and_once_it_has() -> None:
    noted: list[bool] = [passed()]

    async def waiting_under(seconds: float) -> None:
        async with asyncio.timeout(seconds) as inner:
            with under(inner):
                try:
                    await asyncio.Event().wait()
                finally:
                    noted.append(passed())  # while it is being unwound

    async with asyncio.timeout(30) as outer:
        with under(outer):
            noted.append(passed())
            with pytest.raises(TimeoutError):
                await waiting_under(0.01)
            noted.append(passed())  # the outer one has not
    noted.append(passed())
    assert noted == [False, False, True, False, False]


async def test_a_deadline_further_out_is_known_to_have_passed_as_well() -> None:
    noted: list[bool] = []

    async def waiting_under_a_long_one() -> None:
        async with asyncio.timeout(30) as inner:
            with under(inner):
                try:
                    await asyncio.Event().wait()
                finally:
                    noted.append(passed())  # stopped by the one outside this

    async def under_a_short_one() -> None:
        async with asyncio.timeout(0.01) as outer:
            with under(outer):
                await waiting_under_a_long_one()

    with pytest.raises(TimeoutError):
        await under_a_short_one()
    assert noted == [True]


async def test_a_warning_about_a_store_does_not_keep_an_error_about_it_out_of_the_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Allowed while the store refuses, which is a warning. Then stopped at a store that
    # hangs, which is an error, and is not held back for the rest of the warning's minute.
    store = Switchable()
    store.down = True
    limiter = Limiter(store, store_timeout=30, store_cooldown=None)
    with caplog.at_level(logging.INFO, logger="paceapi"):
        assert (await limiter.hit("user:1", "5/minute")).allowed
        store.down, store.gate = False, asyncio.Event()
        await stopped_at_the_store(limiter)
    assert [record.levelname for record in caplog.records] == ["WARNING", "ERROR"]
    assert "stopped by their deadline" in caplog.records[1].getMessage()


async def test_a_deadline_that_passes_at_the_fallback_is_held_against_the_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    down, hung, seen = Switchable(), HungStore(), Seen()
    down.down = True
    limiter = Limiter(down, fallback=hung, store_timeout=30, observers=[seen])
    with caplog.at_level(logging.ERROR, logger="paceapi"):
        await stopped_at_the_store(limiter)
    # What the first store raised is told as well, though the request went no further.
    told = [str(event.error) for event in seen.errors]
    assert "store is down" in told
    assert any("deadline passed while the store was being asked" in said for said in told)
    assert seen.outcomes == ["raise", "raise"]
    assert hung.calls == 1
    logged = [record.getMessage() for record in caplog.records]
    assert any("fallback rate-limit store failed as well" in line for line in logged)
