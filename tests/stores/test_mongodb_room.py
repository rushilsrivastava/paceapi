"""How many calls a MongoDB store has in flight at once, for the pool its client has."""

import asyncio

import pytest
from pymongo import AsyncMongoClient

from paceapi import FixedWindow, Rate
from paceapi.stores.limiting import Bucket
from paceapi.stores.mongodb import MongoStore

pytestmark = pytest.mark.anyio

NOWHERE = "mongodb://127.0.0.1:1"


async def places(store: MongoStore, wanted: int) -> int:
    """How many turns a store gives at once, of so many asked for distinct groups."""
    inside = 0
    leave = asyncio.Event()

    async def one(number: int) -> None:
        nonlocal inside
        async with store.turn([Bucket(f"user:{number}", FixedWindow(), Rate(5, 60.0))]):
            inside += 1
            await leave.wait()

    asking = [asyncio.ensure_future(one(n)) for n in range(wanted)]
    for _ in range(5):
        await asyncio.sleep(0)
    held = inside
    leave.set()
    await asyncio.wait_for(asyncio.gather(*asking), 5)
    return held


@pytest.mark.parametrize(
    ("pool", "room"),
    [
        (1, 1),
        (2, 1),
        (8, 4),
        (9, 4),
        (128, 64),
        (1000, 64),
    ],
)
async def test_a_store_has_half_its_clients_pool_in_use_at_most(pool: int, room: int) -> None:
    client: AsyncMongoClient[dict[str, object]] = AsyncMongoClient(
        NOWHERE, connect=False, maxPoolSize=pool
    )
    assert await places(MongoStore(client["app"]), pool + 70) == room


async def test_an_unbounded_pool_gets_the_most_there_is() -> None:
    client: AsyncMongoClient[dict[str, object]] = AsyncMongoClient(
        NOWHERE, connect=False, maxPoolSize=None
    )
    assert await places(MongoStore(client["app"]), 80) == 64
