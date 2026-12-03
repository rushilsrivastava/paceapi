"""A place held for an endpoint that is not async, whose work is done in a thread.

Stopping the request does not stop the thread. The place is the work's, so it
is held until the thread is done.
"""

import asyncio
import importlib
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Protocol, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from paceapi import ConcurrencyLimit, Deadline
from paceapi.integrations.starlette import DeadlineMiddleware

pytestmark = pytest.mark.anyio


async def until(done: Callable[[], bool]) -> None:
    """Wait a moment for something a thread has still to tell the loop."""
    for _ in range(200):
        if done():
            return
        await asyncio.sleep(0.01)


async def test_a_request_that_is_stopped_keeps_its_place_until_its_thread_is_done() -> None:
    # A deadline stops a request whose query has gone slow. Let go then, the place
    # would go to the next request, and a limit of one would have two queries running.
    reports = ConcurrencyLimit(1)
    at_work, finish = threading.Event(), threading.Event()

    @reports.held()
    def report() -> str:
        at_work.set()
        finish.wait(5)
        return "made"

    request = asyncio.ensure_future(cast("Callable[[], Awaitable[str]]", report)())
    await asyncio.to_thread(at_work.wait, 5)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert reports.in_flight == 1
    assert await reports.acquire() is None  # there is no place while the thread works on
    finish.set()
    await until(lambda: reports.in_flight == 0)
    assert reports.in_flight == 0
    place = await reports.acquire()
    assert place is not None
    place.release()


async def test_a_thread_that_fails_lets_its_place_go_once() -> None:
    reports = ConcurrencyLimit(1)

    @reports.held()
    def report() -> str:
        msg = "the database said no"
        raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="the database said no"):
        await cast("Callable[[], Awaitable[str]]", report)()
    await until(lambda: reports.in_flight == 0)
    assert reports.in_flight == 0
    first = await reports.acquire()
    assert first is not None
    assert await reports.acquire() is None  # one place, and not one too many given back
    first.release()


class Owner(Protocol):
    """Whose a place is while a thread works: what the decorator asks of it."""

    def run(
        self, endpoint: Callable[[], object], args: tuple[()], kwargs: dict[str, object]
    ) -> object: ...

    def leave(self) -> None: ...


def owner(let_go: Callable[[], None], loop: asyncio.AbstractEventLoop | None = None) -> Owner:
    """One of them, as the decorator makes it."""
    made = importlib.import_module("paceapi.integrations._threads").Working
    return cast("Owner", made(let_go, loop or asyncio.get_running_loop()))


async def test_work_that_no_thread_had_begun_is_not_begun_once_its_request_has_gone() -> None:
    # Every thread was busy, and the request was stopped while it stood in line for one.
    let_go: list[None] = []
    done: list[None] = []
    working = owner(lambda: let_go.append(None))
    working.leave()
    assert let_go == [None]  # at once: nothing is at work, and nothing will be
    # A thread that comes free later does not do the work.
    assert working.run(lambda: done.append(None), (), {}) is None
    assert (done, let_go) == ([], [None])


async def test_work_that_failed_leaves_the_place_for_its_request_to_let_go() -> None:
    let_go: list[None] = []
    working = owner(lambda: let_go.append(None))

    def fails() -> None:
        raise RuntimeError

    with pytest.raises(RuntimeError):
        working.run(fails, (), {})
    await asyncio.sleep(0)
    assert let_go == []  # the request is still there, and is told of the failure
    working.leave()
    assert let_go == [None]


def test_a_thread_that_outlives_its_loop_lets_the_place_go_itself() -> None:
    # A test client that is not used as a context manager runs each request on a loop of
    # its own and closes it. A thread still at work then has no loop to hand the place
    # back on, and a place nobody lets go is one request fewer for the rest of the process.
    loop = asyncio.new_event_loop()
    let_go: list[None] = []
    working = owner(lambda: let_go.append(None), loop)

    def outlives_the_loop() -> str:
        working.leave()  # the request is stopped while this is at work,
        loop.close()  # and its loop is closed
        return "made"

    assert working.run(outlives_the_loop, (), {}) == "made"
    assert let_go == [None]


def test_a_request_stopped_on_a_loop_of_its_own_gives_its_place_back() -> None:
    reports, app = ConcurrencyLimit(1), FastAPI()
    app.add_middleware(DeadlineMiddleware, deadline=Deadline(0.05))
    finished = threading.Event()

    @app.get("/report")
    @reports.held()
    def report(slow: bool = False) -> dict[str, bool]:  # noqa: FBT001, FBT002 - a query parameter
        if slow:
            time.sleep(0.3)
            finished.set()
        return {"made": True}

    client = TestClient(app)  # no `with`: a loop for each request, closed after it
    assert client.get("/report", params={"slow": True}).status_code == 504
    assert finished.wait(5)
    for _ in range(100):  # the thread is on its way out
        if reports.in_flight == 0:
            break
        time.sleep(0.01)
    assert reports.in_flight == 0
    assert [client.get("/report").status_code for _ in range(3)] == [200, 200, 200]


async def test_an_endpoint_in_a_thread_is_run_as_it_is_while_its_limit_is_off() -> None:
    reports = ConcurrencyLimit(1, enabled=False)

    @reports.held()
    def report(month: str) -> str:
        return f"made for {month}"

    assert await cast("Callable[[str], Awaitable[str]]", report)("2026-11") == "made for 2026-11"
    assert reports.in_flight == 0
