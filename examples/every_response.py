"""Rate limit headers on every response, including one the endpoint builds itself."""

from fastapi import Depends, FastAPI, HTTPException, Response

from paceapi import Limiter
from paceapi.integrations.starlette import RateLimitMiddleware


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:middleware]
    # FastAPI sends a response that an endpoint returns exactly as it is, and
    # builds an error response somewhere else again. The middleware sees them
    # all, and puts the headers on.
    app.add_middleware(RateLimitMiddleware, limiter=limiter)
    reports = [Depends(limiter.limit("2/minute", scope="reports"))]

    @app.get("/report.csv", dependencies=reports)
    async def report() -> Response:
        return Response("day,total\n", media_type="text/csv")

    @app.get("/reports/{year}", dependencies=reports)
    async def old_report(year: int) -> Response:
        raise HTTPException(status_code=404, detail=f"There is no report for {year}.")

    # --8<-- [end:middleware]
    return app


limiter = Limiter()
app = create_app(limiter)
