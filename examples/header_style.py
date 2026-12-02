"""A header style of your own: the reset as a time on the clock."""

import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from fastapi import Depends, FastAPI

from paceapi import Decision, Limiter


# --8<-- [start:style]
@dataclass(frozen=True)
class ResetAtAClockTime:
    """The `X-RateLimit-*` headers, with the reset as seconds since 1970.

    Some APIs send it that way, and clients written for them expect it. The
    built-in style sends how many seconds are left, which does not depend on the
    caller's clock agreeing with the server's.
    """

    clock: Callable[[], float] = time.time

    def headers(self, decision: Decision) -> Mapping[str, str]:
        return {
            "X-RateLimit-Limit": str(decision.limit),
            "X-RateLimit-Remaining": str(decision.remaining),
            "X-RateLimit-Reset": str(math.ceil(self.clock() + decision.reset_after)),
        }


# --8<-- [end:style]


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    @app.get("/", dependencies=[Depends(limiter.limit("5/minute"))])
    async def home() -> dict[str, str]:
        return {"hello": "world"}

    return app


# --8<-- [start:limiter]
limiter = Limiter(headers=ResetAtAClockTime())
# --8<-- [end:limiter]
app = create_app(limiter)
