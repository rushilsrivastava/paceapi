"""Single-flight: one load at a time for each key."""

import asyncio
import contextvars
import gc
import logging

import anyio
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
    others[0].cancel()  # one that is waiting for a load another caller began
    await started()
    assert load.cancelled == 0
    load.go.set()
    assert await first == ("loaded", True)
    assert await others[1] == ("loaded", False)
    with pytest.raises(asyncio.CancelledError):
        await others[0]


async def test_a_load_goes_with_the_caller_that_began_it() -> None:
    # What a caller loads with may be its own and gone when it is: a database session
    # that is closed when its request is over. Whoever is still waiting loads again,
    # with what is theirs.
    flight: Flight[str, object] = Flight()
    gone, theirs = Loader("the first caller's"), [Loader("another's"), Loader("another's")]
    first = asyncio.create_task(flight.run("k", gone))
    await started()
    others = [asyncio.create_task(flight.run("k", load)) for load in theirs]
    await started()
    first.cancel()
    await started()
    assert gone.cancelled == 1
    assert sorted(load.begun for load in theirs) == [0, 1]  # one of them loads, for both
    assert len(flight) == 1
    for load in theirs:
        load.go.set()
    results = await asyncio.gather(*others)
    assert [value for value, _ in results] == ["another's"] * 2
    assert sorted(began for _, began in results) == [False, True]
    with pytest.raises(asyncio.CancelledError):
        await first
    await started()
    assert len(flight) == 0


async def test_a_load_has_stopped_before_the_caller_that_began_it_goes_on() -> None:
    # What the caller does next may be to close what the load was using. A load takes a
    # moment to stop: a query is told to, a transaction is rolled back.
    flight: Flight[str, object] = Flight()
    order: list[str] = []

    async def load() -> object:
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            order.append("the load has stopped")
        return "never"

    async def caller() -> object:
        try:
            return await flight.run("k", load)
        finally:
            order.append("its caller goes on")

    asking = asyncio.create_task(caller())
    await started()
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking
    assert order == ["the load has stopped", "its caller goes on"]
    assert len(flight) == 0


async def test_a_caller_cancelled_again_still_waits_for_its_load_to_stop() -> None:
    # To be cancelled once more is no reason to go on: the load has still not stopped.
    flight: Flight[str, object] = Flight()
    order: list[str] = []
    let_go = asyncio.Event()

    async def load() -> object:
        try:
            await asyncio.Event().wait()
        finally:
            await let_go.wait()
            order.append("the load has stopped")
        return "never"

    async def caller() -> object:
        try:
            return await flight.run("k", load)
        finally:
            order.append("its caller goes on")

    asking = asyncio.create_task(caller())
    await started()
    for _ in range(3):
        asking.cancel()
        await started()
    assert order == []
    let_go.set()
    with pytest.raises(asyncio.CancelledError):
        await asking
    assert order == ["the load has stopped", "its caller goes on"]
    assert len(flight) == 0


async def test_a_caller_cancelled_by_a_cancel_scope_waits_for_its_load_to_stop() -> None:
    # Starlette cancels a request with an anyio cancel scope, which cancels a task again
    # on every turn of the loop for as long as the task is waiting.
    flight: Flight[str, object] = Flight()
    order: list[str] = []

    async def load() -> object:
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.01)
            order.append("the load has stopped")
        return "never"

    async def caller() -> None:
        try:
            await flight.run("k", load)
        finally:
            order.append("its caller goes on")

    async with anyio.create_task_group() as requests:
        requests.start_soon(caller)
        await started()
        requests.cancel_scope.cancel()
    assert order == ["the load has stopped", "its caller goes on"]
    assert len(flight) == 0


async def test_whoever_was_waiting_does_not_wait_for_the_load_that_was_left_to_stop() -> None:
    # Told to stop, a load can take a while to. Those who were waiting for it are with
    # the one that one of them began, and so is whoever asks in the meantime.
    flight: Flight[str, object] = Flight()
    winding_up, let_go = asyncio.Event(), asyncio.Event()

    async def slow_to_stop() -> object:
        try:
            await asyncio.Event().wait()
        finally:
            winding_up.set()
            await asyncio.shield(let_go.wait())
        return "never"

    theirs = Loader("another's")
    first = asyncio.create_task(flight.run("k", slow_to_stop))
    await started()
    others = [asyncio.create_task(flight.run("k", theirs)) for _ in range(2)]
    await started()
    first.cancel()
    await asyncio.wait_for(winding_up.wait(), 5)
    await started()
    assert theirs.begun == 1
    assert len(flight) == 1
    late = asyncio.create_task(flight.run("k", theirs))
    await started()
    theirs.go.set()
    results = await asyncio.wait_for(asyncio.gather(*others, late), 5)
    assert [value for value, _ in results] == ["another's"] * 3
    assert theirs.begun == 1
    assert not first.done()  # the caller that began it is there until it has stopped
    let_go.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await started()
    assert len(flight) == 0


async def test_when_everyone_is_cancelled_the_load_is_cancelled_too() -> None:
    flight: Flight[str, object] = Flight()
    load = Loader()
    asking = [asyncio.create_task(flight.run("k", load)) for _ in range(3)]
    await started()
    for task in asking:
        task.cancel()
    ended = await asyncio.gather(*asking, return_exceptions=True)
    assert [type(end) for end in ended] == [asyncio.CancelledError] * 3
    await started()
    assert load.cancelled == 1
    assert load.begun == 1  # and nobody who was cancelled loads again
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
