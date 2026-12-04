"""What each caller of `CoalescingMiddleware` is sent, and the edges of what it shares."""

import asyncio

import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route
from starlette.types import Message, Receive, Scope, Send

from paceapi.integrations.starlette import CoalescingMiddleware
from tests.integrations.test_coalescing_edges import (
    Recorded,
    Slow,
    answering,
    nothing_more,
    request_for,
    two_at_once,
    with_headers,
)
from tests.integrations.test_held_places import Door, asking, until

pytestmark = pytest.mark.anyio


def written_out(sent: Recorded, edit: tuple[bytes, bytes]) -> Send:
    """A caller's connection with something outside the middleware that edits headers in place.

    Starlette's `GZipMiddleware` and `BaseHTTPMiddleware` both edit the list a start
    carries, and a server writes the headers out the moment the start reaches it.
    """

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            message["headers"].append(edit)
            message = {**message, "headers": list(message["headers"])}
        await sent.take(message)

    return send


async def test_each_caller_is_sent_headers_of_its_own() -> None:
    inner, first, second, third = Slow(), Recorded(), Recorded(), Recorded()
    app = CoalescingMiddleware(inner)
    callers = [
        asyncio.create_task(app(request_for(), nothing_more, written_out(sent, cookie)))
        for sent, cookie in (
            (first, (b"set-cookie", b"visitor=alice")),
            (second, (b"set-cookie", b"visitor=bob")),
            (third, (b"set-cookie", b"visitor=carol")),
        )
    ]
    await asyncio.sleep(0.01)
    assert inner.calls == 1
    inner.finish.set()
    await asyncio.gather(*callers)

    def cookies(sent: Recorded) -> list[bytes]:
        return [value for name, value in sent.messages[0]["headers"] if name == b"set-cookie"]

    assert cookies(first) == [b"visitor=alice"]
    assert cookies(second) == [b"visitor=bob"]  # and not alice's as well
    assert cookies(third) == [b"visitor=carol"]


async def test_inside_gzip_every_caller_is_sent_a_body_its_headers_describe() -> None:
    door = Door()

    async def page(request: Request) -> Response:
        await door.through()
        return PlainTextResponse("x" * 2000)

    app = Starlette(
        routes=[Route("/", page)],
        middleware=[Middleware(GZipMiddleware), Middleware(CoalescingMiddleware)],
    )
    answers = await two_at_once(app, door, **{"Accept-Encoding": "gzip"})
    assert door.inside == 1
    assert [answer.text for answer in answers] == ["x" * 2000, "x" * 2000]


async def test_inside_a_middleware_that_sets_a_cookie_each_caller_is_sent_their_own() -> None:
    class Visitor(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
            response = await call_next(request)
            response.set_cookie("visitor", request.headers["x-who"])
            return response

    door = Door()

    async def page(request: Request) -> Response:
        await door.through()
        return PlainTextResponse("hello")

    app = Starlette(
        routes=[Route("/", page)],
        middleware=[Middleware(Visitor), Middleware(CoalescingMiddleware)],
    )
    sent = {who: Recorded() for who in (b"alice", b"bob")}

    def taking(who: bytes) -> Send:
        async def send(message: Message) -> None:
            if message["type"] == "http.response.start":  # written out now, as a server does
                message = {**message, "headers": list(message["headers"])}
            await sent[who].take(message)

        return send

    async def receive() -> Message:
        await asyncio.Event().wait()
        raise AssertionError

    callers: list[asyncio.Task[None]] = []
    for who in sent:
        callers.append(
            asyncio.create_task(app(request_for("/", (b"x-who", who)), receive, taking(who)))
        )
        await asyncio.sleep(0.01)
    assert door.inside == 1
    door.open.set()
    await asyncio.gather(*callers)
    for who, theirs in sent.items():
        start = next(m for m in theirs.messages if m["type"] == "http.response.start")
        cookies = [value for name, value in start["headers"] if name == b"set-cookie"]
        assert cookies == [b"visitor=" + who + b"; Path=/; SameSite=lax"]


async def test_a_length_in_digits_that_are_not_ascii_is_no_length() -> None:
    # "²".isdigit() is true, and int("²") is an error.
    inner, first, second = Slow((b"content-length", b"\xb2")), Recorded(), Recorded()
    app = CoalescingMiddleware(inner)
    one = asyncio.create_task(app(request_for(), nothing_more, first.take))
    other = asyncio.create_task(app(request_for(), nothing_more, second.take))
    await until(lambda: len(first.messages) == 1)
    await until(lambda: inner.calls == 2)
    inner.finish.set()
    await asyncio.gather(one, other)


async def test_every_value_of_a_header_a_response_depends_on_counts() -> None:
    inner = Slow((b"content-length", b"4"), (b"vary", b"Accept-Language"))
    app = CoalescingMiddleware(inner)
    french = (b"accept-language", b"fr")
    one = request_for("/", french, (b"accept-language", b"en"))
    other = request_for("/", french, (b"accept-language", b"de"))
    both = [
        asyncio.create_task(app(one, nothing_more, Recorded().take)),
        asyncio.create_task(app(other, nothing_more, Recorded().take)),
    ]
    await asyncio.sleep(0.01)
    assert inner.calls == 1  # it waited: what the response depends on is not known yet
    inner.finish.set()
    await asyncio.gather(*both)
    assert inner.calls == 2


async def test_a_header_named_in_vary_is_not_a_credential() -> None:
    door = Door()
    private = with_headers(**{"Cache-Control": "private"})
    app = answering(door, private, vary=["Accept-Language"])
    await two_at_once(app, door, **{"Accept-Language": "fr"})
    assert door.inside == 2  # for one caller, and nothing says these two are one


async def test_a_response_that_turns_out_longer_than_is_held_is_let_go() -> None:
    calls = 0

    async def lies(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        headers = [(b"content-length", b"4")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": b"x" * 11})

    app = CoalescingMiddleware(lies, max_body=10)
    first, second = Recorded(), Recorded()
    await asyncio.gather(
        app(request_for(), nothing_more, first.take),
        app(request_for(), nothing_more, second.take),
    )
    assert calls == 2  # eleven bytes are more than are held, whatever it said
    assert [message.get("body") for message in first.messages] == [None, b"x" * 11]


async def test_whoever_waits_is_answered_though_the_first_caller_is_slow_to_receive() -> None:
    inner, second, receiving = Slow(), Recorded(), asyncio.Event()

    async def slowly(message: Message) -> None:
        # A server takes the start of a response without waiting on its client. It is
        # the body that waits for a client that is slow to read.
        if message["type"] == "http.response.body":
            await receiving.wait()

    app = CoalescingMiddleware(inner)
    one = asyncio.create_task(app(request_for(), nothing_more, slowly))
    other = asyncio.create_task(app(request_for(), nothing_more, second.take))
    await asyncio.sleep(0.01)
    inner.finish.set()
    async with asyncio.timeout(1):
        await other
    assert second.messages[-1]["body"] == b"made"
    assert not one.done()
    receiving.set()
    await one


async def test_one_credential_is_not_another_with_the_same_value() -> None:
    door = Door()
    app = answering(door, lambda: PlainTextResponse("made"))
    one = asyncio.create_task(asking(app, "/", Authorization="same"))
    other = asyncio.create_task(asking(app, "/", Cookie="same"))
    await until(lambda: door.inside == 2)
    door.open.set()
    await asyncio.gather(one, other)


async def test_a_head_is_not_answered_with_a_get() -> None:
    inner = Slow()
    app = CoalescingMiddleware(inner)
    both = [
        asyncio.create_task(app(request_for(), nothing_more, Recorded().take)),
        asyncio.create_task(app(request_for(method="HEAD"), nothing_more, Recorded().take)),
    ]
    await until(lambda: inner.calls == 2)
    inner.finish.set()
    await asyncio.gather(*both)


async def test_an_app_that_is_done_having_sent_nothing_leaves_the_others_to_ask() -> None:
    calls, done = 0, asyncio.Event()

    async def silent(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal calls
        calls += 1
        await done.wait()

    app = CoalescingMiddleware(silent)
    both = [
        asyncio.create_task(app(request_for(), nothing_more, Recorded().take)),
        asyncio.create_task(app(request_for(), nothing_more, Recorded().take)),
    ]
    await asyncio.sleep(0.01)
    assert calls == 1
    done.set()
    async with asyncio.timeout(1):
        await asyncio.gather(*both)
    assert calls == 2


async def test_those_who_waited_for_nothing_all_ask_at_once() -> None:
    calls, first, rest = 0, asyncio.Event(), asyncio.Event()

    async def page(request: Request) -> Response:
        nonlocal calls
        calls += 1
        await (first if calls == 1 else rest).wait()
        return PlainTextResponse("made", headers={"Cache-Control": "no-store"})

    app = Starlette(routes=[Route("/", page)], middleware=[Middleware(CoalescingMiddleware)])
    three = asyncio.create_task(asking(app, "/", "/", "/"))
    await until(lambda: calls == 1)
    await asyncio.sleep(0.01)
    assert calls == 1
    first.set()
    await until(lambda: calls == 3)  # both of them, and not one behind the other
    rest.set()
    assert [answer.text for answer in await three] == ["made", "made", "made"]


async def test_what_a_server_leaves_out_of_a_scope_is_what_the_protocol_says() -> None:
    inner = Slow()
    app = CoalescingMiddleware(inner)
    said = request_for()
    left_out = {k: v for k, v in said.items() if k not in {"scheme", "root_path", "query_string"}}
    both = [
        asyncio.create_task(app(said, nothing_more, Recorded().take)),
        asyncio.create_task(app(left_out, nothing_more, Recorded().take)),
    ]
    await asyncio.sleep(0.01)
    inner.finish.set()
    await asyncio.gather(*both)
    assert inner.calls == 1


async def test_a_get_with_a_coded_body_always_reaches_the_app() -> None:
    inner = Slow()
    app = CoalescingMiddleware(inner)
    coded = (b"transfer-encoding", b"gzip, chunked")
    both = [
        asyncio.create_task(app(request_for("/", coded), nothing_more, Recorded().take)),
        asyncio.create_task(app(request_for("/", coded), nothing_more, Recorded().take)),
    ]
    await until(lambda: inner.calls == 2)
    inner.finish.set()
    await asyncio.gather(*both)


async def test_nothing_is_left_behind_once_a_request_is_over() -> None:
    inner = Slow()
    inner.finish.set()
    app = CoalescingMiddleware(inner)
    flights: dict[object, object] = vars(app)["_asking"]
    for page in range(50):
        await app(request_for(f"/{page}"), nothing_more, Recorded().take)
    assert len(flights) == 0
    # Nor when the first is cancelled with others waiting, nor when a waiter is.
    inner.finish.clear()
    first = asyncio.create_task(app(request_for(), nothing_more, Recorded().take))
    await asyncio.sleep(0.01)
    waiter = asyncio.create_task(app(request_for(), nothing_more, Recorded().take))
    gives_up = asyncio.create_task(app(request_for(), nothing_more, Recorded().take))
    await asyncio.sleep(0.01)
    assert len(flights) == 1
    gives_up.cancel()
    first.cancel()
    inner.finish.set()
    await asyncio.gather(first, waiter, gives_up, return_exceptions=True)
    assert len(flights) == 0


async def test_a_rate_limits_headers_are_the_first_callers_alone() -> None:
    # They say how many requests one caller has left, and whoever waited was not counted.
    limited = [
        (b"content-length", b"4"),
        (b"x-ratelimit-remaining", b"4"),
        (b"ratelimit", b"limit=5, remaining=4"),
        (b"x-made-by", b"the app"),
    ]
    inner, first, second = Slow(*limited), Recorded(), Recorded()
    app = CoalescingMiddleware(inner)
    one = asyncio.create_task(app(request_for(), nothing_more, first.take))
    other = asyncio.create_task(app(request_for(), nothing_more, second.take))
    await asyncio.sleep(0.01)
    inner.finish.set()
    await asyncio.gather(one, other)
    assert inner.calls == 1
    assert first.messages[0]["headers"] == limited
    assert second.messages[0]["headers"] == [(b"content-length", b"4"), (b"x-made-by", b"the app")]


async def test_a_response_shorter_than_it_said_is_not_shared() -> None:
    inner, first, second = Slow((b"content-length", b"40")), Recorded(), Recorded()
    app = CoalescingMiddleware(inner)
    one = asyncio.create_task(app(request_for(), nothing_more, first.take))
    other = asyncio.create_task(app(request_for(), nothing_more, second.take))
    await asyncio.sleep(0.01)
    inner.finish.set()
    await asyncio.gather(one, other)
    assert inner.calls == 2  # four bytes where forty were promised: nothing to pass on


async def test_a_credential_that_is_empty_names_nobody() -> None:
    door = Door()
    app = answering(door, with_headers(**{"Cache-Control": "private"}))
    await two_at_once(app, door, Authorization="")
    assert door.inside == 2  # for one caller, and nothing says these two are one


async def test_the_first_caller_is_sent_its_response_as_it_comes_though_others_wait() -> None:
    inner, first, second = Slow(), Recorded(), Recorded()
    app = CoalescingMiddleware(inner)
    one = asyncio.create_task(app(request_for(), nothing_more, first.take))
    other = asyncio.create_task(app(request_for(), nothing_more, second.take))
    await until(lambda: len(first.messages) == 1)  # its start is not kept back for anyone
    assert second.messages == []
    inner.finish.set()
    await asyncio.gather(one, other)
    assert inner.calls == 1
    assert [message["type"] for message in second.messages] == [
        "http.response.start",
        "http.response.body",
    ]


@pytest.mark.parametrize(
    "names", [["Authorization, Cookie"], ["Authorization "], ["Authorization:"], [""]]
)
@pytest.mark.parametrize("option", ["credentials", "vary"])
def test_a_header_name_that_could_never_be_one_is_refused(option: str, names: list[str]) -> None:
    with pytest.raises(ValueError, match=f"{option} must be a list of header names"):
        CoalescingMiddleware(Slow(), **{option: names})  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


class InPieces:
    """An app that sends what it is given, a message at a time, each when it is let."""

    def __init__(self, *messages: Message) -> None:
        self.messages = messages
        self.calls = 0
        self.steps = [asyncio.Event() for _ in messages]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.calls += 1
        mine = self.calls
        for step, message in zip(self.steps, self.messages, strict=True):
            if mine == 1:
                await step.wait()  # whoever asks for themselves afterwards is not held up
            await send(message)


START: Message = {
    "type": "http.response.start",
    "status": 200,
    "headers": [(b"content-length", b"8")],
}


def piece(body: bytes, *, more: bool) -> Message:
    return {"type": "http.response.body", "body": body, "more_body": more}


async def test_a_body_in_pieces_is_kept_back_until_it_is_whole_and_then_sent_to_everyone() -> None:
    inner = InPieces(START, piece(b"made", more=True), piece(b" now", more=False))
    first, second = Recorded(), Recorded()
    app = CoalescingMiddleware(inner)
    one = asyncio.create_task(app(request_for(), nothing_more, first.take))
    other = asyncio.create_task(app(request_for(), nothing_more, second.take))
    await asyncio.sleep(0.01)
    inner.steps[0].set()
    inner.steps[1].set()
    await asyncio.sleep(0.01)
    # The start has gone out. The first piece has not: the app is not to wait on how
    # fast one caller reads it while another waits on the app.
    assert [message["type"] for message in first.messages] == ["http.response.start"]
    assert second.messages == []
    inner.steps[2].set()
    await asyncio.gather(one, other)
    assert inner.calls == 1
    assert [message.get("body") for message in first.messages] == [None, b"made", b" now"]
    assert [message.get("body") for message in second.messages] == [None, b"made now"]


async def test_a_response_with_something_in_it_that_cannot_be_copied_is_not_shared() -> None:
    # Every byte it said it had, and then a file for the server to send as well.
    file: Message = {"type": "http.response.pathsend", "path": "/srv/report.pdf"}
    inner = InPieces(START, piece(b"made now", more=True), file)
    first, second = Recorded(), Recorded()
    app = CoalescingMiddleware(inner)
    one = asyncio.create_task(app(request_for(), nothing_more, first.take))
    other = asyncio.create_task(app(request_for(), nothing_more, second.take))
    await asyncio.sleep(0.01)
    for step in inner.steps:
        step.set()
    await asyncio.gather(one, other)
    assert inner.calls == 2  # the one that waited asked for itself
    for sent in (first, second):  # and each was sent what the app sent, in its order
        assert sent.messages == [START, piece(b"made now", more=True), file]


async def test_what_an_app_sends_before_its_response_is_passed_on_and_is_no_part_of_it() -> None:
    hint: Message = {"type": "http.response.early_hint", "links": [b"</style.css>; rel=preload"]}
    inner = InPieces(hint, START, piece(b"made now", more=False))
    first, second = Recorded(), Recorded()
    app = CoalescingMiddleware(inner)
    one = asyncio.create_task(app(request_for(), nothing_more, first.take))
    other = asyncio.create_task(app(request_for(), nothing_more, second.take))
    await asyncio.sleep(0.01)
    inner.steps[0].set()
    await until(lambda: first.messages == [hint])  # at once, to the caller it was sent for
    inner.steps[1].set()
    inner.steps[2].set()
    await asyncio.gather(one, other)
    assert inner.calls == 1
    assert [message["type"] for message in second.messages] == [
        "http.response.start",
        "http.response.body",
    ]


async def test_what_was_kept_back_of_a_body_that_never_ended_is_sent_to_its_caller() -> None:
    inner = InPieces(START, piece(b"made", more=True))
    first, second = Recorded(), Recorded()
    app = CoalescingMiddleware(inner)
    one = asyncio.create_task(app(request_for(), nothing_more, first.take))
    other = asyncio.create_task(app(request_for(), nothing_more, second.take))
    await asyncio.sleep(0.01)
    for step in inner.steps:
        step.set()
    await asyncio.gather(one, other)
    assert inner.calls == 2
    assert first.messages == [START, piece(b"made", more=True)]


async def test_a_body_that_outgrows_what_it_said_is_let_go_at_once() -> None:
    inner = InPieces(START, piece(b"x" * 11, more=True), piece(b"y", more=False))
    first, second = Recorded(), Recorded()
    app = CoalescingMiddleware(inner)
    one = asyncio.create_task(app(request_for(), nothing_more, first.take))
    other = asyncio.create_task(app(request_for(), nothing_more, second.take))
    await asyncio.sleep(0.01)
    inner.steps[0].set()
    inner.steps[1].set()
    # Eleven bytes where eight were promised: it is no longer kept back, for anyone.
    await until(lambda: first.messages == [START, piece(b"x" * 11, more=True)])
    await until(lambda: inner.calls == 2)
    inner.steps[2].set()
    await asyncio.gather(one, other)


async def test_with_nobody_waiting_a_body_goes_out_a_piece_at_a_time() -> None:
    inner, first = (
        InPieces(START, piece(b"made", more=True), piece(b" now", more=False)),
        Recorded(),
    )
    app = CoalescingMiddleware(inner)
    alone = asyncio.create_task(app(request_for(), nothing_more, first.take))
    inner.steps[0].set()
    inner.steps[1].set()
    await until(lambda: first.messages == [START, piece(b"made", more=True)])  # nothing kept back
    inner.steps[2].set()
    await alone


async def test_once_whoever_waited_has_gone_a_body_goes_out_a_piece_at_a_time() -> None:
    inner, first = (
        InPieces(START, piece(b"made", more=True), piece(b" now", more=False)),
        Recorded(),
    )
    app = CoalescingMiddleware(inner)
    one = asyncio.create_task(app(request_for(), nothing_more, first.take))
    gives_up = asyncio.create_task(app(request_for(), nothing_more, Recorded().take))
    await asyncio.sleep(0.01)
    gives_up.cancel()
    await asyncio.sleep(0.01)
    inner.steps[0].set()
    inner.steps[1].set()
    await until(lambda: first.messages == [START, piece(b"made", more=True)])  # nothing kept back
    inner.steps[2].set()
    await one
    with pytest.raises(asyncio.CancelledError):
        await gives_up


async def test_a_copy_nobody_waits_for_any_more_is_given_up_at_the_next_piece() -> None:
    # Someone was waiting when the response started, so its body is being kept back for
    # a copy. They have gone since. The first caller is not kept from its own response
    # for a copy nobody is there to be sent.
    inner = InPieces(
        START, piece(b"ma", more=True), piece(b"de", more=True), piece(b" now", more=False)
    )
    first = Recorded()
    app = CoalescingMiddleware(inner)
    one = asyncio.create_task(app(request_for(), nothing_more, first.take))
    gives_up = asyncio.create_task(app(request_for(), nothing_more, Recorded().take))
    await asyncio.sleep(0.01)
    inner.steps[0].set()
    inner.steps[1].set()
    await asyncio.sleep(0.01)
    assert [message.get("body") for message in first.messages] == [None]  # kept back
    gives_up.cancel()
    await asyncio.sleep(0.01)
    inner.steps[2].set()
    await until(lambda: [message.get("body") for message in first.messages] == [None, b"ma", b"de"])
    # And whoever asks from here on asks the app, as for any response that is not shared.
    late = Recorded()
    await app(request_for(), nothing_more, late.take)
    assert inner.calls == 2
    inner.steps[3].set()
    await one
    assert [message.get("body") for message in first.messages] == [None, b"ma", b"de", b" now"]
    with pytest.raises(asyncio.CancelledError):
        await gives_up
