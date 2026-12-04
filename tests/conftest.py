"""Fixtures and settings shared by the whole test suite."""

import asyncio
import os
import warnings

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
    if os.environ.get("PACEAPI_UVLOOP") == "1":
        every_new_loop_is_uvloops()


def every_new_loop_is_uvloops() -> None:
    """Make every event loop that is started from here on one of uvloop's.

    The `anyio_backend` fixture below reaches the async tests. It does not
    reach a loop that a test starts for itself, and most tests of the
    integrations do that: Starlette's test client runs the app on a loop of
    its own. Those ask asyncio for a new loop, and this is how asyncio is
    told which. Python 3.14 deprecates saying it this way, and 3.16 takes it
    away: `tests/test_loop.py` fails on the day this stops working.
    """
    import uvloop  # noqa: PLC0415 - only where a job asks for it

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)

        class OnUvloop(asyncio.DefaultEventLoopPolicy):
            def new_event_loop(self) -> asyncio.AbstractEventLoop:
                return uvloop.new_event_loop()

        # Deprecated from Python 3.14, and the only way to reach a loop a test starts itself.
        asyncio.set_event_loop_policy(OnUvloop())  # pyright: ignore[reportDeprecated]  # ty: ignore[deprecated]


@pytest.fixture
def anyio_backend() -> str | tuple[str, dict[str, object]]:
    """Run async tests on asyncio: on its own event loop, or on uvloop where a job asks.

    uvloop rounds timers to the millisecond and runs callbacks in an order
    of its own, so whatever counts on either is run there as well. It is
    also what most apps are served on. The job sets `PACEAPI_UVLOOP=1`.
    """
    if os.environ.get("PACEAPI_UVLOOP") == "1":
        return "asyncio", {"use_uvloop": True}
    return "asyncio"
