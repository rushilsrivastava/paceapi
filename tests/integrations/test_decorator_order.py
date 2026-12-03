"""A deadline and a held place on one endpoint: which is written above decides what waits."""

import time
from collections.abc import Callable

import httpx
import pytest
from fastapi import FastAPI

from paceapi import ConcurrencyLimit, Deadline

pytestmark = pytest.mark.anyio


def deadline_above(busy: ConcurrencyLimit, quick: Deadline) -> FastAPI:
    app = FastAPI()

    @app.get("/search")
    @quick.enforced()
    @busy.held()
    async def search() -> dict[str, str]:
        return {"results": "none"}

    return app


def place_above(busy: ConcurrencyLimit, quick: Deadline) -> FastAPI:
    app = FastAPI()

    @app.get("/search")
    @busy.held()
    @quick.enforced()
    async def search() -> dict[str, str]:
        return {"results": "none"}

    return app


async def asked_while_the_place_is_held(
    make: Callable[[ConcurrencyLimit, Deadline], FastAPI],
) -> tuple[int, float]:
    """What a request is answered, and after how long, when the only place stays held."""
    busy, quick = ConcurrencyLimit(1, wait=0.4), Deadline(0.1)
    held = await busy.acquire()
    assert held is not None
    transport = httpx.ASGITransport(app=make(busy, quick))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        began = time.perf_counter()
        reply = await client.get("/search")
    held.release()
    return reply.status_code, time.perf_counter() - began


async def test_a_deadline_above_a_held_place_counts_the_wait_for_the_place() -> None:
    status, took = await asked_while_the_place_is_held(deadline_above)
    assert status == 504  # its time was up while it stood in line
    assert took < 0.35


async def test_a_held_place_above_a_deadline_waits_first_and_is_timed_after() -> None:
    status, took = await asked_while_the_place_is_held(place_above)
    assert status == 503  # it waited the whole 0.4 s for a place, four times its deadline
    assert took >= 0.35
