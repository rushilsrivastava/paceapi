"""Make a costly value once, however many processes ask for it at the same moment."""

import asyncio

from fastapi import FastAPI

from paceapi import Cache

BUILT: list[str] = []  # each time the report was built, to show what the lock saves


async def build_report(month: str) -> dict[str, int]:
    BUILT.append(month)
    await asyncio.sleep(0.05)  # a stand-in for a query that takes many seconds
    return {"orders": 1200, "refunds": 14}


def create_app(cache: Cache) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:lock]
    reports = cache.namespace("report", ttl=3600)

    # Every process that serves this app shares the cache's store. When a report is
    # not there, one of them builds it, and the others wait for it to appear rather
    # than build it as well. Whoever waits longer than the cache's `lock_wait`
    # builds it after all, so a process that died with the lock holds nobody up.
    @reports.cached("monthly", lock=True)
    async def monthly(month: str) -> dict[str, int]:
        return await build_report(month)

    @app.get("/reports/{month}")
    async def report(month: str) -> dict[str, int]:
        return await monthly(month)

    # --8<-- [end:lock]
    return app


# In memory, the lock is between the tasks of one process. With a store every
# process shares, such as `RedisStore`, it is between them all.
cache = Cache(lock_wait=10)
app = create_app(cache)
