"""Moments that are hard to arrange: a window that ends mid-request, a caller who gives up."""

import asyncio

import httpx
import pytest
from starlette.types import ASGIApp

ADDRESS = "ip:127.0.0.1"
"""The key `client_ip` gives a request sent with `served`."""


class CrossesTheMinute:
    """A clock that stands still until told to move into the next minute after some readings."""

    def __init__(self) -> None:
        self.time = 1_000_020.0  # the first second of a minute
        self._readings_left: int | None = None

    def cross_after(self, readings: int) -> None:
        """Stand still for this many more readings, then move on a minute, once."""
        self._readings_left = readings

    def now(self) -> float:
        if self._readings_left == 0:
            self.time += 60.0
            self._readings_left = None
        elif self._readings_left is not None:
            self._readings_left -= 1
        return self.time


def served(app: ASGIApp) -> httpx.AsyncClient:
    """A client that calls the app in the test's own task, so a request can be cancelled."""
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app")


async def give_up(app: ASGIApp, path: str, running: asyncio.Event) -> None:
    """Send a request, and cancel it once its endpoint has said it is running."""
    async with served(app) as client:
        request = asyncio.ensure_future(client.post(path))
        await running.wait()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
