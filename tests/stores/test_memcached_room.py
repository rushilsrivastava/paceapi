"""How many calls a Memcached store has in flight at once, for the pool its client has."""

import asyncio
from typing import TYPE_CHECKING, cast

import pytest

from paceapi import FixedWindow, Rate
from paceapi.stores.limiting import Bucket
from paceapi.stores.memcached import MemcachedStore
from tests.stores.test_memcached_client import DummyClient

if TYPE_CHECKING:
    import emcache

pytestmark = pytest.mark.anyio


class _FakeCluster:
    def __init__(self, options: object) -> None:
        self._new_node_options = options


class PooledClient(DummyClient):
    """A client double carrying emcache's cluster max_connections configuration."""

    def __init__(self, options: object) -> None:
        self._cluster = _FakeCluster(options)


async def places(store: MemcachedStore, wanted: int) -> int:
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
    client = cast("emcache.Client", PooledClient([pool]))
    assert await places(MemcachedStore(client), pool + 70) == room


async def test_a_client_without_a_pool_size_gets_the_most_there_is() -> None:
    store = MemcachedStore(cast("emcache.Client", DummyClient()))
    assert await places(store, 80) == 64
    empty_options = MemcachedStore(cast("emcache.Client", PooledClient([])))
    assert await places(empty_options, 80) == 64
