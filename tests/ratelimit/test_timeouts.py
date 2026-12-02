"""A store that takes too long, and what does and does not count as taking too long."""

import asyncio
import inspect
import time
from collections.abc import Sequence
from typing import cast

import pytest

from paceapi import Decision, Limiter, MemoryStore
from paceapi.stores.limiting import Bucket
from tests.ratelimit.failing import HungStore, Queued, Seen, Switchable
from tests.ratelimit.loops import Stepped, run, turns

pytestmark = pytest.mark.anyio


class Prompt:
    """A store that answers after a moment, as one a network away does."""

    def __init__(self, after: float) -> None:
        self.inner = MemoryStore()
        self.after = after

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        await asyncio.sleep(self.after)
        return await self.inner.apply(buckets, cost=cost, force=force, now=now)


class Stepping:
    """A store that needs the loop to come round so many times before it answers."""

    def __init__(self, turns: int) -> None:
        self.inner = MemoryStore()
        self.turns = turns

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        for _ in range(self.turns):
            await asyncio.sleep(0)
        return await self.inner.apply(buckets, cost=cost, force=force, now=now)


async def test_a_store_that_hangs_is_given_up_on() -> None:
    store, seen = HungStore(), Seen()
    limiter = Limiter(store, store_timeout=0.02, observers=[seen])
    loop = asyncio.get_running_loop()
    started = loop.time()
    decision = await asyncio.wait_for(limiter.hit("user:1", "5/minute"), timeout=5)
    assert loop.time() - started > 0.015  # it was given the time it was promised
    assert decision.allowed  # the default is to let the request through
    assert store.abandoned == 1
    assert [type(event.error) for event in seen.errors] == [TimeoutError]
    assert seen.outcomes == ["allow"]


async def test_giving_up_follows_the_policy_for_a_failed_store() -> None:
    denying = Limiter(HungStore(), store_timeout=0.02, on_store_error="deny")
    assert not (await denying.hit("user:1", "5/minute")).allowed
    raising = Limiter(HungStore(), store_timeout=0.02, on_store_error="raise")
    with pytest.raises(TimeoutError, match=r"did not answer in time \(store_timeout=0\.02\)"):
        await raising.hit("user:1", "5/minute")


async def test_a_timeout_of_the_stores_own_is_passed_on_as_it_is() -> None:
    class Impatient:
        async def apply(
            self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
        ) -> list[Decision]:
            msg = "the server said so"
            raise TimeoutError(msg)

    limiter = Limiter(Impatient(), on_store_error="raise")
    with pytest.raises(TimeoutError, match="the server said so"):
        await limiter.hit("user:1", "5/minute")


async def test_a_call_that_answers_late_but_in_time_is_waited_for() -> None:
    limiter = Limiter(Prompt(0.06), store_timeout=0.1, on_store_error="raise")
    assert (await limiter.hit("user:1", "5/minute")).remaining == 4


async def test_a_call_that_is_over_leaves_no_timer_running() -> None:
    problems: list[object] = []
    loop = asyncio.get_running_loop()
    before = loop.get_exception_handler()
    loop.set_exception_handler(lambda _, context: problems.append(context))
    try:
        limiter = Limiter(Switchable(), store_timeout=0.01)
        await limiter.hit("user:1", "5/minute")
        await asyncio.sleep(0.05)  # far longer than the time the call did not need
    finally:
        loop.set_exception_handler(before)
    assert problems == []


class Entered(Exception):  # noqa: N818 - a signal for one test, not an error
    """Raised in place of starting a timeout, to show that one was asked for."""


def no_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(delay: float | None) -> None:
        raise Entered(delay)

    monkeypatch.setattr("paceapi.ratelimit._timing.asyncio.timeout", refuse)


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


def test_where_asyncio_is_not_running_a_call_is_made_without_a_timer() -> None:
    # There is nothing to time a call with under another event loop. Trying anyway would
    # fail, and that failure would be taken for the store's, on every request.
    store, seen = Switchable(), Seen()
    limiter = Limiter(store, observers=[seen])
    request = limiter.hit("user:1", "5/minute")
    with pytest.raises(StopIteration) as finished:
        request.send(None)  # run it by hand: nothing in it has to wait
    decision = cast("Decision", finished.value.value)
    assert seen.errors == []
    assert (decision.allowed, decision.remaining) == (True, 4)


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


# What is not the store taking too long


async def test_a_loop_that_was_held_up_is_not_held_against_the_store() -> None:
    # The answer arrives after 10 ms, well inside the 50 ms allowed. Nobody reads it for
    # 200 ms, because something else has the event loop. That is not the store's doing.
    store, seen = Prompt(0.01), Seen()
    limiter = Limiter(store, store_timeout=0.05, observers=[seen])
    request = asyncio.ensure_future(limiter.hit("user:1", "5/minute"))
    await asyncio.sleep(0)  # the call is on its way
    time.sleep(0.2)  # noqa: ASYNC251 - holding the loop up is the point
    decision = await request
    assert seen.errors == []
    assert decision.remaining == 4  # counted, not let through uncounted


TICK = 1 / 32
"""One tick of a one-second timeout, which a float holds exactly."""


def test_a_call_is_given_up_on_when_its_time_is_up_and_not_before() -> None:
    async def scenario(loop: Stepped) -> None:
        limiter = Limiter(HungStore(), store_timeout=1.0, on_store_error="raise")
        request = asyncio.ensure_future(limiter.hit("user:1", "5/minute"))
        await turns()
        for _ in range(31):
            loop.now += TICK
            await turns()
        assert not request.done()  # thirty-one thirty-seconds of its second have gone
        loop.now += TICK
        await turns()
        assert isinstance(request.exception(), TimeoutError)

    run(scenario)


def test_a_loop_that_stood_still_costs_a_call_one_tick_of_its_time() -> None:
    async def scenario(loop: Stepped) -> None:
        limiter = Limiter(HungStore(), store_timeout=1.0, on_store_error="raise")
        request = asyncio.ensure_future(limiter.hit("user:1", "5/minute"))
        await turns()
        for _ in range(40):  # twenty ticks' worth of time, with the loop coming round twice a tick
            loop.now += TICK / 2
            await turns()
        loop.now += 5.0  # nothing ran for five seconds, five times the call's whole time
        await turns(50)  # and then the loop comes round often, as it does when catching up
        assert not request.done()
        for _ in range(10):
            loop.now += TICK
            await turns()
        assert not request.done()  # twenty, the stall, and ten more: one tick is still left
        loop.now += TICK
        await turns()
        assert isinstance(request.exception(), TimeoutError)

    run(scenario)


def test_a_tick_that_comes_a_little_late_does_not_push_the_rest_back() -> None:
    # Timers are always a little late. If each tick were timed from the one before, the
    # lateness would add up and a timeout would be longer than it says.
    async def scenario(loop: Stepped) -> None:
        limiter = Limiter(HungStore(), store_timeout=1.0, on_store_error="raise")
        request = asyncio.ensure_future(limiter.hit("user:1", "5/minute"))
        await turns()
        started = loop.now
        for tick in range(1, 33):
            late = TICK / 4 if tick % 2 else 0.0  # every other tick comes late
            loop.now = started + tick * TICK + late
            await turns()
        assert isinstance(request.exception(), TimeoutError)  # one second, to the tick

    run(scenario)


@pytest.mark.parametrize("early", [0.0005, 0.0156], ids=["short timers at once", "coarse clock"])
def test_a_loop_that_runs_timers_early_cannot_cut_a_call_short(early: float) -> None:
    # uvloop runs a timer of under half a millisecond at once, and a loop with a coarse
    # clock runs whatever is due within its next step. Ticks alone would then be used up
    # in a few turns of the loop, and a healthy store given up on.
    async def scenario(loop: Stepped) -> None:
        store, seen = Switchable(), Seen()
        store.gate = asyncio.Event()
        limiter = Limiter(store, store_timeout=0.01, observers=[seen])
        answered = asyncio.ensure_future(limiter.hit("user:1", "5/minute"))
        await turns(100)
        loop.now += 0.004
        await turns(100)
        assert not answered.done()  # 4 ms of its 10 ms have gone, whatever the ticks say
        store.gate.set()
        await turns()
        assert answered.result().remaining == 4
        assert seen.errors == []
        # A store that never answers is given its whole time as well, and then no more.
        hung = Limiter(HungStore(), store_timeout=0.01, on_store_error="raise")
        unanswered = asyncio.ensure_future(hung.hit("user:1", "5/minute"))
        await turns(100)
        for _ in range(9):
            loop.now += 0.001
            await turns(20)
        assert not unanswered.done()
        for _ in range(2):
            loop.now += 0.001
            await turns(20)
        assert isinstance(unanswered.exception(), TimeoutError)

    run(scenario, early=early)


def test_a_short_timeout_has_fewer_ticks_but_none_shorter_than_a_millisecond() -> None:
    async def scenario(loop: Stepped) -> None:
        limiter = Limiter(HungStore(), store_timeout=0.004, on_store_error="raise")
        request = asyncio.ensure_future(limiter.hit("user:1", "5/minute"))
        await turns()
        for _ in range(3):
            loop.now += 0.001
            await turns()
        assert not request.done()
        loop.now += 0.001
        await turns()
        assert isinstance(request.exception(), TimeoutError)

    run(scenario)


def test_a_last_tick_that_comes_a_moment_early_is_still_the_last() -> None:
    # Loops run a timer a hair before it is due. That must not cost a whole tick more.
    async def scenario(loop: Stepped) -> None:
        limiter = Limiter(HungStore(), store_timeout=0.004, on_store_error="raise")
        request = asyncio.ensure_future(limiter.hit("user:1", "5/minute"))
        await turns()
        for _ in range(4):
            loop.now += 0.00095
            await turns()
        assert isinstance(request.exception(), TimeoutError)

    run(scenario, early=0.0002)


async def hog() -> None:
    """Keep every turn of the loop busy for a few milliseconds."""
    while True:
        time.sleep(0.003)  # noqa: ASYNC251 - a busy loop is the point
        await asyncio.sleep(0)


async def test_on_a_busy_loop_a_call_gets_turns_of_the_loop_and_not_only_time() -> None:
    # Each turn of this loop takes 3 ms. A store that needs ten turns cannot answer within
    # 20 ms however fast it is, and giving up on it would say nothing about the store.
    busy = asyncio.ensure_future(hog())
    try:
        quick = Limiter(Stepping(10), store_timeout=0.02, on_store_error="raise")
        assert (await quick.hit("user:1", "5/minute")).remaining == 4
        # The patience is not endless: a store that needs far more turns is given up on.
        endless = Limiter(Stepping(100_000), store_timeout=0.02, on_store_error="raise")
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(endless.hit("user:1", "5/minute"), timeout=5)
    finally:
        busy.cancel()


async def test_time_spent_waiting_in_line_is_not_the_stores_time() -> None:
    # One call at a time and 30 ms each, so the last of six waits 150 ms for its turn.
    # Each is still answered well inside the 100 ms it has once its turn comes.
    store, seen = Queued(Prompt(0.03), room=1), Seen()
    limiter = Limiter(store, store_timeout=0.1, observers=[seen])
    taken = await asyncio.gather(*(limiter.hit("user:1", "100/minute") for _ in range(6)))
    assert seen.errors == []
    assert sorted(decision.remaining for decision in taken) == [94, 95, 96, 97, 98, 99]


async def test_requests_in_line_for_a_store_that_goes_down_do_not_each_wait_their_turn() -> None:
    hung, seen = HungStore(), Seen()
    store = Queued(hung, room=2)
    limiter = Limiter(store, store_timeout=0.05, store_cooldown=5.0, observers=[seen])
    loop = asyncio.get_running_loop()
    started = loop.time()
    taken = await asyncio.gather(*(limiter.hit(f"user:{n}", "5/minute") for n in range(40)))
    took = loop.time() - started
    assert all(decision.allowed for decision in taken)
    # Two calls time out, then two more, and the store is in doubt. The next one in line
    # finds out, and the other thirty-five are answered as soon as their turn comes round.
    # Had each waited out a timeout of its own, this would have taken a second.
    assert hung.calls == 5
    assert took < 0.5
    assert len(seen.failed) == 5
    assert len(seen.errors) == 40  # and the other thirty-five say they did not ask it
    # While the store is being left alone, a new request does not even join the line.
    late = asyncio.ensure_future(limiter.hit("user:late", "5/minute"))
    await asyncio.sleep(0)
    assert late.done()
    assert store.in_line == 0
    assert hung.calls == 5


async def test_nobody_joins_the_line_behind_the_request_that_is_finding_out() -> None:
    hung = HungStore()
    store = Queued(hung, room=1)
    limiter = Limiter(store, store_timeout=0.05, store_cooldown=5.0)
    for caller in range(3):
        await limiter.hit(f"user:{caller}", "5/minute")  # three timeouts: the store is in doubt
    finding_out = asyncio.ensure_future(limiter.hit("user:3", "5/minute"))
    await asyncio.sleep(0.01)
    assert hung.calls == 4  # it has the only place there is, and is waiting for its answer
    late = asyncio.ensure_future(limiter.hit("user:late", "5/minute"))
    await asyncio.sleep(0)
    assert late.done()  # answered without waiting for that place
    assert store.in_line == 0
    await finding_out
