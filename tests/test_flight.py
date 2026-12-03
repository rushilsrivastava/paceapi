"""Single-flight: one load at a time for each key."""

import asyncio
import contextvars
import gc
import logging

import pytest

from paceapi._flight import Flight

pytestmark = pytest.mark.anyio


class Loader:
    """A load that waits to be let go, and counts how often it was begun."""

    def __init__(self, result: object = "loaded") -> None:
        self.begun = 0
        self.cancelled = 0
        self.go = asyncio.Event()
        self.result = result

    async def __call__(self) -> object:
        self.begun += 1
        try:
            await self.go.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


async def started(count: int = 3) -> None:
    for _ in range(count):
        await asyncio.sleep(0)


async def test_everyone_who_asks_while_a_load_is_in_flight_gets_its_result() -> None:
    flight: Flight[str, object] = Flight()
    load = Loader()
    asking = [asyncio.create_task(flight.run("k", load)) for _ in range(10)]
    await started()
    assert len(flight) == 1
    load.go.set()
    results = await asyncio.gather(*asking)
    assert [value for value, _ in results] == ["loaded"] * 10
    assert [led for _, led in results] == [True] + [False] * 9
    assert load.begun == 1
    assert len(flight) == 0


async def test_each_key_has_a_load_of_its_own() -> None:
    flight: Flight[str, object] = Flight()
    one, other = Loader("one"), Loader("other")
    first = asyncio.create_task(flight.run("a", one))
    second = asyncio.create_task(flight.run("b", other))
    await started()
    assert len(flight) == 2
    one.go.set()
    other.go.set()
    assert await first == ("one", True)
    assert await second == ("other", True)


async def test_once_a_load_is_over_the_next_caller_loads_again() -> None:
    flight: Flight[str, object] = Flight()
    load = Loader()
    load.go.set()
    assert await flight.run("k", load) == ("loaded", True)
    assert await flight.run("k", load) == ("loaded", True)
    assert load.begun == 2


async def test_a_load_that_raises_is_raised_to_everyone_and_not_remembered() -> None:
    flight: Flight[str, object] = Flight()
    load = Loader(LookupError("no such row"))
    asking = [asyncio.create_task(flight.run("k", load)) for _ in range(3)]
    await started()
    load.go.set()
    results = await asyncio.gather(*asking, return_exceptions=True)
    assert [type(result) for result in results] == [LookupError] * 3
    assert load.begun == 1
    assert len(flight) == 0
    load.result = "loaded"
    assert await flight.run("k", load) == ("loaded", True)


async def test_a_caller_that_is_cancelled_leaves_the_others_their_result() -> None:
    flight: Flight[str, object] = Flight()
    load = Loader()
    first = asyncio.create_task(flight.run("k", load))
    await started()
    others = [asyncio.create_task(flight.run("k", load)) for _ in range(2)]
    await started()
    first.cancel()  # the one that began the load
    await started()
    assert load.cancelled == 0
    load.go.set()
    assert await asyncio.gather(*others) == [("loaded", False)] * 2
    with pytest.raises(asyncio.CancelledError):
        await first


async def test_when_everyone_is_cancelled_the_load_is_cancelled_too() -> None:
    flight: Flight[str, object] = Flight()
    load = Loader()
    asking = [asyncio.create_task(flight.run("k", load)) for _ in range(3)]
    await started()
    for task in asking:
        task.cancel()
    await asyncio.gather(*asking, return_exceptions=True)
    await started()
    assert load.cancelled == 1
    assert len(flight) == 0
    load.go.set()
    assert await flight.run("k", load) == ("loaded", True)  # and the key is free again


async def test_a_load_nobody_waited_for_to_fail_leaves_nothing_unretrieved(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A load that swallows its cancellation and then raises: nobody is left to be told.
    flight: Flight[str, object] = Flight()
    reached = asyncio.Event()

    async def stubborn() -> object:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            reached.set()
        msg = "failed after everyone had gone"
        raise RuntimeError(msg)

    asking = asyncio.create_task(flight.run("k", stubborn))
    await started()
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking
    await reached.wait()
    await started()
    assert len(flight) == 0
    with caplog.at_level(logging.ERROR, logger="asyncio"):
        del asking
        gc.collect()
    assert caplog.records == []


async def test_a_caller_cancelled_just_as_the_load_fails_leaves_nothing_unretrieved(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The load has failed and its error is on its way to the caller, who is cancelled
    # before it arrives. The error then reaches nobody, and must not be reported as lost.
    flight: Flight[str, object] = Flight()
    failing = asyncio.Event()

    async def load() -> object:
        await asyncio.sleep(0)
        failing.set()
        msg = "no such row"
        raise LookupError(msg)

    asking = asyncio.create_task(flight.run("k", load))
    await failing.wait()
    await asyncio.sleep(0)  # the load is over, and its caller has not yet been told
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking
    assert len(flight) == 0
    with caplog.at_level(logging.ERROR, logger="asyncio"):
        del asking
        gc.collect()
    assert caplog.records == []


async def test_a_caller_cancelled_the_moment_the_load_is_over_takes_nothing_from_it() -> None:
    flight: Flight[str, object] = Flight()
    over = asyncio.Event()

    async def load() -> object:
        over.set()
        return "loaded"

    cancelled = asyncio.create_task(flight.run("k", load))
    other = asyncio.create_task(flight.run("k", load))
    await over.wait()  # the load has returned, and neither caller has been told yet
    cancelled.cancel()
    assert await other == ("loaded", False)
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert len(flight) == 0


async def test_a_load_that_ends_cancelled_cancels_whoever_was_waiting_for_it() -> None:
    # Nobody cancelled the callers: the load gave up of its own accord, as one does
    # when something it was waiting on is cancelled. There is no result to hand out.
    flight: Flight[str, object] = Flight()

    async def load() -> object:
        await asyncio.sleep(0)
        raise asyncio.CancelledError

    asking = [asyncio.create_task(flight.run("k", load)) for _ in range(2)]
    done, _ = await asyncio.wait(asking)
    assert [task.cancelled() for task in done] == [True, True]
    assert len(flight) == 0


async def test_someone_who_asks_just_after_a_load_is_over_is_given_its_result() -> None:
    flight: Flight[str, object] = Flight()
    over = asyncio.Event()

    async def load() -> object:
        over.set()
        return "loaded"

    first = asyncio.create_task(flight.run("k", load))
    await over.wait()  # the load has returned, and nothing has been tidied away yet
    assert await flight.run("k", load) == ("loaded", False)
    assert await first == ("loaded", True)
    assert len(flight) == 0


async def test_a_load_that_fails_before_it_can_be_awaited_is_raised_to_its_caller() -> None:
    flight: Flight[str, object] = Flight()

    def broken() -> asyncio.Future[object]:
        msg = "could not even begin"
        raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="could not even begin"):
        await flight.run("k", broken)
    assert len(flight) == 0


WHO: contextvars.ContextVar[str] = contextvars.ContextVar("who", default="nobody")


async def test_a_load_runs_with_what_its_first_caller_had_set() -> None:
    who = WHO
    flight: Flight[str, object] = Flight()

    async def load() -> object:
        return who.get()

    who.set("the first caller")
    assert await flight.run("k", load) == ("the first caller", True)


async def test_whoever_asks_while_a_load_nobody_wants_winds_up_begins_one_of_their_own() -> None:
    # The last caller has gone and the load has been told to stop, which can take it a
    # while. Someone who asks in the meantime did nothing to be cancelled for.
    flight: Flight[str, object] = Flight()
    winding_up, let_go = asyncio.Event(), asyncio.Event()
    begun: list[str] = []

    async def slow_to_stop() -> object:
        begun.append("first")
        try:
            await asyncio.Event().wait()
        finally:
            winding_up.set()
            await asyncio.shield(let_go.wait())
        return "never"

    async def quick() -> object:
        begun.append("second")
        return "loaded"

    gone = asyncio.create_task(flight.run("k", slow_to_stop))
    await started()
    gone.cancel()
    await winding_up.wait()
    assert await asyncio.wait_for(flight.run("k", quick), 5) == ("loaded", True)
    assert begun == ["first", "second"]
    let_go.set()
    await asyncio.gather(gone, return_exceptions=True)
    await started()
    assert len(flight) == 0


async def test_a_load_that_asks_for_its_own_key_loads_it_instead_of_waiting_for_itself() -> None:
    flight: Flight[str, object] = Flight()

    async def inner() -> object:
        return "inner"

    async def outer() -> object:
        again, began = await flight.run("k", inner)
        return (again, began)

    assert await asyncio.wait_for(flight.run("k", outer), 5) == (("inner", True), True)
    assert len(flight) == 0
