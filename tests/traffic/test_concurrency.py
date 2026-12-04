"""So many requests in flight at once, and no more: the counting of places."""

import asyncio
import random

import pytest

from paceapi.traffic.concurrency import ConcurrencyLimit, Slot

pytestmark = pytest.mark.anyio


async def waiting(limit: ConcurrencyLimit, key: str | None = None) -> "asyncio.Task[Slot | None]":
    """Start someone waiting for a place, and come back once they are in line."""
    task = asyncio.create_task(limit.acquire(key))
    await asyncio.sleep(0)
    return task


async def test_there_are_as_many_places_as_the_limit_says_and_no_more() -> None:
    limit = ConcurrencyLimit(2)
    first, second = await limit.acquire(), await limit.acquire()
    assert first is not None
    assert second is not None
    assert await limit.acquire() is None
    assert limit.in_flight == 2
    first.release()
    assert limit.in_flight == 1
    assert await limit.acquire() is not None
    assert await limit.acquire() is None


async def test_each_key_has_places_of_its_own() -> None:
    limit = ConcurrencyLimit(1)
    ada, grace = await limit.acquire("ada"), await limit.acquire("grace")
    assert ada is not None
    assert grace is not None
    assert await limit.acquire("ada") is None
    assert await limit.acquire() is not None  # and so has a request that is nobody's
    assert limit.in_flight == 3
    ada.release()
    assert await limit.acquire("ada") is not None
    assert await limit.acquire("grace") is None


async def test_a_place_let_go_twice_is_let_go_once() -> None:
    limit = ConcurrencyLimit(1)
    place = await limit.acquire()
    assert place is not None
    place.release()
    place.release()
    assert limit.in_flight == 0
    assert await limit.acquire() is not None
    assert await limit.acquire() is None  # the second release did not make a place of its own


async def test_whoever_waits_is_given_the_next_place_in_the_order_they_came() -> None:
    limit = ConcurrencyLimit(1, wait=30)
    held = await limit.acquire()
    assert held is not None
    first, second = await waiting(limit), await waiting(limit)
    assert not first.done()
    held.release()
    place = await first
    assert place is not None
    assert not second.done()
    assert limit.in_flight == 1  # handed on, never free in between
    place.release()
    assert await second is not None


async def test_someone_who_arrives_does_not_go_ahead_of_those_who_wait() -> None:
    limit = ConcurrencyLimit(1, wait=30)
    held = await limit.acquire()
    assert held is not None
    in_line = await waiting(limit)
    held.release()  # handed to whoever is in line, before they have run
    arrived = await waiting(limit)
    assert (await in_line) is not None
    assert not arrived.done()
    arrived.cancel()


async def test_a_wait_is_only_so_long() -> None:
    limit = ConcurrencyLimit(1, wait=0.01)
    held = await limit.acquire()
    assert held is not None
    assert await limit.acquire() is None  # waited, and there was none
    assert limit.in_flight == 1
    held.release()
    assert limit.in_flight == 0
    assert await limit.acquire() is not None  # whoever gave up took no place with them


async def test_someone_who_stops_waiting_takes_no_place_with_them() -> None:
    limit = ConcurrencyLimit(1, wait=30)
    held = await limit.acquire()
    assert held is not None
    gone = await waiting(limit)
    gone.cancel()
    with pytest.raises(asyncio.CancelledError):
        await gone
    held.release()
    assert limit.in_flight == 0
    assert await limit.acquire() is not None


async def test_a_place_handed_to_someone_as_they_stop_waiting_is_given_back() -> None:
    # The place is theirs from the moment it is let go, before they have run again. If
    # they are cancelled in between, nobody else knows it was ever handed over.
    limit = ConcurrencyLimit(1, wait=30)
    held = await limit.acquire()
    assert held is not None
    gone, next_in_line = await waiting(limit), await waiting(limit)
    held.release()
    gone.cancel()
    with pytest.raises(asyncio.CancelledError):
        await gone
    place = await next_in_line  # it went on to whoever was next
    assert place is not None
    assert limit.in_flight == 1
    place.release()
    assert limit.in_flight == 0


async def test_a_place_handed_over_as_the_wait_runs_out_is_kept() -> None:
    # Timed out and handed a place in the same moment: the place is there, so it is used.
    limit = ConcurrencyLimit(1, wait=0.01)
    held = await limit.acquire()
    assert held is not None
    late = await waiting(limit)
    await asyncio.sleep(0.01)  # the wait is up, and its end is waiting to run
    held.release()
    place = await late
    if place is not None:
        place.release()
    assert limit.in_flight == 0
    assert await limit.acquire() is not None


async def test_whoever_stops_waiting_leaves_the_line_at_once() -> None:
    # One place held for a long while, and callers who give up one after another. Left
    # in line until the place is let go, they would be remembered without end.
    hurried, patient = ConcurrencyLimit(1, wait=0.001), ConcurrencyLimit(1, wait=30)
    held = [await hurried.acquire(), await patient.acquire()]
    for _ in range(5):
        assert await hurried.acquire() is None  # gave up when the wait ran out
        gone = await waiting(patient)
        gone.cancel()  # and gave up for a reason of their own
        with pytest.raises(asyncio.CancelledError):
            await gone
    for limit in (hurried, patient):
        assert len(vars(limit)["_pools"][None].waiting) == 0
    for place in held:
        assert place is not None
        place.release()


async def test_nothing_is_remembered_of_a_key_that_nobody_holds_or_waits_for() -> None:
    limit = ConcurrencyLimit(1, wait=0.001)
    for number in range(200):
        place = await limit.acquire(f"caller-{number}")
        assert place is not None
        assert await limit.acquire(f"caller-{number}") is None  # someone waited, and gave up
        place.release()
    assert limit.in_flight == 0
    assert vars(limit)["_pools"] == {}


@pytest.mark.parametrize("seed", range(5))
async def test_never_more_in_flight_than_the_limit_and_never_a_place_lost(seed: int) -> None:
    chance = random.Random(seed)  # noqa: S311 - a test's dice
    limit = ConcurrencyLimit(3, wait=0.003)
    inside: dict[str | None, int] = {}
    most = 0

    async def request(key: str | None, work: float) -> None:
        nonlocal most
        place = await limit.acquire(key)
        if place is None:
            return
        try:
            inside[key] = inside.get(key, 0) + 1
            most = max(most, inside[key])
            await asyncio.sleep(work)
        finally:
            inside[key] -= 1
            place.release()

    tasks = [
        asyncio.create_task(request(chance.choice([None, "ada", "grace"]), chance.random() * 0.004))
        for _ in range(300)
    ]
    loop = asyncio.get_running_loop()
    for task in chance.sample(tasks, 100):  # stopped at any moment, waiting or working
        loop.call_later(chance.random() * 0.008, task.cancel)
    await asyncio.gather(*tasks, return_exceptions=True)
    assert most == 3
    assert limit.in_flight == 0
    assert vars(limit)["_pools"] == {}
    for key in (None, "ada", "grace"):
        places = [await limit.acquire(key) for _ in range(4)]
        assert [place is not None for place in places] == [True, True, True, False]


async def test_switched_off_everyone_has_a_place_and_nothing_is_counted() -> None:
    limit = ConcurrencyLimit(1)
    on = [limit.enabled]
    held = await limit.acquire()
    assert held is not None
    with limit.disabled():
        on.append(limit.enabled)
        free = [await limit.acquire() for _ in range(3)]
        assert all(place is not None for place in free)
        assert limit.in_flight == 1  # the one taken while it was on
    on.append(limit.enabled)
    assert on == [True, False, True]
    for place in free:
        assert place is not None
        place.release()  # which holds nothing, and frees nothing
    assert limit.in_flight == 1
    assert await limit.acquire() is None
    off = ConcurrencyLimit(1, enabled=False)
    assert [await off.acquire() is not None for _ in range(2)] == [True, True]
    off.enabled = True
    assert await off.acquire() is not None
    assert await off.acquire() is None


def test_a_limit_says_what_it_was_given() -> None:
    limit = ConcurrencyLimit(10, wait=0.5, retry_after=3)
    assert (limit.limit, limit.wait, limit.retry_after) == (10, 0.5, 3.0)
    assert repr(limit) == "ConcurrencyLimit(10, wait=0.5)"
    assert repr(ConcurrencyLimit(2)) == "ConcurrencyLimit(2)"


@pytest.mark.parametrize(
    ("args", "options", "message"),
    [
        ((0,), {}, "limit must be a whole number, at least 1"),
        ((1.5,), {}, "limit must be a whole number, at least 1"),
        ((True,), {}, "limit must be a whole number, at least 1"),
        ((1,), {"wait": -1}, "wait must be a number of seconds, zero or more and finite"),
        ((1,), {"wait": float("inf")}, "wait must be a number of seconds, zero or more"),
        ((1,), {"wait": "1"}, "wait must be a number of seconds, zero or more and finite"),
        ((1,), {"wait": True}, "wait must be a number of seconds, zero or more and finite"),
        ((1,), {"retry_after": 0}, "retry_after must be a number of seconds, more than zero"),
        ((1,), {"retry_after": float("nan")}, "retry_after must be a number of seconds"),
        ((1,), {"retry_after": "1"}, "retry_after must be a number of seconds"),
        ((1,), {"enabled": "yes"}, "enabled must be True or False"),
    ],
)
def test_options_that_make_no_sense_are_refused(
    args: tuple[object, ...], options: dict[str, object], message: str
) -> None:
    with pytest.raises((TypeError, ValueError), match=message):
        ConcurrencyLimit(*args, **options)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


async def test_a_key_is_text() -> None:
    limit = ConcurrencyLimit(1)
    with pytest.raises(TypeError, match="A key must be text or None"):
        await limit.acquire(42)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize("given", ["10", 1.5, True])
def test_a_limit_of_the_wrong_kind_is_a_type_error(given: object) -> None:
    with pytest.raises(TypeError, match="limit must be a whole number"):
        ConcurrencyLimit(given)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def test_a_limit_of_nothing_is_a_value_error() -> None:
    with pytest.raises(ValueError, match="limit must be a whole number, at least 1"):
        ConcurrencyLimit(0)
