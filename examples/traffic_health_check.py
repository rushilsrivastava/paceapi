"""A health check that is always answered, behind shedding, a rate limit and a concurrency limit."""

from fastapi import FastAPI
from starlette.requests import HTTPConnection

from paceapi import ConcurrencyLimit, Deadline, Limiter, LoadShedder, client_ip
from paceapi.integrations.starlette import (
    CoalescingMiddleware,
    ConcurrencyLimitMiddleware,
    DeadlineMiddleware,
    LoadSheddingMiddleware,
    RateLimitMiddleware,
)

PLANS = {"key-paid": "paid", "key-free": "free"}  # a stand-in for your API keys
ALWAYS = {"/healthz"}
"""What a load balancer asks, to learn whether to go on sending requests here."""


# --8<-- [start:keys]
def plan(connection: HTTPConnection) -> str | None:
    """Priority class for load shedding; `None` is never shed."""
    if connection.url.path in ALWAYS:
        return None
    return PLANS.get(connection.headers.get("x-api-key", ""), "anonymous")


def everyone(connection: HTTPConnection) -> str | None:
    """One shared concurrency pool; health checks take no slot."""
    return None if connection.url.path in ALWAYS else "everyone"


async def caller(connection: HTTPConnection) -> str | None:
    """Per-IP rate limit key; health checks are not counted."""
    return None if connection.url.path in ALWAYS else await client_ip(connection)


# --8<-- [end:keys]


def create_app(
    *, shedder: LoadShedder, deadline: Deadline, limiter: Limiter, busy: ConcurrencyLimit, rate: str
) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:order]
    # A `None` key plus `on_missing_key="skip"` exempts the health check from each limit.
    app.add_middleware(ConcurrencyLimitMiddleware, limit=busy, key=everyone, on_missing_key="skip")
    app.add_middleware(CoalescingMiddleware)
    app.add_middleware(
        RateLimitMiddleware, limiter=limiter, rates=rate, key=caller, on_missing_key="skip"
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


shedder = LoadShedder({"anonymous": 0.5, "free": 0.8}, max_in_flight=200, max_lag=0.25)
limiter = Limiter()
app = create_app(
    shedder=shedder,
    deadline=Deadline(30),
    limiter=limiter,
    busy=ConcurrencyLimit(50, wait=0.5),
    rate="100/minute",
)
