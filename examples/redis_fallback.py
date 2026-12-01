"""Keep limiting from memory while Redis cannot be reached."""

from fastapi import Depends, FastAPI
from redis.asyncio import from_url

from paceapi import Limiter, MemoryStore
from paceapi.stores.redis import RedisStore


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    @app.get("/search", dependencies=[Depends(limiter.limit("5/minute"))])
    async def search(q: str = "") -> dict[str, str]:
        return {"query": q}

    return app


# --8<-- [start:limiter]
def limiter_for(url: str) -> Limiter:
    return Limiter(
        RedisStore(from_url(url)),
        # While Redis is failing, count here. Each process then keeps its own
        # count, which is looser than one shared count and far tighter than none.
        fallback=MemoryStore(),
        # Wait a quarter of a second for Redis, not the default second.
        store_timeout=0.25,
        # While Redis stays down, try it again less and less often, down to
        # once every five seconds.
        store_cooldown=5,
    )


# --8<-- [end:limiter]


limiter = limiter_for("redis://localhost:6379")
app = create_app(limiter)
