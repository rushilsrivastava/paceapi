"""The benchmark scripts run, so that the numbers in the docs can be reproduced."""

import asyncio
import subprocess
import sys
from pathlib import Path

import pytest
from redis.exceptions import RedisError

from tests.stores.servers import SERVERS, address, connect

ROOT = Path(__file__).resolve().parents[1]


async def answers(server: str) -> bool:
    client = connect(server)
    try:
        await client.get("paceapi:is-anyone-there")
    except (RedisError, OSError):
        return False
    finally:
        await client.aclose()
    return True


@pytest.fixture
def redis_url() -> str:
    """The Redis the benchmarks measure. One that is not running skips the test."""
    server = next(iter(SERVERS))
    if not asyncio.run(answers(server)):
        pytest.skip(f"{server} is not running; start it with `just services`")
    return address(server, SERVERS[server])


CASES = [
    "hit, memory, fixed window",
    "hit, memory, sliding window",
    "hit, memory, token bucket",
    "hit, Redis, fixed window",
    "hit, Redis, sliding window",
    "hit, Redis, token bucket",
    "a FastAPI route, no limit",
    "a FastAPI route, one limit",
]


def test_the_benchmark_measures_every_case_it_publishes(redis_url: str) -> None:
    done = subprocess.run(  # noqa: S603 - our own interpreter, running our own script
        [
            sys.executable,
            str(ROOT / "benchmarks" / "limits.py"),
            "--quick",
            "--redis",
            redis_url,
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
    )
    assert done.returncode == 0, done.stderr
    rows = dict(line.split("|")[1:3] for line in done.stdout.splitlines() if line.startswith("| "))
    measured = {label.strip(): cell.strip() for label, cell in rows.items()}
    for case in CASES:
        assert float(measured[case]) > 0, case
    assert "paceapi " in done.stdout  # the versions the numbers belong to


def test_without_a_redis_url_the_benchmark_leaves_redis_out() -> None:
    done = subprocess.run(  # noqa: S603 - our own interpreter, running our own script
        [sys.executable, str(ROOT / "benchmarks" / "limits.py"), "--quick"],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
    )
    assert done.returncode == 0, done.stderr
    assert "hit, memory, fixed window" in done.stdout
    assert "Redis" not in done.stdout


def test_a_redis_that_is_not_there_fails_the_benchmark() -> None:
    # A limiter lets requests through when its store fails. A benchmark that did the same
    # would publish how fast an error is.
    done = subprocess.run(  # noqa: S603 - our own interpreter, running our own script
        [
            sys.executable,
            str(ROOT / "benchmarks" / "limits.py"),
            "--quick",
            "--redis",
            "redis://127.0.0.1:1",
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
    )
    assert done.returncode != 0
    assert "hit, Redis" not in done.stdout


def ran(script: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run one of the benchmark scripts with a few calls, as `just bench` runs it with many."""
    return subprocess.run(  # noqa: S603 - our own interpreter, running our own script
        [sys.executable, str(ROOT / "benchmarks" / script), "--quick", *arguments],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
    )


def measured(done: subprocess.CompletedProcess[str]) -> dict[str, float]:
    """What a script's table says each case took."""
    rows = [line.split("|")[1:3] for line in done.stdout.splitlines() if line.startswith("| ")]
    return {label.strip(): float(cell) for label, cell in rows[1:]}  # but for the heading


def test_the_cache_benchmark_measures_every_case_it_publishes(redis_url: str) -> None:
    done = ran("cache.py", "--redis", redis_url)
    assert done.returncode == 0, done.stderr
    took = measured(done)
    assert list(took) == [
        "a value, memory, kept",
        "a value, memory, loaded and kept",
        "a value, Redis, kept",
        "a value, Redis, loaded and kept",
        "a FastAPI route, nothing kept",
        "a FastAPI route, its response kept on the route",
        "a FastAPI route, its response kept in front of the app",
    ]
    assert all(microseconds > 0 for microseconds in took.values())
    assert "paceapi " in done.stdout


TURNED_AWAY = """
import asyncio

from measuring import requests
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route


async def busy(request: Request) -> PlainTextResponse:
    return PlainTextResponse("not now", status_code=503)


asyncio.run(requests(Starlette(routes=[Route("/", busy)]))(3))
"""


def test_a_request_that_is_turned_away_fails_a_benchmark() -> None:
    # Measured all the same, it would be how fast a request is turned away. That was
    # published once, of a route that shed every request it was sent.
    done = subprocess.run(  # noqa: S603 - our own interpreter, running our own helper
        [sys.executable, "-c", TURNED_AWAY],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT / "benchmarks",
    )
    assert done.returncode != 0
    assert "/ was answered 503, not 200: not now" in done.stderr


def test_without_a_redis_url_the_cache_benchmark_leaves_redis_out() -> None:
    done = ran("cache.py")
    assert done.returncode == 0, done.stderr
    assert "a value, memory, kept" in done.stdout
    assert "Redis" not in done.stdout


def test_a_redis_that_is_not_there_fails_the_cache_benchmark() -> None:
    # A cache calls the function when its store fails. A benchmark that did the same
    # would publish how fast a miss is under the name of a hit.
    done = ran("cache.py", "--redis", "redis://127.0.0.1:1")
    assert done.returncode != 0
    assert "a value, Redis" not in done.stdout


def test_the_traffic_benchmark_measures_every_case_it_publishes() -> None:
    done = ran("traffic.py")
    assert done.returncode == 0, done.stderr
    took = measured(done)
    assert list(took) == [
        "a FastAPI route, no middleware",
        "the same route, a concurrency limit",
        "the same route, a deadline",
        "the same route, load shedding",
        "the same route, coalescing",
        "the same route, all four",
    ]
    assert all(microseconds > 0 for microseconds in took.values())
    assert "all four: " in done.stdout  # and what each adds, beside the table
