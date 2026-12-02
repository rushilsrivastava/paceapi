"""Log the requests a rate limit turns away, and count what went uncounted in an outage."""

import logging

from fastapi import Depends, FastAPI

from paceapi import Limiter
from paceapi.observe import DecisionEvent, StoreErrorEvent

logger = logging.getLogger("myapp.ratelimit")


# --8<-- [start:observer]
class LogDenials:
    """An observer is any object with these two methods."""

    def __init__(self) -> None:
        self.uncounted = 0

    def on_decision(self, event: DecisionEvent) -> None:
        # A cost of zero is a look, and a forced count is a charge for work
        # already done. Neither is a request that was turned away.
        if event.cost and not event.forced and not event.decision.allowed:
            logger.warning("Turned away on %s, which allows %s", event.scope, event.decision.rate)

    def on_store_error(self, event: StoreErrorEvent) -> None:
        # paceapi logs a failing store itself, and its recovery. What its log does
        # not say is how many requests went by uncounted meanwhile: the calls that
        # failed, and those answered while the store was being left alone.
        if event.outcome != "fallback":
            self.uncounted += 1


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
