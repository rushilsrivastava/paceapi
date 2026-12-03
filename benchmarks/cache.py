"""What the cache costs: a value read from each store, and a response answered from it.

    python benchmarks/cache.py
    python benchmarks/cache.py --redis redis://127.0.0.1:6379
    python benchmarks/cache.py --quick

Every case runs in one event loop, one call after another, so the numbers are
the cost of a single call with nothing else going on. They say nothing about
throughput under load.
"""

import argparse
import asyncio
import itertools
import os
import sys

from fastapi import FastAPI
from measuring import Case, describe, report, requests

from paceapi import Cache
from paceapi.integrations.starlette import ResponseCacheMiddleware
from paceapi.observe import CacheErrorEvent, CacheEvent

USERS = 100
"""How many users a value is read for in turn: no more than a case's first run, which loads them."""
PROFILE = {"name": "Ada", "plan": "free", "teams": ["compilers", "engines"]}


class Failures:
    """Keeps what a cache's store raised. A cache carries on past it, and a benchmark must not."""

    def __init__(self) -> None:
        self.seen: list[Exception] = []

    def on_cache(self, event: CacheEvent) -> None:
        del event

    def on_cache_error(self, event: CacheErrorEvent) -> None:
        self.seen.append(event.error)


async def load() -> dict[str, object]:
    """A stand-in for the database: what it costs is not what is measured."""
    return dict(PROFILE)


def hits(cache: Cache, loaded: list[int]) -> Case:
    """Read what is already kept, for one of a hundred users in turn.

    Each run adds to `loaded` how many values it had to load. The first run,
    which is not measured, loads them all. A later one that loads any is a
    miss measured under the name of a hit.
    """
    users = cache.namespace("user", ttl=600)
    turn = itertools.count()
    made: list[None] = []

    async def make() -> dict[str, object]:
        made.append(None)
        return await load()

    async def run(count: int) -> None:
        before = len(made)
        for _ in range(count):
            await users.entity(next(turn) % USERS).get_or_set("profile", make)
        loaded.append(len(made) - before)

    return run


def misses(cache: Cache) -> Case:
    """Load and keep a value nobody has asked for before, every time."""
    users = cache.namespace("stranger", ttl=600)
    fresh = itertools.count()

    async def run(count: int) -> None:
        for _ in range(count):
            await users.entity(next(fresh)).get_or_set("profile", load)

    return run


def route(cache: Cache | None, ran: list[None], *, in_front: bool = False) -> FastAPI:
    """One route: as it is, kept on the route, or kept by the middleware in front of the app.

    Each time the endpoint runs, `ran` grows by one: a response that is kept is made once.
    """
    app = FastAPI()

    async def index() -> dict[str, object]:
        ran.append(None)
        return await load()

    if cache is None:
        app.get("/")(index)
    elif in_front:
        pages = cache.namespace("pages", ttl=600)
        app.add_middleware(ResponseCacheMiddleware, namespace=pages, resource="public")
        app.get("/")(index)
    else:
        pages = cache.namespace("pages", ttl=600)
        app.get("/")(pages.response("index")(index))
    return app


async def main(*, quick: bool, redis_url: str | None) -> None:
    calls, rounds = (200, 2) if quick else (20_000, 7)
    fewer = max(calls // 10, 100)
    in_memory: list[int] = []
    in_redis: list[int] = []
    cases: list[tuple[str, Case, int]] = [
        ("a value, memory, kept", hits(Cache(), in_memory), calls),
        ("a value, memory, loaded and kept", misses(Cache()), calls),
    ]
    versions = ["paceapi", "fastapi", "starlette"]
    client, failures = None, Failures()
    if redis_url is not None:
        # Imported here, so that the script runs without redis-py when Redis is left out.
        from redis.asyncio import Redis  # noqa: PLC0415

        from paceapi.stores.redis import RedisStore  # noqa: PLC0415

        client = Redis.from_url(redis_url)  # pyright: ignore[reportUnknownMemberType]
        versions.append("redis")
        # A cache that cannot reach its store calls the function instead, and would be
        # measured as a fast one. Its failures are kept, and fail the run below.
        shared = Cache(RedisStore(client), prefix=f"benchmark-{os.getpid()}", observers=[failures])
        cases += [
            ("a value, Redis, kept", hits(shared, in_redis), fewer),
            ("a value, Redis, loaded and kept", misses(shared), fewer),
        ]
    on_the_route: list[None] = []
    in_front: list[None] = []
    cases += [
        ("a FastAPI route, nothing kept", requests(route(None, [])), fewer),
        (
            "a FastAPI route, its response kept on the route",
            requests(route(Cache(), on_the_route)),
            fewer,
        ),
        (
            "a FastAPI route, its response kept in front of the app",
            requests(route(Cache(), in_front, in_front=True)),
            fewer,
        ),
    ]

    describe(*versions)
    if client is not None:
        server = await client.info("server")  # pyright: ignore[reportUnknownMemberType]
        print(f"Redis server {server.get('redis_version', 'unknown')} at {redis_url}")
    await report(cases, rounds)
    if client is not None:
        await client.aclose()
    if failures.seen:
        sys.exit(f"The store failed {len(failures.seen)} times: {failures.seen[0]!r}")
    late = sum(in_memory[1:]) + sum(in_redis[1:])  # but for the first run of each, which loads
    if late:
        sys.exit(f"A value that was to be read where it is kept was loaded {late} times.")
    if len(on_the_route) != 1 or len(in_front) != 1:
        # Measured all the same, it would be the price of a miss under the name of a hit.
        sys.exit("A response that was to be kept was made more than once.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Measure what the cache costs.")
    parser.add_argument("--quick", action="store_true", help="a few calls, to check it runs")
    parser.add_argument("--redis", metavar="URL", help="measure a Redis store at this URL as well")
    options = parser.parse_args()
    asyncio.run(main(quick=options.quick, redis_url=options.redis))
