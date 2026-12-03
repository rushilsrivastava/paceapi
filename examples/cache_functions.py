"""Cache what a function returns, and drop it when what it read has changed."""

from fastapi import FastAPI
from pydantic import BaseModel

from paceapi import Cache


class Order(BaseModel):
    id: int
    item: str


class Database:
    """A stand-in for your database, which notes each time it is asked."""

    def __init__(self) -> None:
        self.orders = {1: [Order(id=10, item="tea"), Order(id=11, item="cups")]}
        self.queries: list[tuple[int, int]] = []

    async def page_of_orders(self, user_id: int, page: int) -> list[Order]:
        self.queries.append((user_id, page))
        return self.orders.get(user_id, [])[page - 1 : page]

    async def add_order(self, user_id: int, order: Order) -> None:
        self.orders.setdefault(user_id, []).append(order)


def create_app(cache: Cache, db: Database) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:functions]
    users = cache.namespace("user", ttl=300)

    # Kept for each user and each page. The database is handed in on every call and
    # says nothing about what was asked for, so the key names the arguments that do.
    @users.cached("orders", entity="user_id", key=("user_id", "page"))
    async def load_orders(db: Database, user_id: int, page: int = 1) -> list[Order]:
        return await db.page_of_orders(user_id, page)

    # Once this has returned, every page of that user's orders is out of date.
    @users.invalidates("orders", entity="user_id")
    async def place_order(db: Database, user_id: int, order: Order) -> Order:
        await db.add_order(user_id, order)
        return order

    @app.get("/users/{user_id}/orders")
    async def orders(user_id: int, page: int = 1) -> list[Order]:
        return await load_orders(db, user_id, page)

    @app.post("/users/{user_id}/orders")
    async def place(user_id: int, order: Order) -> Order:
        return await place_order(db, user_id, order)

    # --8<-- [end:functions]
    return app


cache = Cache()
app = create_app(cache, Database())
