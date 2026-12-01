"""An app as it looks after moving from slowapi: a default, a tighter route, a shared limit."""

from fastapi import APIRouter, Depends, FastAPI

from paceapi import Limiter


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:default]
    # A limit on a router is every route's default. Each route counts by itself.
    api = APIRouter(dependencies=[Depends(limiter.limit("100/minute"))])

    @api.get("/items")
    async def items() -> list[str]:
        return ["tea", "coffee"]

    # --8<-- [end:default]

    # --8<-- [start:route]
    # A route's own limit applies as well as the router's. The endpoint takes
    # what it needs, and no `request` unless it wants one.
    @api.get("/search", dependencies=[Depends(limiter.limit("5/minute"))])
    async def search(q: str = "") -> dict[str, str]:
        return {"q": q}

    # --8<-- [end:route]

    # --8<-- [start:shared]
    # One allowance for both routes: the scope is what they share.
    reports = Depends(limiter.limit("10/minute", scope="reports"))

    @api.get("/reports/daily", dependencies=[reports])
    async def daily() -> dict[str, str]:
        return {"report": "daily"}

    @api.get("/reports/weekly", dependencies=[reports])
    async def weekly() -> dict[str, str]:
        return {"report": "weekly"}

    # --8<-- [end:shared]

    # --8<-- [start:exempt]
    # A route with no limit is one that is not on the router that has one.
    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(api)
    # --8<-- [end:exempt]
    return app


limiter = Limiter()
app = create_app(limiter)
