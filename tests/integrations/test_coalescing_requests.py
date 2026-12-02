"""Which requests `CoalescingMiddleware` answers with another's response, and which it does not."""

import asyncio

import httpx
import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from paceapi import Deadline
from paceapi.integrations.starlette import CoalescingMiddleware, DeadlineMiddleware
from tests.integrations.test_coalescing_edges import Recorded, Slow, nothing_more, request_for
from tests.integrations.test_held_places import Door, asking, until

pytestmark = pytest.mark.anyio


async def test_a_browser_on_another_origin_is_not_sent_what_was_made_for_no_origin() -> None:
    # Fails on Starlette 0.44.0, the floor, whose CORSMiddleware says nothing of `Origin`
    # on a response to a request without one. Passes on 1.10.0, which always says `Vary`.
    door = Door()

    async def page(request: Request) -> Response:
        await door.through()
        return PlainTextResponse("made")

    app = Starlette(
        routes=[Route("/", page)],
        middleware=[
            Middleware(CoalescingMiddleware),
            Middleware(CORSMiddleware, allow_origins=["https://shop.example"]),
        ],
    )
    server_side = asyncio.create_task(asking(app, "/"))
    await until(lambda: door.inside == 1)
    browser = asyncio.create_task(asking(app, "/", Origin="https://shop.example"))
    await asyncio.sleep(0.01)
    door.open.set()
    await server_side
    (answer,) = await browser
    assert answer.headers.get("access-control-allow-origin") == "https://shop.example"


async def test_an_endpoint_that_asks_its_own_app_for_itself_does_not_wait_on_itself() -> None:
    async def page(request: Request) -> Response:
        if "x-part" in request.headers:
            return PlainTextResponse("part")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            part = await client.get("/", headers={"X-Part": "1"})
        return PlainTextResponse(f"whole of {part.text}")

    app = Starlette(routes=[Route("/", page)], middleware=[Middleware(CoalescingMiddleware)])
    async with asyncio.timeout(1):
        (answer,) = await asking(app, "/")
    assert answer.text == "whole of part"


async def test_the_app_changing_a_requests_headers_does_not_change_what_it_asked() -> None:
    calls = 0

    async def greeting(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal calls
        calls += 1
        french = (b"accept-language", b"fr") in scope["headers"]
        # Moved out of the headers in place, as a layer that reads a header into state might.
        scope["headers"][:] = [each for each in scope["headers"] if each[0] != b"accept-language"]
        await asyncio.sleep(0.01)
        body = b"bonjour" if french else b"hello"
        headers = [(b"content-length", str(len(body)).encode()), (b"vary", b"Accept-Language")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    app = CoalescingMiddleware(greeting)
    in_french, in_none = Recorded(), Recorded()
    await asyncio.gather(
        app(request_for("/", (b"accept-language", b"fr")), nothing_more, in_french.take),
        app(request_for(), nothing_more, in_none.take),
    )
    assert (in_french.messages[-1]["body"], in_none.messages[-1]["body"]) == (b"bonjour", b"hello")


async def test_a_request_that_asks_for_a_fresh_answer_is_given_one() -> None:
    door = Door()

    async def page(request: Request) -> Response:
        return PlainTextResponse(str(await door.through()))

    app = Starlette(routes=[Route("/", page)], middleware=[Middleware(CoalescingMiddleware)])
    first = asyncio.create_task(asking(app, "/"))
    await until(lambda: door.inside == 1)
    # What a browser sends on reload, and what a client sends to read its own write.
    fresh = asyncio.create_task(asking(app, "/", **{"Cache-Control": "no-cache"}))
    await until(lambda: door.inside == 2)
    door.open.set()
    await asyncio.gather(first, fresh)


async def test_a_response_held_for_others_has_started_as_far_as_a_deadline_outside_can_tell() -> (
    None
):
    # Not a failing test of a defect to fix in code: it shows what the docstring has to say.
    inner, first, second = Slow(), Recorded(), Recorded()
    app = DeadlineMiddleware(CoalescingMiddleware(inner), deadline=Deadline(0.05))
    one = asyncio.create_task(app(request_for(), nothing_more, first.take))
    other = asyncio.create_task(app(request_for(), nothing_more, second.take))
    await asyncio.sleep(0.1)  # the app started its response at once; its body takes longer
    inner.finish.set()
    await asyncio.gather(one, other)
    assert first.messages[0]["status"] == 200  # as it is with nobody waiting


class TellsOriginsApartAndDoesNotSay:
    """An app that answers by `Origin`, and whose response says nothing of it.

    Starlette's `CORSMiddleware` before 1.7 is one: a request with no `Origin` is
    answered with no `Vary`.
    """

    def __init__(self) -> None:
        self.calls = 0
        self.finish = asyncio.Event()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.calls += 1
        origins = [value for name, value in scope["headers"] if name == b"origin"]
        allowed = [(b"access-control-allow-origin", origin) for origin in origins]
        await self.finish.wait()
        headers = [(b"content-length", b"4"), *allowed]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": b"made"})


async def test_requests_from_two_origins_are_two_requests() -> None:
    inner, server_side, browser = TellsOriginsApartAndDoesNotSay(), Recorded(), Recorded()
    app = CoalescingMiddleware(inner)
    origin = (b"origin", b"https://shop.example")
    both = [
        asyncio.create_task(app(request_for(), nothing_more, server_side.take)),
        asyncio.create_task(app(request_for("/", origin), nothing_more, browser.take)),
    ]
    await asyncio.sleep(0.01)
    inner.finish.set()
    await asyncio.gather(*both)
    assert inner.calls == 2
    assert (b"access-control-allow-origin", b"https://shop.example") in browser.messages[0][
        "headers"
    ]


async def test_a_request_that_asks_for_nothing_stored_is_given_an_answer_of_its_own() -> None:
    inner = Slow()
    app = CoalescingMiddleware(inner)
    fresh = (b"cache-control", b"max-age=60, no-store")
    both = [
        asyncio.create_task(app(request_for(), nothing_more, Recorded().take)),
        asyncio.create_task(app(request_for("/", fresh), nothing_more, Recorded().take)),
    ]
    await until(lambda: inner.calls == 2)
    inner.finish.set()
    await asyncio.gather(*both)


async def test_a_reload_is_answered_by_another_as_any_request_is() -> None:
    # A browser sends `max-age=0` with every reload. Taken for "make it again", a page
    # that many reload at once would be made once for each of them.
    inner = Slow()
    app = CoalescingMiddleware(inner)
    reload = (b"cache-control", b"max-age=0")
    both = [
        asyncio.create_task(app(request_for("/", reload), nothing_more, Recorded().take)),
        asyncio.create_task(app(request_for("/", reload), nothing_more, Recorded().take)),
    ]
    await asyncio.sleep(0.01)
    inner.finish.set()
    await asyncio.gather(*both)
    assert inner.calls == 1
