"""Keep rate-limit counts and cached values in Memcached, shared across processes."""

from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import emcache
from fastapi import Depends, FastAPI

from paceapi import Cache, Limiter
from paceapi.stores.memcached import MemcachedStore

type Lifespan = Callable[[FastAPI], AbstractAsyncContextManager[None]]


def create_app(limiter: Limiter, cache: Cache, lifespan: Lifespan | None = None) -> FastAPI:
    application = FastAPI(lifespan=lifespan)
    items = cache.namespace("items", ttl=60)

    @application.get("/search", dependencies=[Depends(limiter.limit("5/minute"))])
    async def search(q: str = "") -> dict[str, str]:
        async def load() -> dict[str, str]:
            return {"query": q}

        return await items.get_or_set(f"query:{q}", load, type=dict[str, str])

    return application


# --8<-- [start:store]
async def make_store(
    host: str = "localhost", port: int = 11211
) -> tuple[emcache.Client, MemcachedStore]:
    # The client is yours: create it at app startup and close it on shutdown.
    # The store runs half of max_connections at once: here 16 calls, 1 by emcache's default.
    client = await emcache.create_client(
        [emcache.MemcachedHostAddress(host, port)], max_connections=32
    )
    return client, MemcachedStore(client)


# --8<-- [end:store]


# --8<-- [start:startup]
# Routes are decorated with these when the module is imported. emcache creates its
# client in a running event loop, so they get their store when the app starts.
limiter = Limiter()
cache = Cache(ttl=300)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
    client, store = await make_store()
    limiter.store = store
    cache.store = store
    try:
        yield
    finally:
        await client.close()


# --8<-- [end:startup]

app = create_app(limiter, cache, lifespan)
