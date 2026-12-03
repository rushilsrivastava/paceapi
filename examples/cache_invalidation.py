"""Make what is cached out of date, at the level of what changed."""

from fastapi import FastAPI

from paceapi import Cache


class Database:
    """A stand-in for your database, which notes each time it is read."""

    def __init__(self) -> None:
        self.names = {1: "Ada", 2: "Grace"}
        self.orders: dict[int, list[str]] = {1: ["tea"], 2: ["cups"]}
        self.reads: list[str] = []

    async def name_of(self, user_id: int) -> str:
        self.reads.append(f"name of {user_id}")
        return self.names[user_id]

    async def orders_of(self, user_id: int) -> list[str]:
        self.reads.append(f"orders of {user_id}")
        return list(self.orders[user_id])


def create_app(cache: Cache, db: Database) -> FastAPI:
    app = FastAPI()
    users = cache.namespace("user", ttl=600)

    @app.get("/users/{user_id}/name")
    async def name(user_id: int) -> str:
        return await users.entity(user_id).get_or_set("name", lambda: db.name_of(user_id), type=str)

    @app.get("/users/{user_id}/orders")
    async def orders(user_id: int) -> list[str]:
        return await users.entity(user_id).get_or_set(
            "orders", lambda: db.orders_of(user_id), type=list[str]
        )

    # --8<-- [start:levels]
    @app.post("/users/{user_id}/orders")
    async def place(user_id: int, item: str) -> list[str]:
        db.orders[user_id].append(item)
        # One resource of one user: their orders are out of date, and their name is not.
        await users.entity(user_id).invalidate("orders")
        return db.orders[user_id]

    @app.post("/users/{user_id}/refresh")
    async def refresh(user_id: int) -> None:
        # Everything kept for one user.
        await users.entity(user_id).invalidate()

    @app.post("/admin/users/refresh")
    async def refresh_users() -> None:
        # Everything in the namespace, for every user.
        await users.invalidate()

    @app.post("/admin/refresh")
    async def refresh_everything() -> None:
        # Everything this cache keeps, in every namespace.
        await cache.invalidate()

    # --8<-- [end:levels]

    # --8<-- [start:set]
    @app.put("/users/{user_id}/name")
    async def rename(user_id: int, name: str) -> str:
        db.names[user_id] = name
        # The new value is in hand, so it is kept in place of the old one: the next
        # request is answered from the cache and not from the database.
        await users.entity(user_id).set("name", name, type=str)
        return name

    @app.delete("/users/{user_id}/orders")
    async def clear(user_id: int) -> None:
        db.orders[user_id] = []
        # One value, removed.
        await users.entity(user_id).delete("orders")

    # --8<-- [end:set]

    # --8<-- [start:purge]
    @app.post("/admin/purge")
    async def purge() -> dict[str, int]:
        # Invalidating removes nothing: what is out of date stays in the store until its
        # time is up, and cannot be read. A purge removes it now, for when the room is
        # wanted back.
        return {"removed": await cache.purge()}

    # --8<-- [end:purge]
    return app


cache = Cache()
app = create_app(cache, Database())
