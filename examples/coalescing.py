"""When many ask for the same thing at the same moment, make it once and send it to them all."""

import asyncio

from fastapi import FastAPI

# --8<-- [start:imports]
from paceapi.integrations.starlette import CoalescingMiddleware

# --8<-- [end:imports]


class Warehouse:
    """A stand-in for a slow service, which notes each time it is asked."""

    def __init__(self) -> None:
        self.answer = asyncio.Event()
        self.asked: list[str] = []

    async def report(self, month: str) -> dict[str, object]:
        self.asked.append(month)
        await self.answer.wait()  # a query that takes its time
        return {"month": month, "orders": 1200}


def create_app(db: Warehouse) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:coalescing]
    # While one request for a report is being answered, whoever else asks for the same
    # report waits for it and is sent the same response. The warehouse is asked once for
    # each month, however many are asking. Nothing is kept: the next request, once the
    # response is out, asks the warehouse again.
    #
    # Requests are told apart by what they ask for, and by their `Authorization` and
    # `Cookie` headers, so callers your app tells apart by those are never sent one
    # another's. Whoever waits is sent what the first request read: keep a route out of
    # this where a read must see a write that came just before it.
    app.add_middleware(CoalescingMiddleware)
    # --8<-- [end:coalescing]

    @app.get("/reports/{month}")
    async def report(month: str) -> dict[str, object]:
        return await db.report(month)

    return app


def a_warehouse_that_answers() -> Warehouse:
    db = Warehouse()
    db.answer.set()
    return db


app = create_app(a_warehouse_that_answers())
