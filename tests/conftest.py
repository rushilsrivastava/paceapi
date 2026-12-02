"""Fixtures and settings shared by the whole test suite."""

import os

import pytest


def pytest_configure(config: pytest.Config) -> None:
    """Tolerate what old releases of Starlette and FastAPI do, when testing against them.

    The suite turns every warning into an error. Old releases of the two
    frameworks use things their own dependencies have since deprecated, and
    those warnings are theirs to fix. The jobs that test the oldest supported
    versions set `PACEAPI_TESTING_OLDEST=1` to let them pass. Runs against
    current versions do not, so a new deprecation still fails here first.
    """
    if os.environ.get("PACEAPI_TESTING_OLDEST") == "1":
        for module in ("starlette", "fastapi"):
            config.addinivalue_line("filterwarnings", f"ignore::DeprecationWarning:{module}")


@pytest.fixture
def anyio_backend() -> str | tuple[str, dict[str, object]]:
    """Run async tests on asyncio: on its own event loop, or on uvloop where a job asks.

    uvloop rounds timers to the millisecond and runs callbacks in an order
    of its own, so whatever counts on either is run there as well. The job
    sets `PACEAPI_UVLOOP=1`.
    """
    if os.environ.get("PACEAPI_UVLOOP") == "1":
        return "asyncio", {"use_uvloop": True}
    return "asyncio"
