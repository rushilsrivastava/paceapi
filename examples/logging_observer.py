"""Log the requests a rate limit turns away, and every failure of its store."""

import logging

from fastapi import Depends, FastAPI

from paceapi import Limiter
from paceapi.observe import DecisionEvent, StoreErrorEvent

logger = logging.getLogger("myapp.ratelimit")


# --8<-- [start:observer]
class LogDenials:
    """Observer logging rejected requests and direct store failures."""

    def on_decision(self, event: DecisionEvent) -> None:
        # Exclude zero-cost peeks (`cost == 0`) and post-execution forced charges (`forced=True`).
        if event.cost and not event.forced and not event.decision.allowed:
            logger.warning("Turned away on %s, which allows %s", event.scope, event.decision.rate)

    def on_store_error(self, event: StoreErrorEvent) -> None:
        # Log only direct store failures (`asked=True`), not circuit-breaker bypasses.
        if event.asked:
            logger.error(
                "The rate limit store failed (%s). What became of the request: %s",
                event.error,
                event.outcome,
            )


# --8<-- [end:observer]


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    @app.get("/search", dependencies=[Depends(limiter.limit("2/minute"))])
    async def search() -> dict[str, str]:
        return {"results": "none"}

    return app


# --8<-- [start:limiter]
limiter = Limiter(observers=[LogDenials()])
# --8<-- [end:limiter]
app = create_app(limiter)
