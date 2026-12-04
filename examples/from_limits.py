"""FastAPI app migrated from direct limits / limits.aio usage to paceapi."""

import math
from typing import Annotated

from fastapi import Depends, FastAPI, Query

from paceapi import Limiter, RateLimitExceeded


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:route]
    # Replaces a hand-rolled dependency looping over `parse_many("2/second;4/minute")`,
    # calling `hit()` + `get_window_stats()`, and raising 429 with manual headers.
    @app.get("/search", dependencies=[Depends(limiter.limit("2/second", "4/minute"))])
    async def search(q: str = "") -> dict[str, str]:
        return {"q": q}

    # --8<-- [end:route]

    # --8<-- [start:direct]
    # Replaces `await strategy.hit(limit, "export", user, cost=items)` followed by
    # `await strategy.get_window_stats(...)`: one call returns the full Decision.
    @app.post("/exports/{user}")
    async def export_data(user: str, items: Annotated[int, Query(ge=0)] = 1) -> dict[str, int]:
        decision = await limiter.hit(f"user:{user}", "10/minute", cost=items, scope="export")
        if not decision.allowed:
            raise RateLimitExceeded(decision)
        return {"exported": items, "remaining": decision.remaining}

    # --8<-- [end:direct]

    # --8<-- [start:peek]
    # Replaces `test()` + `get_window_stats()`: `cost=0` inspects quota without consuming it.
    @app.get("/exports/{user}/quota")
    async def export_quota(user: str) -> dict[str, int]:
        decision = await limiter.hit(f"user:{user}", "10/minute", cost=0, scope="export")
        return {"remaining": decision.remaining, "reset_after": math.ceil(decision.reset_after)}

    # --8<-- [end:peek]
    return app


# --8<-- [start:setup]
# Default is MemoryStore + SlidingWindow. Pass `RedisStore(client)` with your own
# `redis.asyncio` client in production, or `algorithm=FixedWindow()` for fixed windows.
limiter = Limiter()
# --8<-- [end:setup]
app = create_app(limiter)
