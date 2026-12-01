"""Rate limit headers on a response the endpoint builds itself."""

from typing import Annotated

from fastapi import Depends, FastAPI, Response

from paceapi import Decision, Limiter
from paceapi.ratelimit.headers import X_RATE_LIMIT


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:route]
    report_limit = limiter.limit("2/minute")

    @app.get("/report.csv")
    async def report(decision: Annotated[Decision, Depends(report_limit)]) -> Response:
        # FastAPI sends a response the endpoint returns exactly as it is, so the
        # headers have to be put on it here. The limit resolves to its decision.
        headers = X_RATE_LIMIT.headers(decision)
        return Response("day,total\n", media_type="text/csv", headers=headers)

    # --8<-- [end:route]
    return app


limiter = Limiter()
app = create_app(limiter)
