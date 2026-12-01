"""The real servers the Redis store is tested against.

`just services` starts them with Docker Compose, on ports that are not
Redis's own. A server that is not running skips its tests, and the coverage
gate is what then fails.
"""

import os
import uuid
from collections.abc import AsyncIterator

import pytest
from redis.asyncio import Redis, RedisCluster
from redis.exceptions import RedisError

SERVERS = {
    "redis7": "redis://127.0.0.1:6390",
    "redis8": "redis://127.0.0.1:6391",
    "valkey8": "redis://127.0.0.1:6392",
}
CLUSTER = "redis://127.0.0.1:6393"


def address(name: str, default: str) -> str:
    """Where a server is, unless `PACEAPI_TEST_<NAME>` says otherwise."""
    return os.environ.get(f"PACEAPI_TEST_{name.upper()}", default)


@pytest.fixture
def prefix() -> str:
    """A key prefix no other test uses, so tests can share a server without flushing it."""
    return f"test-{uuid.uuid4().hex}"


def connect(url: str) -> Redis:
    """A client for one server. It connects when it is first used."""
    # redis-py leaves this method's extra keyword arguments untyped.
    return Redis.from_url(url)  # pyright: ignore[reportUnknownMemberType]


@pytest.fixture(params=sorted(SERVERS))
async def redis_client(request: pytest.FixtureRequest, anyio_backend: str) -> AsyncIterator[Redis]:
    name = str(request.param)
    client = connect(address(name, SERVERS[name]))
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
    except (RedisError, OSError):
        await client.aclose()
        pytest.skip("the cluster is not running; start it with `just services`")
    yield client
    await client.aclose()
