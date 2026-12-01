"""Count a limiter's decisions and its store's failures with OpenTelemetry."""

from fastapi import Depends, FastAPI

from paceapi import Limiter
from paceapi.integrations.otel import OTelObserver


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    @app.get("/search", dependencies=[Depends(limiter.limit("2/minute"))])
    async def search() -> dict[str, str]:
        return {"results": "none"}

    return app


# --8<-- [start:limiter]
# Set up OpenTelemetry's SDK and an exporter as you would for anything else
# you measure. Until then the observer counts nothing.
limiter = Limiter(observers=[OTelObserver()])
# --8<-- [end:limiter]
app = create_app(limiter)
