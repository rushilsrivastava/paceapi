"""A cache backed by Memcached, against a real Memcached server."""

import asyncio
import dataclasses
import importlib.util
import logging
from pathlib import Path
from types import ModuleType
from typing import cast

import emcache
import httpx
import pytest
from pydantic import BaseModel

from paceapi import Cache, Limiter, TieredStore
from paceapi.cache.serializers import PickleSerializer
from paceapi.stores.memcached import MemcachedStore
from tests.stores.conftest import memcached_client, prefix
from tests.stores.servers import MEMCACHED, address
from tests.stores.test_memcached_room import places

pytestmark = pytest.mark.anyio

__all__ = ["memcached_client", "prefix"]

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


async def test_a_cache_in_memcached_invalidates_at_every_level_and_purges_without_removing(
    memcached_client: emcache.Client, prefix: str, caplog: pytest.LogCaptureFixture
) -> None:
    store = MemcachedStore(memcached_client)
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

    # All four levels of O(1) invalidation work natively.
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

    await ada.set("profile", Profile(id=1), type=Profile)
    await ada.delete("profile")
    assert await ada.get("profile", type=Profile) is None

    # Memcached cannot list its keys, so a purge invalidates and removes nothing.
    with caplog.at_level(logging.INFO, logger="paceapi"):
        for target in (ada, users, cache):
            await ada.set("profile", Profile(id=1), type=Profile)
            assert await target.purge() == 0
            assert await ada.get("profile", type=Profile) is None
    said = [record.getMessage() for record in caplog.records]
    assert len(said) == 1
    assert said[0].startswith("This cache's store, MemcachedStore, cannot remove values by prefix.")


async def test_pickles_locks_tiered_and_limiter_share_one_memcached_store(
    memcached_client: emcache.Client, prefix: str
) -> None:
    store = MemcachedStore(memcached_client)
    one = Cache(store, prefix=f"{prefix}-one", ttl=60)
    other = Cache(store, prefix=f"{prefix}-one", ttl=60)
    tiered = Cache(TieredStore(store, local_ttl=2.0), prefix=f"{prefix}-tiered", ttl=60)
    limiter = Limiter(store, prefix=f"{prefix}-limits", on_store_error="raise")

    points = one.namespace("point", serializer=PickleSerializer())
    await points.set("origin", Point(3, 4))
    assert await points.get("origin") == Point(3, 4)

    await tiered.namespace("page").set("home", "hello")
    assert await tiered.namespace("page").get("home") == "hello"
    assert await tiered.purge() == 0
    assert await tiered.namespace("page").get("home") is None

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
    assert (await limiter.hit("caller", "5/minute")).allowed


async def test_the_memcached_example_gives_its_store_room_for_sixteen_calls_at_once(
    memcached_client: emcache.Client,
) -> None:
    # emcache's own default is a pool of 2, of which a store uses 1: one call at a time.
    module = _load_example("memcached_store")
    host, _, port = address("memcached", f"{MEMCACHED[0]}:{MEMCACHED[1]}").rpartition(":")
    client, store = await module.make_store(host, int(port))
    try:
        assert await places(store, 40) == 16
    finally:
        await client.close()


async def test_the_memcached_example_app_works_end_to_end(
    memcached_client: emcache.Client, prefix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_example("memcached_store")
    host_port = address("memcached", f"{MEMCACHED[0]}:{MEMCACHED[1]}")
    host, _, port_text = host_port.rpartition(":")
    port = int(port_text)
    client, store = await module.make_store(host, port)
    try:
        app = module.create_app(
            Limiter(store, prefix=f"{prefix}-lim"), Cache(store, prefix=f"{prefix}-cache", ttl=60)
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://app"
        ) as http:
            empty = await http.get("/search")
            all_query = await http.get("/search", params={"q": "all"})
            tea = [await http.get("/search", params={"q": "tea"}) for _ in range(4)]
        assert (empty.status_code, empty.json()) == (200, {"query": ""})
        assert (all_query.status_code, all_query.json()) == (200, {"query": "all"})
        assert [r.status_code for r in tea] == [200, 200, 200, 429]
        assert tea[0].json() == {"query": "tea"}
    finally:
        await client.close()

    # The exported module.app gives its limiter and cache their store in its lifespan.
    orig_make_store = module.make_store

    async def test_make_store() -> tuple[emcache.Client, MemcachedStore]:
        return cast("tuple[emcache.Client, MemcachedStore]", await orig_make_store(host, port))

    monkeypatch.setattr(module, "make_store", test_make_store)
    before = module.limiter.store, module.cache.store
    async with (
        # The app's own, as a server enters it: not the function, which it might not be given.
        module.app.router.lifespan_context(module.app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=module.app), base_url="http://app"
        ) as http,
    ):
        reply = await http.get("/search", params={"q": prefix})
        assert (reply.status_code, reply.json()) == (200, {"query": prefix})
        assert isinstance(module.limiter.store, MemcachedStore)
        assert module.cache.store is module.limiter.store
    # Shutdown puts back what was there: neither is left with a store whose client is closed.
    assert module.limiter.store is before[0]
    assert module.cache.store is before[1]
