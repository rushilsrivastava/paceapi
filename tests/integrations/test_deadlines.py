"""So long to answer: `Deadline.enforced`, on FastAPI and on plain Starlette."""

import asyncio
import contextlib
import functools
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.websockets import WebSocket

from paceapi.traffic.concurrency import ConcurrencyLimit
from paceapi.traffic.deadline import Deadline
from paceapi.traffic.exceeded import DeadlineExceeded
from tests.integrations.test_held_places import asking, until
from tests.ratelimit.test_deadlines import passed

pytestmark = pytest.mark.anyio


class Work:
    """Something an endpoint waits on, which notes how the wait ended."""

    def __init__(self) -> None:
        self.log: list[str] = []
        self.done = asyncio.Event()

    async def wait(self) -> str:
        try:
            await self.done.wait()
        except asyncio.CancelledError:
            # What is cancelled can tell a deadline of its own from a client gone away.
            self.log.append("cancelled" if passed() else "cancelled, and no deadline had passed")
            raise
        return "done"

    async def session(self) -> AsyncIterator[str]:
        self.log.append("opened")
        try:
            yield "session"
        finally:
            self.log.append("closed")


async def test_an_endpoint_that_takes_too_long_is_cancelled_and_its_caller_told() -> None:
    work, app = Work(), FastAPI()

    @app.get("/report")
    @Deadline(0.02).enforced()
    async def report(session: Annotated[str, Depends(work.session)]) -> str:
        return await work.wait()

    (answer,) = await asking(app, "/report")
    assert answer.status_code == 504
    assert answer.json() == {"detail": "The request took longer than its deadline of 0.02 seconds."}
    assert "retry-after" not in answer.headers
    # The work was stopped, and what its dependencies opened was closed as ever.
    assert work.log == ["opened", "cancelled", "closed"]


async def test_an_endpoint_that_answers_in_time_is_left_alone() -> None:
    work, app = Work(), FastAPI()
    work.done.set()

    @app.get("/report")
    @Deadline(30).enforced()
    async def report() -> str:
        return await work.wait()

    (answer,) = await asking(app, "/report")
    assert (answer.status_code, answer.json()) == (200, "done")
    assert work.log == []


async def test_a_timeout_of_the_endpoints_own_is_not_the_deadlines() -> None:
    app = FastAPI()

    @app.get("/own")
    @Deadline(30).enforced()
    async def own() -> None:
        msg = "the database gave up"
        raise TimeoutError(msg)

    with pytest.raises(TimeoutError, match="the database gave up"):
        await asking(app, "/own")


async def test_a_response_that_was_returned_in_time_is_sent_however_long_that_takes() -> None:
    app = FastAPI()

    @app.get("/stream")
    @Deadline(0.25).enforced()
    async def stream() -> StreamingResponse:
        async def body() -> AsyncIterator[bytes]:
            for _ in range(3):
                await asyncio.sleep(0.1)  # 0.3 seconds in all: longer than the deadline
                yield b"x"

        return StreamingResponse(body())

    (answer,) = await asking(app, "/stream")
    assert (answer.status_code, answer.text) == (200, "xxx")


async def test_an_endpoint_that_will_not_be_stopped_answers_late_and_as_itself() -> None:
    work, app = Work(), FastAPI()

    @app.get("/stubborn")
    @Deadline(0.02).enforced()
    async def stubborn() -> str:
        with contextlib.suppress(asyncio.CancelledError):  # nothing can stop work that does this
            await work.wait()
        return "carried on"

    (answer,) = await asking(app, "/stubborn")
    assert (answer.status_code, answer.json()) == (200, "carried on")


async def test_a_place_is_let_go_when_the_deadline_passes_whichever_is_outside() -> None:
    limit, work, app = ConcurrencyLimit(1), Work(), FastAPI()
    deadline = Deadline(0.02)

    @app.get("/held-outside")
    @limit.held()
    @deadline.enforced()
    async def held_outside() -> str:
        return await work.wait()

    @app.get("/deadline-outside")
    @deadline.enforced()
    @limit.held()
    async def deadline_outside() -> str:
        return await work.wait()

    for path in ("/held-outside", "/deadline-outside"):
        (answer,) = await asking(app, path)
        assert answer.status_code == 504
        assert limit.in_flight == 0


async def test_waiting_for_a_place_counts_against_a_deadline_outside_it() -> None:
    limit, work, app = ConcurrencyLimit(1, wait=30), Work(), FastAPI()
    reached: list[int] = []

    @app.get("/long")
    @limit.held()
    async def long() -> str:
        return await work.wait()

    @app.get("/report")
    @Deadline(0.02).enforced()
    @limit.held()
    async def report() -> str:
        reached.append(1)
        return "made"

    first = asyncio.create_task(asking(app, "/long"))
    await until(lambda: limit.in_flight == 1)
    (answer,) = await asking(app, "/report")  # in line for the one place, for longer than it has
    assert answer.status_code == 504
    assert reached == []
    assert limit.in_flight == 1  # and it took no place with it
    work.done.set()
    await first
    assert limit.in_flight == 0


async def test_blocks_that_switch_a_deadline_off_may_overlap() -> None:
    deadline = Deadline(1)
    first_in, second_in, first_out = asyncio.Event(), asyncio.Event(), asyncio.Event()
    seen: list[bool] = []

    async def first() -> None:
        with deadline.disabled():
            first_in.set()
            await second_in.wait()
        first_out.set()

    async def second() -> None:
        await first_in.wait()
        with deadline.disabled():
            second_in.set()
            await first_out.wait()
            seen.append(deadline.enabled)

    await asyncio.gather(first(), second())
    assert seen == [False]
    assert deadline.enabled


def test_switched_off_an_endpoint_takes_as_long_as_it_takes() -> None:
    deadline, app = Deadline(0.01), FastAPI()

    @app.get("/slow")
    @deadline.enforced()
    async def slow() -> str:
        await asyncio.sleep(0.03)
        return "done"

    with TestClient(app) as client:
        with deadline.disabled():
            assert client.get("/slow").json() == "done"
        assert client.get("/slow").status_code == 504


async def test_a_plain_starlette_endpoint_has_a_deadline() -> None:
    work = Work()

    @Deadline(0.02).enforced()
    async def report(request: Request) -> Response:
        return PlainTextResponse(await work.wait())

    (answer,) = await asking(Starlette(routes=[Route("/report", report)]), "/report")
    assert answer.status_code == 504
    assert answer.text == "The request took longer than its deadline of 0.02 seconds."
    assert work.log == ["cancelled"]


def test_fastapi_sees_the_endpoint_as_it_was_written() -> None:
    app = FastAPI()

    @app.get("/reports/{month}")
    @Deadline(5).enforced()
    async def report(month: str, pages: int = 3) -> dict[str, int]:
        """The month's report."""
        return {month: pages}

    with TestClient(app) as client:
        assert client.get("/reports/2026-11?pages=7").json() == {"2026-11": 7}
        assert client.get("/reports/2026-11?pages=many").status_code == 422
        described = client.get("/openapi.json").json()["paths"]["/reports/{month}"]["get"]
    assert described["description"] == "The month's report."
    assert [parameter["name"] for parameter in described["parameters"]] == ["month", "pages"]
    assert report.__name__ == "report"


def test_the_error_says_which_deadline_and_is_a_504() -> None:
    deadline = Deadline(1)
    error = DeadlineExceeded(deadline)
    assert error.status_code == 504
    assert error.detail == "The request took longer than its deadline of 1 second."
    assert error.deadline is deadline
    assert DeadlineExceeded(Deadline(1.5), headers={"X-Why": "slow"}).headers == {"X-Why": "slow"}


def a_sync_endpoint() -> int:
    return 1


async def an_async_generator() -> AsyncIterator[bytes]:
    yield b""


async def a_websocket(websocket: WebSocket) -> None: ...


class AClass:
    async def get(self) -> int:
        return 1


@pytest.mark.parametrize(
    ("endpoint", "message"),
    [
        (a_sync_endpoint, "a_sync_endpoint\\(\\) is not async, and work in a thread cannot be"),
        # Behind a decorator that runs it in a thread it looks async, and is not stopped either.
        (
            ConcurrencyLimit(1).held()(a_sync_endpoint),
            "a_sync_endpoint\\(\\) is not async, and work in a thread cannot be",
        ),
        # Nor behind a functools.partial of what such a decorator made.
        (
            functools.partial(ConcurrencyLimit(1).held()(a_sync_endpoint)),
            "is not async, and work in a thread cannot be",
        ),
        (an_async_generator, "an_async_generator\\(\\) yields its response"),
        (a_websocket, "a_websocket\\(\\) is a WebSocket endpoint"),
        (AClass, "enforced\\(\\) goes on a function, the endpoint itself"),
        (42, "enforced\\(\\) goes on a function, the endpoint itself"),
    ],
)
def test_what_cannot_be_given_a_deadline_is_refused_when_it_is_decorated(
    endpoint: Callable[..., Awaitable[object]], message: str
) -> None:
    with pytest.raises(TypeError, match=message):
        Deadline(1).enforced()(endpoint)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
