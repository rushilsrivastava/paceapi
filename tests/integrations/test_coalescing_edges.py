"""What `CoalescingMiddleware` does not share, and what it does when the first request fails."""

import asyncio
import threading
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from paceapi.integrations.starlette import CoalescingMiddleware
from tests.integrations.test_held_places import Door, asking, until

pytestmark = pytest.mark.anyio


def answering(door: Door, make: Callable[[], Response], **options: object) -> Starlette:
    """An app that answers every request with what `make` gives, once it is through the door."""

    async def page(request: Request) -> Response:
        await door.through()
        return make()

    return Starlette(
        routes=[Route("/", page)],
        middleware=[Middleware(CoalescingMiddleware, **options)],  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType] - passed through as given
    )


async def two_at_once(app: ASGIApp, door: Door, **headers: str) -> list[httpx.Response]:
    """Ask twice at the same moment, and open the door once the second has had time to wait."""
    both = asyncio.create_task(asking(app, "/", "/", **headers))
    await until(lambda: door.inside == 1)
    await asyncio.sleep(0.01)
    assert door.inside == 1  # whatever comes of it, the second waited for the first
    door.open.set()
    return await both


def with_headers(**headers: str) -> Callable[[], Response]:
    return lambda: PlainTextResponse("made", headers=headers)


def with_a_cookie() -> Response:
    response = PlainTextResponse("made")
    response.set_cookie("session", "one-callers-own")
    return response


def streamed() -> Response:
    async def body() -> AsyncIterator[bytes]:
        yield b"made"

    return StreamingResponse(body(), media_type="text/plain")


@pytest.mark.parametrize(
    "make",
    [
        lambda: PlainTextResponse("made", 404),
        lambda: PlainTextResponse("made", 500),
        lambda: PlainTextResponse("made", 302, {"Location": "/elsewhere"}),
        lambda: Response(b"ma", 206, {"Content-Range": "bytes 0-1/4"}),
        with_a_cookie,
        with_headers(**{"Cache-Control": "no-store"}),
        with_headers(**{"Cache-Control": "max-age=60, no-cache"}),
        with_headers(**{"Cache-Control": "private"}),
        with_headers(Vary="*"),
        with_headers(Vary="Accept, *"),
        streamed,
    ],
    ids=[
        "not found",
        "failed",
        "elsewhere",
        "a part",
        "a cookie",
        "no-store",
        "no-cache",
        "private",
        "vary on everything",
        "vary on everything among others",
        "a stream",
    ],
)
async def test_a_response_that_is_not_to_be_shared_is_the_first_callers_alone(
    make: Callable[[], Response],
) -> None:
    door = Door()
    first, second = await two_at_once(answering(door, make), door)
    assert door.inside == 2  # the one that waited asked the app itself
    assert first.status_code == second.status_code == make().status_code
    assert first.content == second.content


async def test_a_private_response_is_shared_among_one_callers_own_requests() -> None:
    door = Door()
    app = answering(door, with_headers(**{"Cache-Control": "private"}))
    first, second = await two_at_once(app, door, Authorization="Bearer a")
    assert door.inside == 1
    assert first.headers["cache-control"] == second.headers["cache-control"] == "private"


async def test_a_response_longer_than_is_held_is_not_shared() -> None:
    door = Door()
    app = answering(door, lambda: PlainTextResponse("x" * 11), max_body=10)
    assert [answer.text for answer in await two_at_once(app, door)] == ["x" * 11, "x" * 11]
    assert door.inside == 2


@pytest.mark.parametrize(("length", "reached"), [(1_048_576, 1), (1_048_577, 2)])
async def test_a_megabyte_is_the_most_that_is_held_unless_told_otherwise(
    length: int, reached: int
) -> None:
    door = Door()
    app = answering(door, lambda: PlainTextResponse("x" * length))
    assert [len(answer.content) for answer in await two_at_once(app, door)] == [length, length]
    assert door.inside == reached


async def test_a_response_as_long_as_is_held_is_shared() -> None:
    door = Door()
    app = answering(door, lambda: PlainTextResponse("x" * 10), max_body=10)
    assert [answer.text for answer in await two_at_once(app, door)] == ["x" * 10, "x" * 10]
    assert door.inside == 1


async def test_a_response_that_depends_on_a_header_goes_to_whoever_sent_the_same() -> None:
    door = Door()
    app = answering(door, with_headers(Vary="Accept, Accept-Language"))
    french = {"Accept-Language": "fr"}
    first = asyncio.create_task(asking(app, "/", **french))
    await until(lambda: door.inside == 1)
    same = asyncio.create_task(asking(app, "/", **french))
    other = asyncio.create_task(asking(app, "/", **{"Accept-Language": "en"}))
    await asyncio.sleep(0.01)
    assert door.inside == 1  # both wait: what it depends on is known only once it is made
    door.open.set()
    for answers in (await first, await same, await other):
        assert [answer.text for answer in answers] == ["made"]
    assert door.inside == 2  # the one who asked in English asked the app itself


async def test_whoever_waits_for_a_stream_is_let_go_when_it_starts() -> None:
    door, finish, calls = Door(), asyncio.Event(), 0

    async def page(request: Request) -> Response:
        nonlocal calls
        calls += 1
        mine = calls

        async def body() -> AsyncIterator[bytes]:
            yield b"begun"
            if mine == 1:
                await finish.wait()  # the first one's stream goes on and on

        await door.through()
        return StreamingResponse(body(), media_type="text/plain")

    app = Starlette(routes=[Route("/", page)], middleware=[Middleware(CoalescingMiddleware)])
    first = asyncio.create_task(asking(app, "/"))
    await until(lambda: door.inside == 1)
    second = asyncio.create_task(asking(app, "/"))
    await asyncio.sleep(0.01)
    assert calls == 1
    door.open.set()
    async with asyncio.timeout(1):
        (answer,) = await second  # answered, though the first is still being sent
    assert answer.text == "begun"
    assert not first.done()
    finish.set()
    assert [answer.text for answer in await first] == ["begun"]


async def test_the_first_request_failing_leaves_the_others_to_ask_for_themselves() -> None:
    door, calls = Door(), 0

    async def page(request: Request) -> Response:
        nonlocal calls
        calls += 1
        mine = calls
        await door.through()
        if mine == 1:
            msg = "the database is away"
            raise RuntimeError(msg)
        return PlainTextResponse("made")

    app = Starlette(routes=[Route("/", page)], middleware=[Middleware(CoalescingMiddleware)])
    first = asyncio.create_task(asking(app, "/"))
    await until(lambda: door.inside == 1)
    second = asyncio.create_task(asking(app, "/"))
    await asyncio.sleep(0.01)
    assert calls == 1
    door.open.set()
    with pytest.raises(RuntimeError, match="the database is away"):
        await first
    assert [answer.text for answer in await second] == ["made"]
    assert calls == 2
    # And the next two to ask together are answered by one again.
    door.open.clear()
    assert [answer.text for answer in await two_at_once_more(app, door, 3)] == ["made", "made"]
    assert calls == 3


async def two_at_once_more(app: ASGIApp, door: Door, inside: int) -> list[httpx.Response]:
    both = asyncio.create_task(asking(app, "/", "/"))
    await until(lambda: door.inside == inside)
    await asyncio.sleep(0.01)
    door.open.set()
    return await both


async def test_the_first_request_being_cancelled_leaves_the_others_to_ask_for_themselves() -> None:
    door = Door()
    app = answering(door, lambda: PlainTextResponse("made"))
    first = asyncio.create_task(asking(app, "/"))
    await until(lambda: door.inside == 1)
    second = asyncio.create_task(asking(app, "/"))
    await asyncio.sleep(0.01)
    assert door.inside == 1
    first.cancel()
    await until(lambda: door.inside == 2)  # the one that waited is at the door itself now
    door.open.set()
    assert [answer.text for answer in await second] == ["made"]
    with pytest.raises(asyncio.CancelledError):
        await first


async def test_a_request_that_stops_waiting_takes_nothing_from_the_others() -> None:
    door = Door()
    app = answering(door, lambda: PlainTextResponse("made"))
    first = asyncio.create_task(asking(app, "/"))
    await until(lambda: door.inside == 1)
    gives_up = asyncio.create_task(asking(app, "/"))
    stays = asyncio.create_task(asking(app, "/"))
    await asyncio.sleep(0.01)
    gives_up.cancel()
    await asyncio.sleep(0.01)
    door.open.set()
    assert [answer.text for answer in [*await first, *await stays]] == ["made", "made"]
    assert door.inside == 1
    with pytest.raises(asyncio.CancelledError):
        await gives_up


def request_for(path: str = "/", *headers: tuple[bytes, bytes], **more: object) -> Scope:
    return {
        "type": "http",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"test"), *headers],
        **more,
    }


async def nothing_more() -> Message:
    return {"type": "http.request", "body": b"", "more_body": False}


class Slow:
    """An app that starts its response, and sends the body when it is told to."""

    def __init__(self, *start: tuple[bytes, bytes], **more: object) -> None:
        self.headers = list(start) or [(b"content-length", b"4")]
        self.more = more
        self.calls = 0
        self.begin = asyncio.Event()
        self.begin.set()
        self.finish = asyncio.Event()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.calls += 1
        await asyncio.sleep(0)
        await self.begin.wait()
        start = {"type": "http.response.start", "status": 200, "headers": self.headers}
        await send({**start, **self.more})
        await self.finish.wait()
        await send({"type": "http.response.body", "body": b"made"})


class Recorded:
    """What was sent to one caller."""

    def __init__(self) -> None:
        self.messages: list[Message] = []

    async def take(self, message: Message) -> None:
        self.messages.append(message)


async def test_a_response_nobody_is_waiting_for_is_passed_on_as_it_comes() -> None:
    inner, first, late = Slow(), Recorded(), Recorded()
    app = CoalescingMiddleware(inner)
    alone = asyncio.create_task(app(request_for(), nothing_more, first.take))
    await until(lambda: len(first.messages) == 1)  # its start is out before its body is made
    # Whoever asks now is too late to share it, and begins again.
    second = asyncio.create_task(app(request_for(), nothing_more, late.take))
    await until(lambda: inner.calls == 2)
    inner.finish.set()
    await asyncio.gather(alone, second)
    assert [message["type"] for message in first.messages] == [
        "http.response.start",
        "http.response.body",
    ]
    assert late.messages[-1]["body"] == b"made"


async def test_a_response_someone_is_waiting_for_is_held_until_it_is_whole() -> None:
    inner, first, second = Slow(), Recorded(), Recorded()
    app = CoalescingMiddleware(inner)
    one = asyncio.create_task(app(request_for(), nothing_more, first.take))
    other = asyncio.create_task(app(request_for(), nothing_more, second.take))
    await asyncio.sleep(0.01)
    assert inner.calls == 1
    assert first.messages == []  # held: the start alone does not say it will end well
    inner.finish.set()
    await asyncio.gather(one, other)
    for sent in (first, second):
        assert [message["type"] for message in sent.messages] == [
            "http.response.start",
            "http.response.body",
        ]
        assert sent.messages[1]["body"] == b"made"


@pytest.mark.parametrize(
    ("headers", "more"),
    [
        ([(b"content-type", b"text/plain")], {}),
        ([(b"content-length", b"4"), (b"content-length", b"4")], {}),
        ([(b"content-length", b"four")], {}),
        ([(b"content-length", b"4")], {"trailers": True}),
    ],
    ids=["no length", "two lengths", "a length that is no number", "trailers"],
)
async def test_a_response_whose_length_cannot_be_told_is_not_held(
    headers: list[tuple[bytes, bytes]], more: dict[str, object]
) -> None:
    inner, first, second = Slow(*headers, **more), Recorded(), Recorded()
    app = CoalescingMiddleware(inner)
    one = asyncio.create_task(app(request_for(), nothing_more, first.take))
    other = asyncio.create_task(app(request_for(), nothing_more, second.take))
    await until(lambda: len(first.messages) == 1)  # passed on at once, though one waits
    await until(lambda: inner.calls == 2)  # and the one that waited asks the app itself
    inner.finish.set()
    await asyncio.gather(one, other)
    assert second.messages[-1]["body"] == b"made"


@pytest.mark.parametrize("header", [(b"content-length", b"4"), (b"transfer-encoding", b"chunked")])
async def test_a_get_that_says_it_has_a_body_always_reaches_the_app(
    header: tuple[bytes, bytes],
) -> None:
    inner, first, second = Slow(), Recorded(), Recorded()
    app = CoalescingMiddleware(inner)
    one = asyncio.create_task(app(request_for("/", header), nothing_more, first.take))
    other = asyncio.create_task(app(request_for("/", header), nothing_more, second.take))
    await until(lambda: inner.calls == 2)
    inner.finish.set()
    await asyncio.gather(one, other)


async def test_a_get_that_says_its_body_is_empty_is_as_any_other() -> None:
    inner, first, second = Slow(), Recorded(), Recorded()
    app = CoalescingMiddleware(inner)
    empty = (b"content-length", b"0")
    one = asyncio.create_task(app(request_for("/", empty), nothing_more, first.take))
    other = asyncio.create_task(app(request_for("/", empty), nothing_more, second.take))
    await asyncio.sleep(0.01)
    inner.finish.set()
    await asyncio.gather(one, other)
    assert inner.calls == 1


@pytest.mark.parametrize(
    ("options", "error", "message"),
    [
        ({"vary": "Accept"}, TypeError, "vary must be a list of header names"),
        ({"vary": [1]}, TypeError, "vary must be a list of header names"),
        ({"vary": None}, TypeError, "vary must be a list of header names"),
        ({"credentials": "Cookie"}, TypeError, "credentials must be a list of header names"),
        ({"credentials": [b"Cookie"]}, TypeError, "credentials must be a list of header names"),
        ({"max_body": 1.5}, TypeError, "max_body must be a whole number of bytes"),
        ({"max_body": True}, TypeError, "max_body must be a whole number of bytes"),
        ({"max_body": 0}, ValueError, "max_body must be at least 1"),
    ],
)
def test_options_that_make_no_sense_are_refused(
    options: dict[str, object], error: type[Exception], message: str
) -> None:
    with pytest.raises(error, match=message):
        CoalescingMiddleware(Slow(), **options)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType] - wrong on purpose


@pytest.mark.parametrize(
    ("one", "other"),
    [
        (request_for(scheme="http"), request_for(scheme="https")),
        (request_for(root_path="/v1"), request_for(root_path="/v2")),
        (request_for(query_string=b"page=1"), request_for(query_string=b"page=2")),
    ],
    ids=["scheme", "where the app is mounted", "query"],
)
async def test_what_else_tells_requests_apart(one: Scope, other: Scope) -> None:
    inner = Slow()
    app = CoalescingMiddleware(inner)
    both = [
        asyncio.create_task(app(one, nothing_more, Recorded().take)),
        asyncio.create_task(app(other, nothing_more, Recorded().take)),
    ]
    await until(lambda: inner.calls == 2)
    inner.finish.set()
    await asyncio.gather(*both)


async def test_every_value_of_a_header_counts() -> None:
    inner = Slow()
    app = CoalescingMiddleware(inner, vary=["Accept-Language"])
    french = (b"accept-language", b"fr")
    one = request_for("/", french, (b"accept-language", b"en"))
    other = request_for("/", french, (b"accept-language", b"de"))
    both = [
        asyncio.create_task(app(one, nothing_more, Recorded().take)),
        asyncio.create_task(app(other, nothing_more, Recorded().take)),
    ]
    await until(lambda: inner.calls == 2)
    inner.finish.set()
    await asyncio.gather(*both)


async def test_a_response_whose_waiters_have_all_gone_is_passed_on_as_it_comes() -> None:
    inner, first = Slow(), Recorded()
    inner.begin.clear()
    app = CoalescingMiddleware(inner)
    one = asyncio.create_task(app(request_for(), nothing_more, first.take))
    gives_up = asyncio.create_task(app(request_for(), nothing_more, Recorded().take))
    await asyncio.sleep(0.01)
    assert inner.calls == 1
    gives_up.cancel()
    await asyncio.sleep(0.01)
    inner.begin.set()
    await until(lambda: len(first.messages) == 1)  # not held: nobody is waiting any more
    inner.finish.set()
    await one
    with pytest.raises(asyncio.CancelledError):
        await gives_up


async def test_a_response_that_says_it_is_too_long_is_not_held() -> None:
    inner, first, second = Slow((b"content-length", b"11")), Recorded(), Recorded()
    app = CoalescingMiddleware(inner, max_body=10)
    one = asyncio.create_task(app(request_for(), nothing_more, first.take))
    other = asyncio.create_task(app(request_for(), nothing_more, second.take))
    await until(lambda: len(first.messages) == 1)  # passed on at once, though one waits
    await until(lambda: inner.calls == 2)
    inner.finish.set()
    await asyncio.gather(one, other)


class Halts:
    """An app that starts a response, and is done without having finished it."""

    def __init__(self) -> None:
        self.calls = 0
        self.begin = asyncio.Event()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.calls += 1
        await self.begin.wait()
        headers = [(b"content-length", b"4")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})


async def test_what_was_held_of_a_response_that_never_ended_is_passed_on() -> None:
    inner, first, second = Halts(), Recorded(), Recorded()
    app = CoalescingMiddleware(inner)
    one = asyncio.create_task(app(request_for(), nothing_more, first.take))
    other = asyncio.create_task(app(request_for(), nothing_more, second.take))
    await asyncio.sleep(0.01)
    assert inner.calls == 1
    inner.begin.set()
    await asyncio.gather(one, other)
    assert inner.calls == 2  # nothing whole to share: the one that waited asked for itself
    for sent in (first, second):
        assert [message["type"] for message in sent.messages] == ["http.response.start"]


def test_a_request_on_another_event_loop_does_not_wait_on_this_ones() -> None:
    # Two loops in one process, as two test clients in two threads have. What one is
    # waiting on cannot be waited on from the other.
    calls, inside, let_go = 0, threading.Event(), threading.Event()

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            inside.set()
            await asyncio.to_thread(let_go.wait)
        headers = [(b"content-length", b"4")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": b"made"})

    app = CoalescingMiddleware(inner)

    async def ask() -> list[Message]:
        sent = Recorded()
        await app(request_for(), nothing_more, sent.take)
        return sent.messages

    with ThreadPoolExecutor(1) as elsewhere:
        first = elsewhere.submit(asyncio.run, ask())
        assert inside.wait(5)
        second = asyncio.run(ask())  # on a loop of its own, while the first is in the app
        let_go.set()
        assert first.result(5)[-1]["body"] == b"made"
    assert second[-1]["body"] == b"made"
    assert calls == 2
