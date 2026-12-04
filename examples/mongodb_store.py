"""Keep rate-limit counts and cached values in MongoDB, shared across processes."""

from fastapi import Depends, FastAPI
from pymongo import AsyncMongoClient

from paceapi import Cache, Limiter
from paceapi.stores.mongodb import MongoStore


def create_app(limiter: Limiter, cache: Cache) -> FastAPI:
    app = FastAPI()
    items = cache.namespace("items", ttl=60)

    @app.get("/search", dependencies=[Depends(limiter.limit("5/minute"))])
    async def search(q: str = "") -> dict[str, str]:
        async def load() -> dict[str, str]:
            return {"query": q}

        return await items.get_or_set(f"query:{q}", load, type=dict[str, str])

    return app


# --8<-- [start:store]
# The client is yours: create it as you would for anything else, and close it
# when your app shuts down. Nothing connects until the first request.
client: AsyncMongoClient[dict[str, object]] = AsyncMongoClient("mongodb://localhost:27017")
store = MongoStore(client["myapp"])
limiter = Limiter(store)
cache = Cache(store, ttl=300)
# --8<-- [end:store]
app = create_app(limiter, cache)
