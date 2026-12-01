"""A limiter on the Redis store: what an app sees."""

import importlib.util
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis, RedisCluster

from paceapi import Limiter
from paceapi.stores.redis import RedisStore

pytestmark = pytest.mark.anyio

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "redis_store.py"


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
    spec = importlib.util.spec_from_file_location("example_redis_store", EXAMPLE)
    assert spec is not None
    assert spec.loader is not None
    example = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(example)
    assert isinstance(example.limiter, Limiter)

    def served_by(limiter: Limiter) -> httpx.AsyncClient:
        app = example.create_app(limiter)
        assert isinstance(app, FastAPI)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app")

    # Two copies of the app, as two worker processes would be, sharing one allowance.
    async with (
        served_by(Limiter(RedisStore(redis_client), prefix=prefix)) as one,
        served_by(Limiter(RedisStore(redis_client), prefix=prefix)) as other,
    ):
        codes = [(await worker.get("/search")).status_code for worker in (one, other) * 3]
    assert codes == [200, 200, 200, 200, 200, 429]
