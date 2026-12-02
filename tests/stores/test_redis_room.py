"""How many calls a Redis store has in flight at once, for the pool its client has.

A turn is a place at the store, held until it is given up, and taking one
asks the server nothing: these count places against clients that never connect.
"""

import asyncio
from typing import cast

import pytest
from redis.asyncio import Redis, RedisCluster

from paceapi import FixedWindow, Rate
from paceapi.stores.limiting import Bucket
from paceapi.stores.redis import RedisStore

pytestmark = pytest.mark.anyio

NOWHERE = "redis://127.0.0.1:1"
"""An address nothing is asked at."""


async def places(store: RedisStore, wanted: int) -> int:
    """How many turns a store gives at once, of so many that are asked for together."""
    inside = 0
    leave = asyncio.Event()

    async def one() -> None:
        nonlocal inside
        async with store.turn([Bucket("user:1", FixedWindow(), Rate(5, 60.0))]):
            inside += 1
            await leave.wait()

    asking = [asyncio.ensure_future(one()) for _ in range(wanted)]
    for _ in range(5):  # every one of them that can get in has, after a few turns of the loop
        await asyncio.sleep(0)
    held = inside
    leave.set()
    try:
        await asyncio.wait_for(asyncio.gather(*asking), 5)
    except TimeoutError:
        pytest.fail("a store with no room at all never answers anyone")
    return held


@pytest.mark.parametrize(
    ("pool", "room"),
    [
        (1, 1),  # half of one is none, and a store with no room would never answer
        (2, 1),
        (8, 4),  # half: the rest of an app that shares the client has the other half
        (9, 4),
        (128, 64),
        (1000, 64),  # and no more, however large the pool
    ],
)
async def test_a_store_has_half_its_clients_pool_in_use_at_most(pool: int, room: int) -> None:
    client = Redis.from_url(NOWHERE, max_connections=pool)  # pyright: ignore[reportUnknownMemberType]
    assert await places(RedisStore(client), pool + 70) == room


async def test_a_cluster_clients_pool_is_read_where_it_keeps_it() -> None:
    # It keeps a pool for each node, and says how large in its connection arguments.
    client = RedisCluster.from_url(NOWHERE, max_connections=8)
    assert await places(RedisStore(client), 80) == 4


class Wrapped:
    """A client behind something of an app's own, which has no pool to ask the size of."""

    def __init__(self, inner: Redis) -> None:
        self.inner = inner


async def test_a_client_that_does_not_say_how_large_its_pool_is_gets_the_most_there_is() -> None:
    client = Redis.from_url(NOWHERE, max_connections=2)  # pyright: ignore[reportUnknownMemberType]
    store = RedisStore(cast("Redis", Wrapped(client)))
    assert await places(store, 80) == 64
