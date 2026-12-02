"""An algorithm of your own: a window that begins with each caller's first request."""

from dataclasses import dataclass

from fastapi import Depends, FastAPI

from paceapi import Limiter
from paceapi.rates import Rate
from paceapi.stores.limiting import Decision, State


# --8<-- [start:algorithm]
@dataclass(frozen=True)
class WindowFromFirstUse:
    """So many in a period that starts when a caller first asks, not on the clock."""

    @property
    def name(self) -> str:
        # Part of every bucket's key in a store: two algorithms never read each
        # other's state. Change it if you change what the state means.
        return "window-from-first-use"

    def step(
        self, state: State | None, rate: Rate, now: float, cost: int, *, force: bool
    ) -> tuple[State, Decision]:
        # The state is what was returned last time for this bucket, or None when the
        # store has nothing: never asked for, or asked so long ago that it was dropped.
        started, used = now, 0.0
        if state is not None and state[1] and now - rate.period < state[0] <= now + rate.period:
            # Something was counted, and the window it was counted in is still open.
            # A look that counted nothing began no window. And a window that began more
            # than a period ahead of now can only mean the clock was set back: set
            # back by less than that, it begins again from now.
            started, used = min(state[0], now), state[1]
        left = started + rate.period - now

        # Whether the cost fits is worked out before it is counted.
        fits = used + cost <= rate.limit
        if fits or force:
            used += cost
        retry_after = 0.0 if fits else (rate.period if cost > rate.limit else left)

        decision = Decision(
            allowed=fits,
            rate=rate,
            remaining=max(0, rate.limit - int(used)),
            # How long the state says anything. After that a store may drop it, and
            # a bucket that nothing was counted against has nothing to keep at all.
            reset_after=left if used > 0 else 0.0,
            retry_after=retry_after,
        )
        return (started, used), decision


# --8<-- [end:algorithm]


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    @app.get("/", dependencies=[Depends(limiter.limit("5/minute"))])
    async def home() -> dict[str, str]:
        return {"hello": "world"}

    return app


# --8<-- [start:limiter]
# An algorithm is a limiter's: every limit this one makes counts this way.
limiter = Limiter(algorithm=WindowFromFirstUse())
# --8<-- [end:limiter]
app = create_app(limiter)
