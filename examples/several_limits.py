"""Several limits on one request: two rates at once, a whole router, a heavy route."""

from fastapi import APIRouter, Depends, FastAPI

from paceapi import Limiter


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:router]
    # A limit on a router covers every route on it. The scope makes those routes
    # draw on one allowance; without it each route would get an allowance of its own.
    everything = limiter.limit("10/minute", scope="api")
    api = APIRouter(prefix="/api", dependencies=[Depends(everything)])

    @api.get("/status")
    async def status() -> dict[str, str]:
        return {"status": "ok"}

    # --8<-- [end:router]

    # --8<-- [start:rates]
    # Both rates apply: no more than 2 in a second, and no more than 4 in a minute.
    @api.get("/items", dependencies=[Depends(limiter.limit("2/second", "4/minute"))])
    async def items() -> dict[str, list[str]]:
        return {"items": []}

    # --8<-- [end:rates]

    # --8<-- [start:cost]
    # An export is heavy, so each one counts as three requests: two a minute.
    @api.post("/exports", dependencies=[Depends(limiter.limit("6/minute", cost=3))])
    async def export() -> dict[str, str]:
        return {"export": "started"}

    # --8<-- [end:cost]

    app.include_router(api)
    return app


limiter = Limiter()
app = create_app(limiter)
