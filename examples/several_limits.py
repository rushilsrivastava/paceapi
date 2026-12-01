"""Several limits on one request: two rates at once, a whole router, routes that cost more."""

from fastapi import APIRouter, Depends, FastAPI, Request
from pydantic import BaseModel, Field

from paceapi import Limiter


# --8<-- [start:batch]
class Batch(BaseModel):
    items: list[str] = Field(max_length=50)


async def batch_size(batch: Batch) -> int:
    return len(batch.items)


# --8<-- [end:batch]


# --8<-- [start:by-route]
COSTS = {"rebuild": 10}  # by the name of the endpoint: every other route costs one


async def cost_of_the_route(request: Request) -> int:
    return COSTS.get(request.scope["route"].name, 1)


# --8<-- [end:by-route]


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
    # One allowance of sixty a minute, which both routes draw on. The scope is
    # what makes it one allowance, and the cost is what each route takes from it.
    a_search = limiter.limit("60/minute", scope="work")
    an_export = limiter.limit("60/minute", scope="work", cost=10)

    @app.get("/search", dependencies=[Depends(a_search)])
    async def search() -> dict[str, list[str]]:
        return {"results": []}

    @app.post("/exports", dependencies=[Depends(an_export)])
    async def export() -> dict[str, str]:
        return {"export": "started"}

    # --8<-- [end:cost]

    # --8<-- [start:dynamic]
    # A batch counts for as many as it holds. The cost is worked out from the
    # request before the endpoint runs.
    @app.post("/batch", dependencies=[Depends(limiter.limit("100/minute", cost=batch_size))])
    async def create(batch: Batch) -> dict[str, int]:
        return {"created": len(batch.items)}

    # --8<-- [end:dynamic]

    # --8<-- [start:by-route-router]
    # One limit on the router. Each request is counted once, at the cost of
    # the route that matched.
    indexing = limiter.limit("60/minute", scope="index", cost=cost_of_the_route)
    index = APIRouter(prefix="/index", dependencies=[Depends(indexing)])

    @index.get("/entries")
    async def entries() -> dict[str, list[str]]:
        return {"entries": []}

    @index.post("/rebuild")
    async def rebuild() -> dict[str, str]:
        return {"rebuild": "started"}

    # --8<-- [end:by-route-router]

    app.include_router(api)
    app.include_router(index)
    return app


limiter = Limiter()
app = create_app(limiter)
