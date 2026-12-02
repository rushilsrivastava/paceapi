"""Fixtures for the tests that need a real Redis or Valkey.

A server that is not running skips its tests, and the coverage gate is what
then fails.
"""

import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager

import pytest
from redis.asyncio import Redis, RedisCluster
from redis.exceptions import RedisClusterException, RedisError

from tests.stores.servers import CLUSTER, SERVERS, address, connect


@pytest.fixture
def prefix() -> str:
    """A key prefix no other test uses, so tests can share a server without flushing it."""
    return f"test-{uuid.uuid4().hex}"


@pytest.fixture(params=sorted(SERVERS))
async def redis_client(request: pytest.FixtureRequest, anyio_backend: str) -> AsyncIterator[Redis]:
    name = str(request.param)
    client = connect(name)
    try:
        await client.get("paceapi:is-anyone-there")
    except (RedisError, OSError):
        await client.aclose()
        pytest.skip(f"{name} is not running; start it with `just services`")
    yield client
    await client.aclose()


@pytest.fixture
async def cluster_client(anyio_backend: str) -> AsyncIterator[RedisCluster]:
    client = RedisCluster.from_url(address("cluster", CLUSTER))
    try:
        await client.initialize()
    except (RedisError, RedisClusterException, OSError):
        await client.aclose()
        pytest.skip("the cluster is not running; start it with `just services`")
    yield client
    await client.aclose()


@asynccontextmanager
async def decoding(
    where: str = "redis8", *, encoding: str = "utf-8"
) -> AsyncGenerator[Redis | RedisCluster]:
    """A client that decodes replies. A server that is not running skips the test, as above."""
    client: Redis | RedisCluster
    if where == "cluster":
        client = RedisCluster.from_url(address("cluster", CLUSTER), decode_responses=True)
    else:
        client = Redis.from_url(  # pyright: ignore[reportUnknownMemberType]
            address(where, SERVERS[where]), decode_responses=True, encoding=encoding
        )
    try:
        try:
            await client.get("paceapi:is-anyone-there")
        except (RedisError, RedisClusterException, OSError):
            pytest.skip(f"{where} is not running; start it with `just services`")
        yield client
    finally:
        await client.aclose()
