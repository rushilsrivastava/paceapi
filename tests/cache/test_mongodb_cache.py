"""A cache backed by MongoDB, against real servers."""

import asyncio
import dataclasses
import importlib.util
from pathlib import Path
from types import ModuleType

import httpx
import pytest
from pydantic import BaseModel
from pymongo.asynchronous.database import AsyncDatabase

from paceapi import Cache, Limiter, TieredStore
from paceapi.cache.serializers import PickleSerializer
from paceapi.stores.mongodb import MongoStore
from tests.stores.conftest import mongo_db, prefix

pytestmark = pytest.mark.anyio

__all__ = ["mongo_db", "prefix"]

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def _load_example(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"example_{name}", EXAMPLES / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Profile(BaseModel):
    id: int
    name: str = "Ada"


@dataclasses.dataclass(frozen=True)
class Point:
    x: int
    y: int


async def test_a_cache_in_mongodb_does_everything_a_cache_does(
    mongo_db: AsyncDatabase[dict[str, object]], prefix: str
) -> None:
    store = MongoStore(mongo_db)
    cache = Cache(store, prefix=prefix, ttl=60)
    users = cache.namespace("user")
    ada, grace = users.entity(1), users.entity(2)
    loads: list[int] = []

    async def load() -> Profile:
        loads.append(1)
        return Profile(id=1)

    assert await ada.get("profile", type=Profile) is None
    assert await ada.get_or_set("profile", load, type=Profile) == Profile(id=1)
    assert await ada.get_or_set("profile", load, type=Profile) == Profile(id=1)
    assert loads == [1]

    await ada.set("settings", {"theme": "dark"})
    await grace.set("profile", Profile(id=2, name="Grace"), type=Profile)
    await users.set("defaults", [1, 2, 3])
    assert await ada.get("settings") == {"theme": "dark"}

    await ada.invalidate("profile")
    assert await ada.get("profile", type=Profile) is None
    assert await ada.get("settings") == {"theme": "dark"}
    await ada.invalidate()
    assert await ada.get("settings") is None
    assert await grace.get("profile", type=Profile) == Profile(id=2, name="Grace")
    await users.invalidate()
    assert await grace.get("profile", type=Profile) is None
    assert await users.get("defaults") is None

    await ada.set("profile", Profile(id=1), type=Profile)
    await cache.namespace("team").set("name", "core")
    await cache.invalidate()
    assert await ada.get("profile", type=Profile) is None
    assert await cache.namespace("team").get("name") is None

    assert await users.purge() == 4
    assert await cache.purge() == 1
    await ada.set("profile", Profile(id=1), type=Profile)
    await ada.delete("profile")
    assert await ada.get("profile", type=Profile) is None
    assert await cache.purge() == 0


async def test_pickles_locks_tiered_and_limiter_share_one_mongodb_store(
    mongo_db: AsyncDatabase[dict[str, object]], prefix: str
) -> None:
    store = MongoStore(mongo_db)
    one = Cache(store, prefix=f"{prefix}-one", ttl=60)
    other = Cache(store, prefix=f"{prefix}-one", ttl=60)
    tiered = Cache(TieredStore(store, local_ttl=2.0), prefix=f"{prefix}-tiered", ttl=60)
    limiter = Limiter(store, prefix=f"{prefix}-limits", on_store_error="raise")

    points = one.namespace("point", serializer=PickleSerializer())
    await points.set("origin", Point(3, 4))
    assert await points.get("origin") == Point(3, 4)

    await tiered.namespace("page").set("home", "hello")
    assert await tiered.namespace("page").get("home") == "hello"
    assert await tiered.purge() == 1

    loads: list[int] = []

    async def compute() -> int:
        loads.append(1)
        await asyncio.sleep(0.1)
        return len(loads)

    answers = await asyncio.gather(
        *(
            c.namespace("report").entity(1).get_or_set("monthly", compute, type=int, lock=True)
            for c in (one, other, one, other)
        )
    )
    assert answers == [1] * 4
    assert loads == [1]
    assert await mongo_db["paceapi_locks"].count_documents({}) == 0
    assert (await limiter.hit("caller", "5/minute")).allowed


async def test_the_mongodb_example_app_works_end_to_end(
    mongo_db: AsyncDatabase[dict[str, object]], prefix: str
) -> None:
    module = _load_example("mongodb_store")
    store = MongoStore(mongo_db)
    app = module.create_app(
        Limiter(store, prefix=f"{prefix}-lim"), Cache(store, prefix=f"{prefix}-cache", ttl=60)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://app"
    ) as client:
        empty = await client.get("/search")
        all_query = await client.get("/search", params={"q": "all"})
        tea = [await client.get("/search", params={"q": "tea"}) for _ in range(4)]
    assert (empty.status_code, empty.json()) == (200, {"query": ""})
    assert (all_query.status_code, all_query.json()) == (200, {"query": "all"})
    assert [r.status_code for r in tea] == [200, 200, 200, 429]
    assert tea[0].json() == {"query": "tea"}
