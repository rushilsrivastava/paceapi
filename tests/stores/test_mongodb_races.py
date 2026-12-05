"""Many callers at once, over several MongoDB clients, are held to the limit exactly."""

import asyncio

import pytest
from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase

from paceapi.ratelimit.algorithms import FixedWindow, SlidingWindow, TokenBucket
from paceapi.rates import Rate
from paceapi.stores.limiting import Algorithm, Bucket
from paceapi.stores.mongodb import MongoStore
from tests.stores.servers import Prefixed

pytestmark = pytest.mark.anyio


async def race(
    db: AsyncDatabase[dict[str, object]], prefix: str, bucket: Bucket, *, callers: int, clients: int
) -> int:
    """Have `callers` tasks spread over `clients` clients all take one, and count who got it.

    Each client has a store of its own, as each worker process has: a store queues
    its own callers for a key, and only a compare-and-swap keeps the stores apart.
    """
    address = await db.client.address
    assert address is not None
    connections: list[AsyncMongoClient[dict[str, object]]] = [
        AsyncMongoClient(*address, serverSelectionTimeoutMS=2000, directConnection=True)
        for _ in range(clients)
    ]
    try:
        stores = [Prefixed(MongoStore(connection[db.name]), prefix) for connection in connections]
        results = await asyncio.gather(
            *(
                stores[number % clients].apply([bucket], cost=1, force=False, now=1_000_000.0)
                for number in range(callers)
            )
        )
    finally:
        for connection in connections:
            await connection.close()
    return sum(decisions[0].allowed for decisions in results)


@pytest.mark.parametrize(
    "algorithm",
    [FixedWindow(), SlidingWindow(), TokenBucket()],
    ids=lambda algorithm: algorithm.name,
)
async def test_stores_that_race_for_a_key_admit_exactly_the_limit(
    algorithm: Algorithm, mongo_db: AsyncDatabase[dict[str, object]], prefix: str
) -> None:
    await MongoStore(mongo_db).ensure_indexes()  # so that the race is for the key alone
    bucket = Bucket("hot", algorithm, Rate(50, 3600.0))
    assert await race(mongo_db, prefix, bucket, callers=200, clients=8) == 50
