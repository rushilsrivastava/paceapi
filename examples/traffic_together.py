"""Shedding, a deadline, a rate limit, coalescing and a concurrency limit on one app, in order."""

import asyncio

from fastapi import FastAPI
from starlette.requests import HTTPConnection

# --8<-- [start:imports]
from paceapi import ConcurrencyLimit, Deadline, Limiter, LoadShedder
from paceapi.integrations.starlette import (
    CoalescingMiddleware,
    ConcurrencyMiddleware,
    DeadlineMiddleware,
    LoadSheddingMiddleware,
    PaceMiddleware,
)

# --8<-- [end:imports]

PLANS = {"key-paid": "paid", "key-free": "free"}  # a stand-in for your API keys


def plan(connection: HTTPConnection) -> str:
    """What class a request is: read from the request alone, before any work is done."""
    return PLANS.get(connection.headers.get("x-api-key", ""), "anonymous")


class Warehouse:
    """A stand-in for a slow service, which notes each time it is asked."""

    def __init__(self) -> None:
        self.answer = asyncio.Event()
        self.asked: list[str] = []

    async def report(self, month: str) -> dict[str, object]:
        self.asked.append(month)
        await self.answer.wait()  # a query that takes its time
        return {"month": month, "orders": 1200}


def create_app(  # noqa: PLR0913 - one of each, to show them together
    *,
    shedder: LoadShedder,
    deadline: Deadline,
    limiter: Limiter,
    busy: ConcurrencyLimit,
    db: Warehouse,
    rate: str = "100/minute",
) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:order]
    # The middleware added last is the first a request meets, so read this from the
    # bottom up to follow a request in.

    # Nearest the app: only so many requests at work at once. A request that is
    # answered further out never takes a place.
    # --8<-- [start:concurrency]
    app.add_middleware(ConcurrencyMiddleware, limit=busy)
    # --8<-- [end:concurrency]

    # Requests for the same thing at the same moment are answered by one of them. The
    # others never get as far as taking a place.
    app.add_middleware(CoalescingMiddleware)

    # A limit that is to count every request goes outside whatever answers without
    # the app.
    app.add_middleware(PaceMiddleware, limiter=limiter, limit=rate)

    # So long for a response to start: the wait for a place, and for another
    # request's response, included.
    app.add_middleware(DeadlineMiddleware, deadline=deadline)

    # First of all: when there is too much to do, turn away what matters least, before
    # anything has been done for it or counted against it.
    app.add_middleware(LoadSheddingMiddleware, shedder=shedder, priority=plan)
    # --8<-- [end:order]

    @app.get("/reports/{month}")
    async def report(month: str) -> dict[str, object]:
        return await db.report(month)

    return app


def a_warehouse_that_answers() -> Warehouse:
    db = Warehouse()
    db.answer.set()
    return db


# --8<-- [start:parts]
shedder = LoadShedder({"anonymous": 0.5, "free": 0.8}, in_flight=200, lag=0.25)
everything = Deadline(30)
limiter = Limiter()
busy = ConcurrencyLimit(50, wait=0.5)
# --8<-- [end:parts]
app = create_app(
    shedder=shedder,
    deadline=everything,
    limiter=limiter,
    busy=busy,
    db=a_warehouse_that_answers(),
)
