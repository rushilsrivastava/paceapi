"""FastAPI app migrated from aiocache to paceapi."""

from decimal import Decimal

from fastapi import FastAPI
from pydantic import BaseModel

from paceapi import Cache


class Product(BaseModel):
    sku: str
    price: Decimal


class Inventory:
    """In-memory stand-in for a database."""

    def __init__(self) -> None:
        self.products: dict[str, Product] = {
            "tea-1": Product(sku="tea-1", price=Decimal("12.50")),
        }
        self.reads: list[str] = []

    async def fetch_product(self, sku: str) -> Product:
        self.reads.append(sku)
        return self.products[sku]

    async def set_price(self, sku: str, price: Decimal) -> Product:
        updated = Product(sku=sku, price=price)
        self.products[sku] = updated
        return updated


def create_app(cache: Cache, db: Inventory) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:setup]
    # Replaces `caches.set_config(...)` / `Cache.REDIS` + `JsonSerializer()`.
    # Pass `RedisStore(client)` to `Cache(...)` for shared Redis storage.
    products = cache.namespace("products", ttl=60)
    # --8<-- [end:setup]

    # --8<-- [start:cached]
    # Replaces `@cached(ttl=60, namespace="products", serializer=JsonSerializer())`.
    # Return annotation preserves Pydantic models and `Decimal` without PickleSerializer.
    @products.cached("detail", entity="sku", key=("sku",))
    async def get_product(sku: str) -> Product:
        return await db.fetch_product(sku)

    # --8<-- [end:cached]

    # --8<-- [start:manual]
    # Direct namespace operations replace `cache.get()` / `cache.set()` / `cache.clear()`.
    @app.get("/products/{sku}")
    async def read_product(sku: str) -> Product:
        return await get_product(sku)

    @app.put("/products/{sku}")
    async def update_price(sku: str, price: Decimal) -> Product:
        updated = await db.set_price(sku, price)
        await products.entity(sku).invalidate()
        return updated

    @app.post("/admin/clear")
    async def clear_products() -> dict[str, bool]:
        await products.invalidate()
        return {"cleared": True}

    # --8<-- [end:manual]
    return app


cache = Cache()
app = create_app(cache, Inventory())
