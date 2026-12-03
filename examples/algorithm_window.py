"""An algorithm of your own: a window that begins with each caller's first request."""

from dataclasses import dataclass

from fastapi import Depends, FastAPI

from paceapi import Limiter
from paceapi.rates import Rate
from paceapi.stores.limiting import BucketState, Decision


# --8<-- [start:algorithm]
@dataclass(frozen=True)
class WindowFromFirstUse:
    """Fixed-size window that starts at each caller's first request, not on the clock."""

    @property
    def name(self) -> str:
        # Part of every storage key, so algorithms never read each other's state.
        # Change it whenever the meaning of the state changes.
        return "window-from-first-use"

    def step(
        self, state: BucketState | None, rate: Rate, now: float, cost: int, *, force: bool
    ) -> tuple[BucketState, Decision]:
        # `state` is the tuple returned last time for this bucket, or None when the
        # store holds nothing (never used, or expired).
        started, used = now, 0.0
        if state is not None and state[1] and now - rate.period < state[0] <= now + rate.period:
            # Reuse the window only if usage was recorded and it is still open. A
            # zero-cost peek starts no window. State more than one period ahead means
            # the clock moved backwards and is discarded; a smaller regression
            # restarts the window from now.
            started, used = min(state[0], now), state[1]
        left = started + rate.period - now

        # Decide whether the cost fits before applying it.
        fits = used + cost <= rate.limit
        if fits or force:
            used += cost
        retry_after = 0.0 if fits else (rate.period if cost > rate.limit else left)

        decision = Decision(
            allowed=fits,
            rate=rate,
            remaining=max(0, rate.limit - int(used)),
            # The state's TTL: stores may drop it afterwards. Zero when nothing was
            # counted, so empty buckets are never stored.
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
