"""Give a request only so long, and stop the work when nobody is waiting for it any more."""

import asyncio

from fastapi import FastAPI

# --8<-- [start:imports]
from paceapi import Deadline
from paceapi.integrations.starlette import DeadlineMiddleware

# --8<-- [end:imports]


class Warehouse:
    """A stand-in for a slow service, which notes what became of each time it was asked."""

    def __init__(self) -> None:
        self.answer = asyncio.Event()
        self.log: list[str] = []

    async def report(self, month: str) -> dict[str, object]:
        try:
            await self.answer.wait()  # a query that, today, is never going to come back
        except asyncio.CancelledError:
            self.log.append(f"stopped {month}")
            raise
        self.log.append(f"made {month}")
        return {"month": month, "orders": 1200}


def create_app(reports: Deadline, everything: Deadline, db: Warehouse) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:app]
    # No request waits longer than this for its response to start, whatever it is doing:
    # a dependency of its route, a limit's store that has hung, the endpoint itself.
    app.add_middleware(DeadlineMiddleware, deadline=everything)
    # --8<-- [end:app]

    # --8<-- [start:endpoint]
    # A report that has not been made in time will not be read by anyone. The query is
    # cancelled, the connection it held is free again, and the caller is answered 504.
    @app.get("/reports/{month}")
    @reports.enforced()
    async def report(month: str) -> dict[str, object]:
        return await db.report(month)

    # --8<-- [end:endpoint]

    @app.get("/exports/{month}")
    async def export(month: str) -> dict[str, object]:
        return await db.report(month)

    return app


# --8<-- [start:deadlines]
reports = Deadline(5)
everything = Deadline(30)
# --8<-- [end:deadlines]
deadline = reports
app = create_app(reports, everything, Warehouse())
