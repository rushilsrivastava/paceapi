"""A limiter on the Redis store: what an app sees."""

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import httpx
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis, RedisCluster, from_url

from paceapi import Decision, Limiter, MemoryStore, Rate
from paceapi.ratelimit._peek import look
from paceapi.stores.redis import RedisStore
from tests.ratelimit.failing import Seen
from tests.stores.servers import SERVERS, address, far_away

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


async def test_a_rate_that_stands_for_no_limit_is_counted_in_redis(
    redis_client: Redis, prefix: str
) -> None:
    # As large as a limit may be. Redis counts in floating point, so what is left is
    # near enough and not exact: nobody is turned away, which is what such a rate is for.
    limiter = Limiter(RedisStore(redis_client), prefix=prefix, on_store_error="raise")
    taken = [await limiter.hit("user:1", Rate(sys.maxsize, 60.0)) for _ in range(3)]
    assert all(decision.allowed for decision in taken)
    assert taken[-1].remaining > sys.maxsize // 2


async def test_looking_at_a_limit_in_redis_counts_nothing(redis_client: Redis, prefix: str) -> None:
    limiter = Limiter(RedisStore(redis_client), prefix=prefix)
    for _ in range(5):
        seen = await look(limiter, "user:1", ["2/hour"], scope=None)
        assert (seen.decision.allowed, seen.decision.remaining, seen.paid) == (True, 2, 0)
    for _ in range(2):
        await limiter.hit("user:1", "2/hour")
    out = await look(limiter, "user:1", ["2/hour"], scope=None)
    assert (out.decision.allowed, out.decision.remaining, out.paid) == (False, 0, 0)
    # The sliding window can ask for up to two periods: this one has to end and then fade.
    assert 0 < out.decision.retry_after <= 2 * 3600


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
    connections = 0

    async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        await reader.read()
        writer.close()

    redis_fallback = example("redis_fallback")
    loop = asyncio.get_running_loop()
    async with await asyncio.start_server(silent, "127.0.0.1", 0) as hung:
        port = hung.sockets[0].getsockname()[1]
        app = redis_fallback.create_app(redis_fallback.limiter_for(f"redis://127.0.0.1:{port}"))
        async with served(app) as client:
            started = loop.time()
            codes = [(await client.get("/search")).status_code for _ in range(6)]
            took = loop.time() - started
    assert codes == [200, 200, 200, 200, 200, 429]  # the fallback counted all six
    # Three requests waited for Redis before it was in doubt, and so did the fourth, which
    # was finding out whether it was really down. The other two never went near it.
    assert connections == 4
    assert 0.9 < took < 5


@pytest.mark.parametrize("fallback", [None, MemoryStore()], ids=["allow", "fallback"])
async def test_a_redis_that_goes_quiet_under_traffic_turns_nobody_away(
    fallback: MemoryStore | None,
) -> None:
    # Requests from different callers, each well inside its limit, keep arriving while
    # Redis takes connections and says nothing. None of them may be told 429, and only a
    # handful may wait: the store's room fills with calls that are never answered, and
    # everyone behind them must not be made to pay for that.
    async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read()
        writer.close()

    seen = Seen()
    loop = asyncio.get_running_loop()
    async with await asyncio.start_server(silent, "127.0.0.1", 0) as quiet:
        port = quiet.sockets[0].getsockname()[1]
        client = from_url(f"redis://127.0.0.1:{port}", max_connections=4)  # two calls at a time
        try:
            limiter = Limiter(
                RedisStore(client), store_timeout=0.1, fallback=fallback, observers=[seen]
            )
            started = loop.time()
            requests: list[asyncio.Future[Decision]] = []
            for caller in range(60):
                requests.append(asyncio.ensure_future(limiter.hit(f"user:{caller}", "5/minute")))
                await asyncio.sleep(0.005)
            taken = await asyncio.gather(*requests)
            took = loop.time() - started
        finally:
            await client.aclose()
    assert all(decision.allowed for decision in taken)
    assert took < 2
    # Two calls wait out the timeout, then two more, and Redis is in doubt. After that one
    # request at a time finds out, with a rest in between.
    assert 5 <= len(seen.failed) <= 9
    assert len(seen.errors) == 60  # and everyone else says Redis was not asked for them
    if fallback is None:
        assert set(seen.outcomes) == {"allow"}
        assert seen.decisions == []
    else:
        assert set(seen.outcomes) == {"fallback"}
        assert len(seen.decisions) == 60  # every one of them was counted, in memory


async def test_a_burst_before_any_connection_is_open_is_held_to_the_limit(
    redis_client: Redis, request: pytest.FixtureRequest, prefix: str
) -> None:
    # Opening a connection is part of the timed call, and takes several round trips. With
    # the server 20 ms away, every call of a burst on a cold pool opens its own in about a
    # fifth of a second, and none is given up on. redis-py from 5.3 to 7 opened them one at
    # a time, which is why the store refuses those versions: opened that way, most of this
    # burst is still given up on after two seconds. Half a second, which this test gave at
    # first, was too little on a machine busy with other work.
    server = request.node.callspec.params["redis_client"]
    async with far_away(address(server, SERVERS[server]), delay=0.01) as url:
        cold = from_url(url)
        try:
            limiter = Limiter(RedisStore(cold), prefix=prefix, store_timeout=2.0)
            burst = await asyncio.gather(*(limiter.hit("flood", "10/hour") for _ in range(200)))
            after = [await limiter.hit("bystander", "2/hour") for _ in range(4)]
        finally:
            await cold.aclose()
    assert sum(decision.allowed for decision in burst) == 10
    assert [decision.allowed for decision in after] == [True, True, False, False]


async def test_a_burst_is_held_to_the_limit_and_opens_nothing(
    redis_client: Redis, request: pytest.FixtureRequest, prefix: str
) -> None:
    # More requests at once than the store can count before the limiter's own timeout.
    # None may be let through for having waited, and nothing may be held against the store.
    server = request.node.callspec.params["redis_client"]
    small = from_url(address(server, SERVERS[server]), max_connections=4)
    try:
        limiter = Limiter(RedisStore(small), prefix=prefix, store_timeout=0.25)
        burst = await asyncio.gather(*(limiter.hit("flood", "10/hour") for _ in range(3000)))
        after = [await limiter.hit("bystander", "2/hour") for _ in range(4)]
    finally:
        await small.aclose()
    assert sum(decision.allowed for decision in burst) == 10
    assert [decision.allowed for decision in after] == [True, True, False, False]
