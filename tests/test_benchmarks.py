"""The benchmark script runs, so that the numbers in the docs can be reproduced."""

import subprocess
import sys
from pathlib import Path

from tests.stores.servers import SERVERS, address

ROOT = Path(__file__).resolve().parents[1]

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


def test_the_benchmark_measures_every_case_it_publishes() -> None:
    server = next(iter(SERVERS))
    done = subprocess.run(  # noqa: S603 - our own interpreter, running our own script
        [
            sys.executable,
            str(ROOT / "benchmarks" / "limits.py"),
            "--quick",
            "--redis",
            address(server, SERVERS[server]),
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
