"""Keep the counts in Redis, so every process shares them."""

from fastapi import Depends, FastAPI
from redis.asyncio import from_url

from paceapi import Limiter
from paceapi.stores.redis import RedisStore


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    @app.get("/search", dependencies=[Depends(limiter.limit("5/minute"))])
    async def search(q: str = "") -> dict[str, str]:
        return {"query": q}

    return app


# --8<-- [start:store]
# The client is yours: create it as you would for anything else, and close it
# when your app shuts down. Nothing connects until the first request.
redis = from_url("redis://localhost:6379")
limiter = Limiter(RedisStore(redis))
# --8<-- [end:store]
app = create_app(limiter)
