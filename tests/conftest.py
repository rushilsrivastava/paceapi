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
def anyio_backend() -> str:
    """Run async tests on asyncio."""
    return "asyncio"
