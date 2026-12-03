"""FastAPI app migrated from cashews to paceapi."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from pydantic import BaseModel

from paceapi import Cache


class Item(BaseModel):
    id: int
    name: str


class Catalog:
    """In-memory stand-in for a database."""

    def __init__(self) -> None:
        self.items: dict[int, list[Item]] = {1: [Item(id=1, name="Tea"), Item(id=2, name="Cup")]}
        self.report_version = 0
        self.reads: list[str] = []

    async def list_items(self, user_id: int, page: int) -> list[Item]:
        self.reads.append(f"items:{user_id}:{page}")
        return list(self.items.get(user_id, []))

    async def add_item(self, user_id: int, item: Item) -> Item:
        self.items.setdefault(user_id, []).append(item)
        return item

    async def build_summary(self) -> dict[str, int]:
        self.reads.append("summary")
        self.report_version += 1
        return {"version": self.report_version}


def create_app(cache: Cache, db: Catalog) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        yield
        await cache.drain()

    app = FastAPI(lifespan=lifespan)

    # --8<-- [start:setup]
    # Replaces global `cache.setup("redis://...")` with explicit Cache and Namespace instances.
    users = cache.namespace("user", ttl=600)
    reports = cache.namespace("report", ttl=600)
    # --8<-- [end:setup]

    # --8<-- [start:locked]
    # Replaces `@cache(ttl="10m", lock=True, key="user:{user_id}:page:{page}")`.
    @users.cached("items", entity="user_id", key=("user_id", "page"), lock=True)
    async def fetch_items(user_id: int, page: int = 1) -> list[Item]:
        return await db.list_items(user_id, page)

    # --8<-- [end:locked]

    # --8<-- [start:early]
    # Replaces `@cache.early(ttl="10m", early_ttl="3m")`: refresh proactively after 7m (420s).
    @reports.cached("summary", ttl=600, refresh_after=420, lock=True)
    async def fetch_summary() -> dict[str, int]:
        return await db.build_summary()

    # --8<-- [end:early]

    # --8<-- [start:invalidate]
    # Replaces wildcard `@cache.invalidate("user:{user_id}:page:*")` with O(1) entity invalidation.
    @users.invalidates("items", entity="user_id")
    async def save_item(user_id: int, item: Item) -> Item:
        return await db.add_item(user_id, item)

    # --8<-- [end:invalidate]

    @app.get("/users/{user_id}/items")
    async def get_items(user_id: int, page: int = 1) -> list[Item]:
        return await fetch_items(user_id, page=page)

    @app.post("/users/{user_id}/items")
    async def create_item(user_id: int, item: Item) -> Item:
        return await save_item(user_id, item)

    @app.get("/reports/summary")
    async def get_summary() -> dict[str, int]:
        return await fetch_summary()

    return app


cache = Cache()
app = create_app(cache, Catalog())
