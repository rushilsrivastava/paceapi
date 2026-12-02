"""What the traffic middleware costs: one route, behind each of the four and behind all of them.

    python benchmarks/traffic.py
    python benchmarks/traffic.py --quick

Every case runs in one event loop, one call after another, so the numbers are
the cost of a single call with nothing else going on: no request waits for a
place, none is turned away, and none shares another's response. They say
nothing about throughput under load, which is what these are for.

The loop is given a turn after each request, as a server gives it one. A load
shedder measures how late the loop is running, and a loop that is never given
a turn is as late as it has been busy.
"""

import argparse
import asyncio
from collections.abc import Callable

from fastapi import FastAPI
from measuring import Case, describe, report, requests
from starlette.requests import HTTPConnection

from paceapi import ConcurrencyLimit, Deadline, LoadShedder
from paceapi.integrations.starlette import (
    CoalescingMiddleware,
    ConcurrencyLimitMiddleware,
    DeadlineMiddleware,
    LoadSheddingMiddleware,
)

type Wrap = Callable[[FastAPI], None]
"""Something that adds middleware to an app."""


def plan(connection: HTTPConnection) -> str:
    """What class a request is, read from a header as an app's own would be."""
    return "paid" if connection.headers.get("x-api-key") else "anonymous"


def concurrency(app: FastAPI) -> None:
    app.add_middleware(ConcurrencyLimitMiddleware, limit=ConcurrencyLimit(100))


def deadline(app: FastAPI) -> None:
    app.add_middleware(DeadlineMiddleware, deadline=Deadline(30))


def shedding(app: FastAPI) -> None:
    shedder = LoadShedder({"anonymous": 0.5}, max_in_flight=200, max_lag=0.25)
    app.add_middleware(LoadSheddingMiddleware, shedder=shedder, priority=plan)


def coalescing(app: FastAPI) -> None:
    app.add_middleware(CoalescingMiddleware)


def route(*wraps: Wrap) -> FastAPI:
    """One route, with middleware added in the order given: the last is outermost."""
    app = FastAPI()
    for wrap in wraps:
        wrap(app)

    @app.get("/")
    async def index() -> dict[str, str]:
        return {"hello": "world"}

    return app


async def main(*, quick: bool) -> None:
    calls, rounds = (100, 2) if quick else (2_000, 7)
    nothing = "a FastAPI route, no middleware"
    cases: list[tuple[str, Case, int]] = [
        (nothing, requests(route(), breathing=True), calls),
        (
            "the same route, a concurrency limit",
            requests(route(concurrency), breathing=True),
            calls,
        ),
        ("the same route, a deadline", requests(route(deadline), breathing=True), calls),
        ("the same route, load shedding", requests(route(shedding), breathing=True), calls),
        ("the same route, coalescing", requests(route(coalescing), breathing=True), calls),
        (
            "the same route, all four",
            # In the order the docs give: shedding outermost, a concurrency limit innermost.
            requests(route(concurrency, coalescing, deadline, shedding), breathing=True),
            calls,
        ),
    ]
    describe("paceapi", "fastapi", "starlette")
    medians = await report(cases, rounds)
    for label, median in medians.items():
        if label != nothing:
            added = median - medians[nothing]
            print(f"{label.removeprefix('the same route, ')}: {added:.1f} microseconds added.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Measure what the traffic middleware costs.")
    parser.add_argument("--quick", action="store_true", help="a few calls, to check it runs")
    # Taken and not used, so that `just bench --redis URL` can give every script the same.
    parser.add_argument("--redis", metavar="URL", help="not used: nothing here has a store")
    options = parser.parse_args()
    asyncio.run(main(quick=options.quick))
