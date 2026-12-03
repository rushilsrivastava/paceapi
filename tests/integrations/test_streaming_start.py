"""Streaming through the middleware: response headers go out before the first body chunk.

A middleware that holds `http.response.start` until it has seen a body message breaks
streaming: the client receives nothing, not even headers, until the first chunk exists.
"""

import asyncio
from collections.abc import Callable

import pytest
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from paceapi import Cache, ConcurrencyLimit, Deadline, Limiter, LoadShedder
from paceapi.integrations.starlette import (
    CoalescingMiddleware,
    ConcurrencyLimitMiddleware,
    DeadlineMiddleware,
    LoadSheddingMiddleware,
    RateLimitMiddleware,
    ResponseCacheMiddleware,
)

pytestmark = pytest.mark.anyio


def streaming(first_chunk: asyncio.Event, media: bytes) -> ASGIApp:
    """An app that starts its response, then waits before sending any of the body."""

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        start = {"type": "http.response.start", "status": 200}
        await send({**start, "headers": [(b"content-type", media)]})
        await first_chunk.wait()  # e.g. a model that has not produced its first token yet
        await send({"type": "http.response.body", "body": b"one ", "more_body": True})
        await send({"type": "http.response.body", "body": b"two", "more_body": False})

    return app


async def sent_before_the_first_chunk(
    wrap: Callable[[ASGIApp], ASGIApp], media: bytes = b"text/plain"
) -> list[str]:
    """The message types that reached the server while the app was still waiting to stream."""
    first_chunk = asyncio.Event()
    seen: list[str] = []

    async def send(message: Message) -> None:
        seen.append(message["type"])

    async def receive() -> Message:
        await asyncio.Event().wait()
        raise AssertionError

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/stream",
        "raw_path": b"/stream",
        "root_path": "",
        "query_string": b"",
        "headers": [],
        "client": ("203.0.113.7", 50000),
        "server": ("testserver", 80),
    }
    request = asyncio.ensure_future(wrap(streaming(first_chunk, media))(scope, receive, send))
    for _ in range(50):
        await asyncio.sleep(0)
    early = list(seen)
    first_chunk.set()
    await request
    assert seen[-1] == "http.response.body"
    return early


def rate_limited(app: ASGIApp) -> ASGIApp:
    return RateLimitMiddleware(app, limiter=Limiter(), rates="100/minute")


def failures_counted(app: ASGIApp) -> ASGIApp:
    return RateLimitMiddleware(app, limiter=Limiter(), rates="100/minute", count="failures")


def under_a_deadline(app: ASGIApp) -> ASGIApp:
    return DeadlineMiddleware(app, deadline=Deadline(30))


def concurrency_limited(app: ASGIApp) -> ASGIApp:
    return ConcurrencyLimitMiddleware(app, limit=ConcurrencyLimit(5))


def never_shed(connection: HTTPConnection) -> str | None:
    del connection
    return None


def shedding(app: ASGIApp) -> ASGIApp:
    shedder = LoadShedder({"anonymous": 0.5}, max_in_flight=100)
    return LoadSheddingMiddleware(app, shedder=shedder, priority=never_shed)


def response_cached(app: ASGIApp) -> ASGIApp:
    pages = Cache(ttl=60).namespace("pages")
    return ResponseCacheMiddleware(app, namespace=pages, resource="public")


@pytest.mark.parametrize(
    "wrap",
    [
        rate_limited,
        failures_counted,
        under_a_deadline,
        concurrency_limited,
        shedding,
        CoalescingMiddleware,
    ],
)
async def test_headers_are_sent_before_the_first_body_chunk(
    wrap: Callable[[ASGIApp], ASGIApp],
) -> None:
    assert await sent_before_the_first_chunk(wrap) == ["http.response.start"]


async def test_the_response_cache_passes_an_event_stream_through_unbuffered() -> None:
    early = await sent_before_the_first_chunk(response_cached, b"text/event-stream")
    assert early == ["http.response.start"]


async def test_the_response_cache_buffers_any_other_cacheable_stream() -> None:
    # Deliberate and documented: it holds a cacheable response to store it whole.
    assert await sent_before_the_first_chunk(response_cached) == []
