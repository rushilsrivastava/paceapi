"""Requests that ask on a condition, or for a part, and what else tells two requests apart."""

import asyncio

import pytest
from starlette.types import Message, Receive, Scope, Send

from paceapi.integrations.starlette import CoalescingMiddleware
from tests.integrations.test_coalescing_edges import Recorded, nothing_more, request_for

pytestmark = pytest.mark.anyio


class Versioned:
    """An app with one thing to give, which it gives when it is let, on the terms it is asked on."""

    def __init__(self) -> None:
        self.asked: list[dict[bytes, bytes]] = []
        self.begin = asyncio.Event()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = dict(scope["headers"])
        self.asked.append(headers)
        await self.begin.wait()
        if headers.get(b"if-none-match") == b'"v1"':
            await send(
                {"type": "http.response.start", "status": 304, "headers": [(b"etag", b'"v1"')]}
            )
            await send({"type": "http.response.body", "body": b""})
            return
        made = [(b"content-length", b"4"), (b"etag", b'"v1"')]
        await send({"type": "http.response.start", "status": 200, "headers": made})
        await send({"type": "http.response.body", "body": b"made"})


async def together(inner: Versioned, *scopes: Scope) -> list[list[Message]]:
    """Ask one app for several things: the first, and the rest while it is in the app."""
    app = CoalescingMiddleware(inner)
    sent = [Recorded() for _ in scopes]
    asking: list[asyncio.Future[None]] = []
    for scope, to in zip(scopes, sent, strict=True):
        asking.append(asyncio.ensure_future(app(scope, nothing_more, to.take)))
        await asyncio.sleep(0)
    await asyncio.sleep(0.01)
    inner.begin.set()
    await asyncio.gather(*asking)
    return [each.messages for each in sent]


async def test_a_request_on_a_condition_is_not_sent_what_was_made_without_one() -> None:
    # Its copy of the thing is the one the app has: it is to be told so, in a 304, and
    # not sent the whole of it again.
    inner = Versioned()
    plain, conditional = await together(
        inner, request_for(), request_for("/", (b"if-none-match", b'"v1"'))
    )
    assert plain[0]["status"] == 200
    assert conditional[0]["status"] == 304
    assert len(inner.asked) == 2


@pytest.mark.parametrize(
    "condition",
    [
        (b"if-none-match", b'"v0"'),
        (b"if-modified-since", b"Wed, 02 Dec 2026 10:00:00 GMT"),
        (b"if-match", b'"v1"'),
        (b"if-unmodified-since", b"Wed, 02 Dec 2026 10:00:00 GMT"),
        (b"if-range", b'"v1"'),
        (b"range", b"bytes=0-1"),
    ],
)
async def test_what_a_request_asks_on_or_for_a_part_of_tells_it_from_one_that_does_not(
    condition: tuple[bytes, bytes],
) -> None:
    inner = Versioned()
    await together(inner, request_for(), request_for("/", condition))
    assert len(inner.asked) == 2  # each is answered on its own terms


async def test_requests_on_the_same_condition_are_still_answered_by_one() -> None:
    inner = Versioned()
    stale = (b"if-none-match", b'"v0"')
    one, other = await together(inner, request_for("/", stale), request_for("/", stale))
    assert len(inner.asked) == 1
    assert one[-1]["body"] == other[-1]["body"] == b"made"


async def test_paths_that_differ_only_as_they_were_written_are_two_things() -> None:
    # A server gives the path with its escapes read, and beside it the path as it was
    # sent. An app that reads the second can tell `a%2Fb` from `a/b`.
    inner = Versioned()
    escaped = request_for("/objects/a/b", raw_path=b"/objects/a%2Fb")
    plain = request_for("/objects/a/b", raw_path=b"/objects/a/b")
    await together(inner, escaped, plain)
    assert len(inner.asked) == 2


async def test_a_message_the_app_uses_again_is_kept_as_it_was_when_it_was_sent() -> None:
    # An app may send one dictionary twice, changed in between.
    begin = asyncio.Event()

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        await begin.wait()
        await send(
            {"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"4")]}
        )
        piece: Message = {"type": "http.response.body", "body": b"ab", "more_body": True}
        await send(piece)
        piece["body"], piece["more_body"] = b"cd", False
        await send(piece)

    app = CoalescingMiddleware(inner)
    first, waiting = Recorded(), Recorded()
    one = asyncio.ensure_future(app(request_for(), nothing_more, first.take))
    await asyncio.sleep(0)
    other = asyncio.ensure_future(app(request_for(), nothing_more, waiting.take))
    await asyncio.sleep(0.01)
    begin.set()
    await asyncio.gather(one, other)
    assert b"".join(message.get("body", b"") for message in first.messages[1:]) == b"abcd"
    assert waiting.messages[-1]["body"] == b"abcd"


async def test_whoever_waits_is_let_go_before_an_unfinished_body_is_sent_on() -> None:
    # The app is done and its body is not whole: there is nothing to share. Whoever was
    # waiting asks the app at once, and does not wait on how fast the first caller takes
    # what had been kept back for it.
    calls, begin, taking = 0, asyncio.Event(), asyncio.Event()

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            await begin.wait()
        start = [(b"content-length", b"4")]
        await send({"type": "http.response.start", "status": 200, "headers": start})
        if calls == 1:
            await send({"type": "http.response.body", "body": b"ab", "more_body": True})
            return  # and no more: two bytes short of what it said
        await send({"type": "http.response.body", "body": b"made"})

    async def slowly(message: Message) -> None:
        if message["type"] == "http.response.body":
            await taking.wait()  # a caller that is slow to take its body

    app = CoalescingMiddleware(inner)
    waiting = Recorded()
    one = asyncio.ensure_future(app(request_for(), nothing_more, slowly))
    await asyncio.sleep(0)
    other = asyncio.ensure_future(app(request_for(), nothing_more, waiting.take))
    await asyncio.sleep(0.01)
    begin.set()
    try:
        await asyncio.wait_for(other, 1)
    except TimeoutError:
        pytest.fail("whoever waited is still waiting on the first caller")
    finally:
        taking.set()
        await one
    assert calls == 2
    assert waiting.messages[-1]["body"] == b"made"
