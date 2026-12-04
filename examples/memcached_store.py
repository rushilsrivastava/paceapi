"""Keep rate-limit counts and cached values in Memcached, shared across processes."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import emcache
from fastapi import Depends, FastAPI

from paceapi import Cache, Limiter
from paceapi.stores.memcached import MemcachedStore


def create_app(limiter: Limiter, cache: Cache) -> FastAPI:
    app = FastAPI()
    items = cache.namespace("items", ttl=60)

    @app.get("/search", dependencies=[Depends(limiter.limit("5/minute"))])
    async def search(q: str = "") -> dict[str, str]:
        async def load() -> dict[str, str]:
            return {"query": q}

        return await items.get_or_set(q or "all", load, type=dict[str, str])

    return app


# --8<-- [start:store]
async def make_store(
    host: str = "localhost", port: int = 11211
) -> tuple[emcache.Client, MemcachedStore]:
    # The client is yours: create it at app startup and close it on shutdown.
    client = await emcache.create_client([emcache.MemcachedHostAddress(host, port)])
    return client, MemcachedStore(client)


# --8<-- [end:store]


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncGenerator[None]:
    client, store = await make_store()
    application.state.limiter = Limiter(store)
    application.state.cache = Cache(store, ttl=300)
    try:
        yield
    finally:
        await client.close()


app = FastAPI(lifespan=lifespan)
