"""When there is more to do than can be done, turn away what matters least first."""

import asyncio

from fastapi import FastAPI
from starlette.requests import HTTPConnection

# --8<-- [start:imports]
from paceapi import LoadShedder
from paceapi.integrations.starlette import LoadSheddingMiddleware

# --8<-- [end:imports]

PLANS = {"key-paid": "paid", "key-free": "free"}  # a stand-in for your API keys


# --8<-- [start:priority]
def plan(connection: HTTPConnection) -> str | None:
    """What class a request is: read from the request alone, before any work is done."""
    if connection.url.path == "/healthz":
        # Of no class, and so never turned away: a load balancer that was told 503
        # would take this instance out just when the others need it most.
        return None
    return PLANS.get(connection.headers.get("x-api-key", ""), "anonymous")


# --8<-- [end:priority]


class Kitchen:
    """A stand-in for the work an app does, which holds each request until it is let go."""

    def __init__(self) -> None:
        self.serve = asyncio.Event()
        self.cooking = 0

    async def cook(self) -> str:
        self.cooking += 1
        await self.serve.wait()
        return "served"


def create_app(shedder: LoadShedder, kitchen: Kitchen) -> FastAPI:
    app = FastAPI()
    # --8<-- [start:middleware]
    app.add_middleware(LoadSheddingMiddleware, shedder=shedder, priority=plan)
    # --8<-- [end:middleware]

    @app.get("/menu")
    async def menu() -> str:
        return await kitchen.cook()

    @app.get("/healthz")
    async def healthy() -> str:
        return "ok"

    return app


# --8<-- [start:shedder]
# This process can do about 200 requests at once, and is in trouble when its event loop
# runs a quarter of a second late. At half of either, requests with no API key are
# answered 503 and told when to come back. At four fifths, so are those on the free
# plan. Paying customers are not named, and are never turned away by this.
shedder = LoadShedder({"anonymous": 0.5, "free": 0.8}, max_in_flight=200, max_lag=0.25)
# --8<-- [end:shedder]


def a_kitchen_that_serves() -> Kitchen:
    kitchen = Kitchen()
    kitchen.serve.set()
    return kitchen


app = create_app(shedder, a_kitchen_that_serves())
