"""Keep a user's orders in a cache, and get them back as orders."""

from datetime import UTC, datetime
from decimal import Decimal

from fastapi import FastAPI
from pydantic import BaseModel

from paceapi import Cache


class Order(BaseModel):
    id: int
    total: Decimal
    placed_at: datetime


# A stand-in for your database, and a note of whose orders were loaded from it.
ORDERS = {
    1: [Order(id=10, total=Decimal("19.99"), placed_at=datetime(2026, 11, 3, 9, 30, tzinfo=UTC))]
}
LOADS: list[int] = []


async def load_orders(user_id: int) -> list[Order]:
    LOADS.append(user_id)
    return list(ORDERS.get(user_id, []))


def create_app(cache: Cache) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:typed]
    users = cache.namespace("user", ttl=300)

    @app.get("/users/{user_id}/orders")
    async def orders(user_id: int) -> list[Order]:
        # Declared with a type, the orders come back from the cache as orders: a total
        # is a Decimal again and a date a datetime, where plain JSON would give text.
        return await users.entity(user_id).get_or_set(
            "orders", lambda: load_orders(user_id), type=list[Order]
        )

    @app.post("/users/{user_id}/orders")
    async def place(user_id: int, order: Order) -> list[Order]:
        placed = [*ORDERS.get(user_id, []), order]
        ORDERS[user_id] = placed
        # Kept with the same type that it is got with.
        await users.entity(user_id).set("orders", placed, type=list[Order])
        return placed

    # --8<-- [end:typed]
    return app


cache = Cache()
app = create_app(cache)
