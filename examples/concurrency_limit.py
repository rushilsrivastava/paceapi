"""Let only so many costly requests run at once, and tell the rest when to come back."""

import asyncio
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse

# --8<-- [start:imports]
from paceapi import ConcurrencyLimit

# --8<-- [end:imports]


class Warehouse:
    """A stand-in for a slow database, which notes how many are asking it at once."""

    def __init__(self) -> None:
        self.asking = 0
        self.most = 0
        self.answer = asyncio.Event()

    async def report(self, month: str) -> dict[str, object]:
        self.asking += 1
        self.most = max(self.most, self.asking)
        try:
            await self.answer.wait()  # a query that takes many seconds
        finally:
            self.asking -= 1
        return {"month": month, "orders": 1200}

    async def orders_of(self, user: str) -> AsyncIterator[bytes]:
        for number in range(3):
            await self.answer.wait()
            yield f"{user},{number}\n".encode()


def current_user(authorization: Annotated[str | None, Header()] = None) -> str:
    """A stand-in for your authentication: `Authorization: Bearer <name>`."""
    scheme, _, name = (authorization or "").partition(" ")
    if scheme != "Bearer" or not name:
        raise HTTPException(401, "Not signed in")
    return name


def create_app(reports: ConcurrencyLimit, exports: ConcurrencyLimit, db: Warehouse) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:held]
    # A report holds a database connection for seconds. Only so many are built at once:
    # one more waits a moment for a place, and is then answered 503 with Retry-After.
    @app.get("/reports/{month}")
    @reports.held()
    async def report(month: str) -> dict[str, object]:
        return await db.report(month)

    # Each user may have only so many exports on the go. The place is held until the
    # last line has been sent, and let go if they stop listening.
    @app.get("/export")
    @exports.held(key="user")
    async def export(user: Annotated[str, Depends(current_user)]) -> StreamingResponse:
        return StreamingResponse(db.orders_of(user), media_type="text/csv")

    # --8<-- [end:held]
    return app


# --8<-- [start:limits]
# Ten reports at once, in this process. A request that finds all ten places held waits
# up to half a second for one before it is turned away.
reports = ConcurrencyLimit(10, wait=0.5)
# Two exports at once for each user, and no waiting.
exports = ConcurrencyLimit(2)
# --8<-- [end:limits]
limit = reports
app = create_app(reports, exports, Warehouse())
