"""Answer at once with a value that is running out, and make the next one behind the request."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from paceapi import Cache


class Warehouse:
    """A stand-in for a slow service, which notes each time it is asked."""

    def __init__(self) -> None:
        self.asked = 0

    async def stock(self) -> dict[str, int]:
        self.asked += 1
        return {"tea": 40 - self.asked, "counted": self.asked}


def create_app(cache: Cache, warehouse: Warehouse) -> FastAPI:
    # --8<-- [start:drain]
    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        yield
        # Let the values that are being made behind requests finish before the app stops.
        await cache.drain()

    app = FastAPI(lifespan=lifespan)
    # --8<-- [end:drain]

    # --8<-- [start:stale]
    shop = cache.namespace("shop")

    # Kept for a minute. For five minutes more, whoever asks is answered at once with the
    # count that has run out, and the warehouse is asked again behind that request: nobody
    # waits for it, and one caller asks it however many arrive in the meantime.
    @shop.cached("stock", ttl=60, stale=300)
    async def stock() -> dict[str, int]:
        return await warehouse.stock()

    # Kept for an hour, and made again behind a request once it is ten minutes old. A
    # value in steady use is then never more than about ten minutes old, and never runs out.
    @shop.cached("prices", ttl=3600, refresh_after=600)
    async def prices() -> dict[str, int]:
        return {"tea": 4 + (await warehouse.stock())["counted"]}

    # --8<-- [end:stale]

    @app.get("/stock")
    async def read_stock() -> dict[str, int]:
        return await stock()

    @app.get("/prices")
    async def read_prices() -> dict[str, int]:
        return await prices()

    return app


cache = Cache()
app = create_app(cache, Warehouse())
