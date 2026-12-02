"""A health check that is always answered, behind shedding, a rate limit and a concurrency limit."""

from fastapi import FastAPI
from starlette.requests import HTTPConnection

from paceapi import ConcurrencyLimit, Deadline, Limiter, LoadShedder, client_ip
from paceapi.integrations.starlette import (
    CoalescingMiddleware,
    ConcurrencyMiddleware,
    DeadlineMiddleware,
    LoadSheddingMiddleware,
    PaceMiddleware,
)

PLANS = {"key-paid": "paid", "key-free": "free"}  # a stand-in for your API keys
ALWAYS = {"/healthz"}
"""What a load balancer asks, to learn whether to go on sending requests here."""


# --8<-- [start:keys]
def plan(connection: HTTPConnection) -> str | None:
    """What class a request is. Of no class, it is never shed."""
    if connection.url.path in ALWAYS:
        return None
    return PLANS.get(connection.headers.get("x-api-key", ""), "anonymous")


def everyone(connection: HTTPConnection) -> str | None:
    """One lot of places for all requests, and none taken by a health check."""
    return None if connection.url.path in ALWAYS else "everyone"


async def caller(connection: HTTPConnection) -> str | None:
    """Each address counted for itself, and a health check not counted at all."""
    return None if connection.url.path in ALWAYS else await client_ip(connection)


# --8<-- [end:keys]


def create_app(
    *, shedder: LoadShedder, deadline: Deadline, limiter: Limiter, busy: ConcurrencyLimit, rate: str
) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:order]
    # A key that names nobody, and a limit told to let nobody by.
    app.add_middleware(ConcurrencyMiddleware, limit=busy, key=everyone, on_missing_key="skip")
    app.add_middleware(CoalescingMiddleware)
    app.add_middleware(
        PaceMiddleware, limiter=limiter, limit=rate, key=caller, on_missing_key="skip"
    )
    app.add_middleware(DeadlineMiddleware, deadline=deadline)
    app.add_middleware(LoadSheddingMiddleware, shedder=shedder, priority=plan)
    # --8<-- [end:order]

    @app.get("/healthz")
    async def healthy() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/reports/{month}")
    async def report(month: str) -> dict[str, str]:
        return {"month": month}

    return app


shedder = LoadShedder({"anonymous": 0.5, "free": 0.8}, in_flight=200, lag=0.25)
limiter = Limiter()
app = create_app(
    shedder=shedder,
    deadline=Deadline(30),
    limiter=limiter,
    busy=ConcurrencyLimit(50, wait=0.5),
    rate="100/minute",
)
