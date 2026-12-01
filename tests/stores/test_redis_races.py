"""Many callers at once, over several connections, are held to the limit exactly."""

import asyncio

import pytest
from redis.asyncio import Redis

from paceapi.ratelimit.algorithms import FixedWindow, SlidingWindow, TokenBucket
from paceapi.rates import Rate
from paceapi.stores.limiting import Algorithm, Bucket
from paceapi.stores.redis import RedisStore
from tests.stores.servers import Plain, Prefixed, connect

pytestmark = pytest.mark.anyio


async def race(server: str, prefix: str, bucket: Bucket, *, callers: int, clients: int) -> int:
    """Have `callers` tasks spread over `clients` connections all take one, and count who got it."""
    connections: list[Redis] = [connect(server) for _ in range(clients)]
    try:
        stores = [Prefixed(RedisStore(connection), prefix) for connection in connections]
        results = await asyncio.gather(
            *(
                stores[number % clients].apply([bucket], cost=1, force=False, now=1_000_000.0)
                for number in range(callers)
            )
        )
    finally:
        for connection in connections:
            await connection.aclose()
    return sum(decisions[0].allowed for decisions in results)


@pytest.mark.parametrize(
    "algorithm",
    [FixedWindow(), SlidingWindow(), TokenBucket()],
    ids=lambda algorithm: algorithm.name,
)
async def test_a_script_admits_exactly_the_limit(
    algorithm: Algorithm, redis_client: Redis, request: pytest.FixtureRequest, prefix: str
) -> None:
    server = request.node.callspec.params["redis_client"]
    bucket = Bucket("hot", algorithm, Rate(50, 3600.0))
    assert await race(server, prefix, bucket, callers=200, clients=8) == 50


async def test_an_algorithm_run_in_python_admits_exactly_the_limit_too(
    redis_client: Redis, request: pytest.FixtureRequest, prefix: str
) -> None:
    # Every caller that loses the race to write reads again, so this is slower by design.
    server = request.node.callspec.params["redis_client"]
    bucket = Bucket("hot", Plain(FixedWindow()), Rate(10, 3600.0))
    assert await race(server, prefix, bucket, callers=40, clients=4) == 10
