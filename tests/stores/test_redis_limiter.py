"""A limiter on the Redis store: what an app sees."""

import asyncio
import importlib.util
from pathlib import Path
from types import ModuleType

import httpx
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis, RedisCluster

from paceapi import Limiter
from paceapi.stores.redis import RedisStore

pytestmark = pytest.mark.anyio

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def example(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"example_{name}", EXAMPLES / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def served(app: object) -> httpx.AsyncClient:
    assert isinstance(app, FastAPI)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app")


async def test_two_limiters_on_one_server_share_a_count(redis_client: Redis, prefix: str) -> None:
    # Two processes in miniature: each has its own limiter, and both point at one Redis.
    here = Limiter(RedisStore(redis_client), prefix=prefix)
    there = Limiter(RedisStore(redis_client), prefix=prefix)
    taken = [await limiter.hit("user:1", "3/hour") for limiter in (here, there, here, there)]
    assert [decision.allowed for decision in taken] == [True, True, True, False]
    assert (await there.hit("user:2", "3/hour")).allowed


async def test_several_rates_work_on_a_cluster(cluster_client: RedisCluster, prefix: str) -> None:
    # Each rate is a key of its own. The limiter's keys share a slot, or this would be refused.
    limiter = Limiter(RedisStore(cluster_client), prefix=prefix, on_store_error="raise")
    taken = [await limiter.hit("user:1", "2/hour", "5/day", scope="GET /items") for _ in range(3)]
    assert [decision.allowed for decision in taken] == [True, True, False]
    assert taken[-1].rate.limit == 2


async def test_the_example_app_counts_in_redis(redis_client: Redis, prefix: str) -> None:
    redis_store = example("redis_store")
    assert isinstance(redis_store.limiter, Limiter)
    # Two copies of the app, as two worker processes would be, sharing one allowance.
    async with (
        served(redis_store.create_app(Limiter(RedisStore(redis_client), prefix=prefix))) as one,
        served(redis_store.create_app(Limiter(RedisStore(redis_client), prefix=prefix))) as other,
    ):
        codes = [(await worker.get("/search")).status_code for worker in (one, other) * 3]
    assert codes == [200, 200, 200, 200, 200, 429]


async def test_the_fallback_example_keeps_limiting_when_redis_is_not_there() -> None:
    # Nothing listens on port 1, so every connection is refused at once.
    redis_fallback = example("redis_fallback")
    app = redis_fallback.create_app(redis_fallback.limiter_for("redis://127.0.0.1:1"))
    async with served(app) as client:
        codes = [(await client.get("/search")).status_code for _ in range(6)]
    assert codes == [200, 200, 200, 200, 200, 429]


async def test_the_fallback_example_does_not_wait_long_for_a_redis_that_hangs() -> None:
    # A server that takes the connection and then says nothing, as an overloaded one does.
    async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read()
        writer.close()

    redis_fallback = example("redis_fallback")
    loop = asyncio.get_running_loop()
    async with await asyncio.start_server(silent, "127.0.0.1", 0) as hung:
        port = hung.sockets[0].getsockname()[1]
        app = redis_fallback.create_app(redis_fallback.limiter_for(f"redis://127.0.0.1:{port}"))
        async with served(app) as client:
            started = loop.time()
            first = await client.get("/search")
            waited = loop.time() - started
            started = loop.time()
            codes = [(await client.get("/search")).status_code for _ in range(5)]
            rest = loop.time() - started
    assert first.status_code == 200
    assert 0.2 < waited < 1.5  # the quarter of a second the example allows, and some slack
    assert codes == [200, 200, 200, 200, 429]
    assert rest < 0.2  # the store is being left alone, so nobody else waits at all
