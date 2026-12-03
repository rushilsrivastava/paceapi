"""Shedding, a deadline, a rate limit, coalescing and a concurrency limit on one app, in order."""

import asyncio

from fastapi import FastAPI
from starlette.requests import HTTPConnection

# --8<-- [start:imports]
from paceapi import ConcurrencyLimit, Deadline, Limiter, LoadShedder
from paceapi.integrations.starlette import (
    CoalescingMiddleware,
    ConcurrencyLimitMiddleware,
    DeadlineMiddleware,
    LoadSheddingMiddleware,
    RateLimitMiddleware,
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
    # Starlette executes middleware added last on the outside (read bottom-to-top).

    # 5. Innermost: cap concurrent requests reaching the app.
    # --8<-- [start:concurrency]
    app.add_middleware(ConcurrencyLimitMiddleware, limit=busy)
    # --8<-- [end:concurrency]

    # 4. Coalesce concurrent identical GETs so followers do not consume concurrency slots.
    # Callers are identified by X-API-Key here, so it is listed with the default headers.
    app.add_middleware(CoalescingMiddleware, credentials=["Authorization", "Cookie", "X-API-Key"])

    # 3. Rate-limit outside coalescing so every inbound request is counted.
    app.add_middleware(RateLimitMiddleware, limiter=limiter, rates=rate)

    # 2. Enforce deadline across store waits, coalescing waits, and concurrency queues.
    app.add_middleware(DeadlineMiddleware, deadline=deadline)

    # 1. Outermost: shed low-priority traffic cheaply before counting or queueing.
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
shedder = LoadShedder({"anonymous": 0.5, "free": 0.8}, max_in_flight=200, max_lag=0.25)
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
