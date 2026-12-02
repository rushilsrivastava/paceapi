"""What a rate limit costs: one count against each store, and one limit on a route.

    python benchmarks/limits.py
    python benchmarks/limits.py --redis redis://127.0.0.1:6379
    python benchmarks/limits.py --quick

Every case runs in one event loop, one call after another, so the numbers are
the cost of a single call with nothing else going on. They say nothing about
throughput under load.
"""

import argparse
import asyncio
import os
from typing import TYPE_CHECKING

from fastapi import Depends, FastAPI
from measuring import Case, describe, report, requests

from paceapi import FixedWindow, Limiter, SlidingWindow, TokenBucket

if TYPE_CHECKING:
    from paceapi.stores.limiting import Algorithm, LimiterStore

# High enough that nothing is ever turned away, so every call counts.
RATE = "1000000000/minute"
CALLERS = 1000


def hits(limiter: Limiter) -> Case:
    async def run(count: int) -> None:
        for index in range(count):
            await limiter.hit(f"caller-{index % CALLERS}", RATE, scope="benchmark")

    return run


def route(limiter: Limiter | None) -> FastAPI:
    app = FastAPI()
    limits = [] if limiter is None else [Depends(limiter.limit(RATE))]

    @app.get("/", dependencies=limits)
    async def index() -> dict[str, str]:
        return {"hello": "world"}

    return app


async def main(*, quick: bool, redis_url: str | None) -> None:
    calls, rounds = (200, 2) if quick else (20_000, 7)
    algorithms: list[tuple[str, Algorithm]] = [
        ("fixed window", FixedWindow()),
        ("sliding window", SlidingWindow()),
        ("token bucket", TokenBucket()),
    ]
    cases: list[tuple[str, Case, int]] = [
        (f"hit, memory, {name}", hits(Limiter(algorithm=algorithm, on_store_error="raise")), calls)
        for name, algorithm in algorithms
    ]
    versions = ["paceapi", "fastapi", "starlette"]
    client = None
    if redis_url is not None:
        # Imported here, so that the script runs without redis-py when Redis is left out.
        from redis.asyncio import Redis  # noqa: PLC0415

        from paceapi.stores.redis import RedisStore  # noqa: PLC0415

        client = Redis.from_url(redis_url)  # pyright: ignore[reportUnknownMemberType]
        store: LimiterStore = RedisStore(client)
        prefix = f"benchmark-{os.getpid()}"
        versions.append("redis")
        for name, algorithm in algorithms:
            # A store that fails has to fail the run, not be measured as a fast one.
            limiter = Limiter(store, algorithm=algorithm, prefix=prefix, on_store_error="raise")
            # A round trip each, so fewer of them tell as much.
            cases.append((f"hit, Redis, {name}", hits(limiter), max(calls // 10, 100)))
    cases += [
        ("a FastAPI route, no limit", requests(route(None)), max(calls // 10, 100)),
        (
            "a FastAPI route, one limit",
            requests(route(Limiter(on_store_error="raise"))),
            max(calls // 10, 100),
        ),
    ]

    describe(*versions)
    if client is not None:
        server = await client.info("server")  # pyright: ignore[reportUnknownMemberType]
        print(f"Redis server {server.get('redis_version', 'unknown')} at {redis_url}")
    medians = await report(cases, rounds)
    share = medians["a FastAPI route, one limit"] - medians["a FastAPI route, no limit"]
    print(f"The limit's share of a request, by the medians: {share:.1f} microseconds.")
    if client is not None:
        await client.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Measure what a rate limit costs.")
    parser.add_argument("--quick", action="store_true", help="a few calls, to check it runs")
    parser.add_argument("--redis", metavar="URL", help="measure a Redis store at this URL as well")
    options = parser.parse_args()
    asyncio.run(main(quick=options.quick, redis_url=options.redis))
