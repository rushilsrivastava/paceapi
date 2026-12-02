"""Which event loop the async tests run on."""

import asyncio
import os

import pytest


@pytest.mark.anyio
async def test_the_suite_runs_on_the_loop_it_was_asked_for() -> None:
    # A job that asks for uvloop and is quietly given asyncio's own loop would prove nothing.
    on_uvloop = type(asyncio.get_running_loop()).__module__.startswith("uvloop")
    assert on_uvloop == (os.environ.get("PACEAPI_UVLOOP") == "1")
