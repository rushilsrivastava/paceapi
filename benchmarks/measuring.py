"""What the benchmark scripts share: how a case is run, timed and printed.

Every case runs in one event loop, one call after another, so the numbers are
the cost of a single call with nothing else going on. They say nothing about
throughput under load.
"""

import asyncio
import platform
import statistics
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from importlib.metadata import version

import httpx
from starlette.types import ASGIApp

type Case = Callable[[int], Awaitable[None]]
"""Something to run a number of times in a row."""

ANSWERED = 200
"""The status of a request that the app answered, and did not turn away."""


def requests(app: ASGIApp, path: str = "/", *, breathing: bool = False) -> Case:
    """Ask an app for one path, over and over, with no server and no network between.

    Args:
        app: The app to ask.
        path: What to ask it for.
        breathing: Give the event loop a turn after each request, as a
            server does between two. Without it nothing here ever waits,
            so the loop never runs a timer: to whatever measures how late
            the loop is running, that is one long hold of it.
    """

    async def run(count: int) -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://benchmark") as client:
            for _ in range(count):
                answer = await client.get(path)
                if answer.status_code != ANSWERED:
                    # Measured all the same, it would be the price of being turned away.
                    sys.exit(f"{path} was answered {answer.status_code}, not 200: {answer.text}")
                if breathing:
                    await asyncio.sleep(0)

    return run


async def measure(case: Case, calls: int, rounds: int) -> list[float]:
    """Run a case for several rounds, and give each round's microseconds per call."""
    await case(min(calls, 200))  # connections opened, scripts loaded, caches warm
    took: list[float] = []
    for _ in range(rounds):
        started = time.perf_counter()
        await case(calls)
        took.append((time.perf_counter() - started) / calls * 1_000_000)
    return took


def describe(*packages: str) -> None:
    """Print what the numbers belong to: the versions, the Python and the machine."""
    print(", ".join(f"{name} {version(name)}" for name in packages))
    print(f"Python {platform.python_version()} on {platform.platform()}")


async def report(cases: Sequence[tuple[str, Case, int]], rounds: int) -> dict[str, float]:
    """Measure each case and print the table. Gives each case's median."""
    print()
    print("| Case | Microseconds a call, median | Lowest round | Highest round |")
    print("|---|---|---|---|")
    medians: dict[str, float] = {}
    for label, case, count in cases:
        took = await measure(case, count, rounds)
        medians[label] = statistics.median(took)
        print(f"| {label} | {medians[label]:.1f} | {min(took):.1f} | {max(took):.1f} |")
    print()
    return medians
