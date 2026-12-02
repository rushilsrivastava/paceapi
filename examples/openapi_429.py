"""Show a route's 429 in the API's documentation, and send the IETF draft's headers."""

from fastapi import APIRouter, Depends, FastAPI

from paceapi import Limiter
from paceapi.integrations.fastapi import too_many_requests
from paceapi.ratelimit.headers import IETFRateLimitHeaders


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:documented]
    # FastAPI cannot tell from a dependency that a route may answer 429, so
    # say it where the limit is. Every route of this router is limited, and
    # every one of them documents it.
    limit = Depends(limiter.limit("2/minute", scope="reports"))
    reports = APIRouter(dependencies=[limit], responses=too_many_requests(limiter))

    @reports.get("/reports/{year}")
    async def report(year: int) -> dict[str, int]:
        return {"year": year}

    app.include_router(reports)
    # --8<-- [end:documented]

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


# --8<-- [start:ietf]
limiter = Limiter(header_style=IETFRateLimitHeaders())
# --8<-- [end:ietf]
app = create_app(limiter)
