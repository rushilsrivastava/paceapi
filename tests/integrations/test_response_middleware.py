"""Responses kept in front of an app: `ResponseCacheMiddleware`, for routes anyone may read."""

from collections.abc import AsyncIterator

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocket

from paceapi import Cache, RequestHeader
from paceapi.integrations.starlette import ResponseCacheMiddleware
from tests.integrations.responses import BYPASSED, MADE, STORED, Kept


class Pages:
    """The endpoints of a small site, each counting when it is reached."""

    def __init__(self, kept: Kept) -> None:
        self.kept = kept

    async def hello(self, request: Request) -> Response:
        return PlainTextResponse(f"hello {request.path_params['name']} {self.kept.called()}")

    async def missing(self, request: Request) -> Response:
        return PlainTextResponse(f"nothing here {self.kept.called()}", status_code=404)

    async def cookie(self, request: Request) -> Response:
        response = PlainTextResponse(f"welcome {self.kept.called()}")
        response.set_cookie("session", "ada")
        return response

    async def big(self, request: Request) -> Response:
        return Response(b"x" * 3000 + str(self.kept.called()).encode(), media_type="text/plain")

    async def stream(self, request: Request) -> Response:
        return StreamingResponse(self._chunks([b"y" * 1000] * 4), media_type="text/plain")

    async def small_stream(self, request: Request) -> Response:
        return StreamingResponse(self._chunks([b"in ", b"pieces "]), media_type="text/plain")

    async def _chunks(self, first: list[bytes]) -> AsyncIterator[bytes]:
        for chunk in first:
            yield chunk
        yield str(self.kept.called()).encode()

    async def varies(self, request: Request) -> Response:
        language = request.headers.get("accept-language", "en")
        text = f"{language} {self.kept.called()}"
        return PlainTextResponse(text, headers={"Vary": "Accept-Language"})

    async def fails(self, request: Request) -> Response:
        msg = f"broken {self.kept.called()}"
        raise RuntimeError(msg)

    async def echo(self, websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text(f"hello {self.kept.called()}")
        await websocket.close()


def site(kept: Kept, **options: object) -> Starlette:
    pages = Pages(kept)
    routes = [
        Route("/hello/{name}", pages.hello, methods=["GET", "POST"]),
        Route("/missing", pages.missing),
        Route("/cookie", pages.cookie),
        Route("/big", pages.big),
        Route("/stream", pages.stream),
        Route("/small-stream", pages.small_stream),
        Route("/varies", pages.varies),
        Route("/fails", pages.fails),
        WebSocketRoute("/ws", pages.echo),
    ]
    kept_by = Middleware(
        ResponseCacheMiddleware,
        namespace=kept.pages,
        resource="public",
        **options,  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType] - passed through as given
    )
    return Starlette(routes=routes, middleware=[kept_by])


def test_a_kept_response_is_sent_without_the_app_being_reached() -> None:
    kept = Kept()
    with TestClient(site(kept, client_ttl=30)) as client:
        made = client.get("/hello/ada")
        assert (made.status_code, made.text) == (200, "hello ada 1")
        assert made.headers["cache-status"] == STORED
        sent_again = client.get("/hello/ada")
        assert (sent_again.status_code, sent_again.text) == (200, "hello ada 1")
        assert sent_again.headers["cache-status"] == "paceapi; hit; ttl=60"
        for got in (made, sent_again):
            assert got.headers["content-type"] == "text/plain; charset=utf-8"
            assert got.headers["content-length"] == "11"
            assert got.headers["cache-control"] == "max-age=30"
            assert got.headers["etag"] == made.headers["etag"]
        assert client.get("/hello/grace").text == "hello grace 2"  # another path
        assert client.get("/hello/ada?x=1").text == "hello ada 3"  # another query
        assert client.get("/hello/ada?x=1").text == "hello ada 3"
        kept.clock.advance(61)
        assert client.get("/hello/ada").text == "hello ada 4"
    assert kept.calls == 4


def test_a_client_that_has_it_is_told_so_and_one_that_asks_gets_one_made() -> None:
    kept = Kept()
    with TestClient(site(kept)) as client:
        tag = client.get("/hello/ada").headers["etag"]
        same = client.get("/hello/ada", headers={"If-None-Match": tag})
        assert (same.status_code, same.content) == (304, b"")
        anew = client.get("/hello/ada", headers={"Cache-Control": "no-cache"})
        assert anew.text == "hello ada 2"
        assert anew.headers["cache-status"] == "paceapi; fwd=request; stored"
        apart = client.get("/hello/ada", headers={"Cache-Control": "no-store"})
        assert apart.text == "hello ada 3"
        assert apart.headers["cache-status"] == BYPASSED
        assert client.get("/hello/ada").text == "hello ada 2"


def test_with_the_cache_off_every_request_reaches_the_app() -> None:
    kept = Kept()
    with TestClient(site(kept)) as client:
        assert client.get("/hello/ada").text == "hello ada 1"
        with kept.cache.disabled():
            off = client.get("/hello/ada")
            assert off.text == "hello ada 2"
            assert off.headers["cache-status"] == BYPASSED
            assert off.headers["content-length"] == "11"
        assert client.get("/hello/ada").text == "hello ada 1"


def test_only_get_and_head_are_kept() -> None:
    kept = Kept()
    with TestClient(site(kept)) as client:
        assert client.post("/hello/ada").text == "hello ada 1"
        posted = client.post("/hello/ada")
        assert posted.text == "hello ada 2"
        assert "cache-status" not in posted.headers  # left quite alone
        assert client.get("/hello/ada").text == "hello ada 3"
        headed = client.head("/hello/ada")
        assert headed.headers["cache-status"] == STORED  # kept apart from GET
        assert client.head("/hello/ada").headers["cache-status"].startswith("paceapi; hit")
    assert kept.calls == 4


@pytest.mark.parametrize("says_who", [{"Authorization": "Bearer ada"}, {"Cookie": "session=ada"}])
def test_a_request_that_says_who_it_is_from_is_passed_on_and_nothing_of_it_kept(
    says_who: dict[str, str],
) -> None:
    # What is kept here is for anyone. A response made for someone who signed in is not.
    kept = Kept()
    with TestClient(site(kept)) as client:
        assert client.get("/hello/ada").text == "hello ada 1"
        for expected in ("hello ada 2", "hello ada 3"):
            theirs = client.get("/hello/ada", headers=says_who)
            assert theirs.text == expected
            assert theirs.headers["cache-status"] == BYPASSED
            assert "etag" not in theirs.headers
        assert client.get("/hello/ada").text == "hello ada 1"  # and what is kept for anyone stands


def test_with_a_key_each_caller_has_responses_of_their_own() -> None:
    kept = Kept()
    with TestClient(site(kept, scope=RequestHeader("Authorization"), private=True)) as client:
        ada, grace = {"Authorization": "Bearer ada"}, {"Authorization": "Bearer grace"}
        assert client.get("/hello/ada", headers=ada).text == "hello ada 1"
        assert client.get("/hello/ada", headers=grace).text == "hello ada 2"
        hers = client.get("/hello/ada", headers=ada)
        assert hers.text == "hello ada 1"
        assert hers.headers["cache-control"] == "private"
        # With nobody named there is nobody to keep it for.
        assert client.get("/hello/ada").text == "hello ada 3"
        nobody = client.get("/hello/ada")
        assert nobody.text == "hello ada 4"
        assert nobody.headers["cache-status"] == BYPASSED


def test_what_is_not_to_be_kept_is_passed_on_as_it_is() -> None:
    kept = Kept()
    with TestClient(site(kept)) as client:
        assert [client.get("/missing").text for _ in range(2)] == [
            "nothing here 1",
            "nothing here 2",
        ]
        for expected in ("welcome 3", "welcome 4"):
            welcomed = client.get("/cookie")
            assert welcomed.text == expected
            assert "session=ada" in welcomed.headers["set-cookie"]
            assert welcomed.headers["cache-status"] == MADE
            client.cookies.clear()  # or the next request would say who it is from


def test_a_response_longer_than_is_kept_is_passed_on_as_it_comes() -> None:
    kept = Kept()
    with TestClient(site(kept, max_body=2000)) as client:
        for number in ("1", "2"):
            got = client.get("/big")
            assert got.content == b"x" * 3000 + number.encode()
            assert got.headers["content-length"] == "3001"
            assert got.headers["cache-status"] == MADE
            assert "etag" not in got.headers
        for number in ("3", "4"):
            streamed = client.get("/stream")
            assert streamed.content == b"y" * 4000 + number.encode()
            assert streamed.headers["cache-status"] == MADE
    with TestClient(site(kept, max_body=3001)) as client:  # with just room for it, it is kept
        assert [client.get("/big").content[-1:] for _ in range(2)] == [b"5", b"5"]


def test_a_response_sent_in_pieces_is_kept_whole() -> None:
    kept = Kept()
    with TestClient(site(kept)) as client:
        for _ in range(2):
            got = client.get("/small-stream")
            assert got.text == "in pieces 1"
            assert got.headers["content-length"] == "11"


def test_a_response_that_depends_on_a_header_nobody_declared_is_not_kept() -> None:
    kept = Kept()
    with TestClient(site(kept)) as client:
        assert client.get("/varies", headers={"Accept-Language": "fr"}).text == "fr 1"
        english = client.get("/varies", headers={"Accept-Language": "en"})
        assert english.text == "en 2"  # not sent what was made for French
        assert english.headers["cache-status"] == MADE
    with TestClient(site(kept, vary=["Accept-Language"])) as client:
        assert client.get("/varies", headers={"Accept-Language": "fr"}).text == "fr 3"
        assert client.get("/varies", headers={"Accept-Language": "en"}).text == "en 4"
        assert client.get("/varies", headers={"Accept-Language": "fr"}).text == "fr 3"


def test_an_app_that_fails_fails_as_it_did_and_nothing_is_kept() -> None:
    kept = Kept()
    with TestClient(site(kept), raise_server_exceptions=False) as client:
        assert [client.get("/fails").status_code for _ in range(2)] == [500, 500]
    assert kept.calls == 2


def test_what_is_not_a_request_goes_straight_through() -> None:
    kept = Kept()
    with TestClient(site(kept)) as client:  # the lifespan among it
        for expected in ("hello 1", "hello 2"):
            with client.websocket_connect("/ws") as socket:
                assert socket.receive_text() == expected


def test_what_is_kept_is_invalidated_through_the_namespace() -> None:
    kept, app = Kept(), FastAPI()
    app.add_middleware(ResponseCacheMiddleware, namespace=kept.pages, resource="public")

    @app.get("/count")
    async def count() -> int:
        return kept.called()

    @app.post("/forget")
    async def forget() -> None:
        await kept.pages.invalidate("public")

    with TestClient(app) as client:
        assert [client.get("/count").json() for _ in range(2)] == [1, 1]
        client.post("/forget")
        assert client.get("/count").json() == 2


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"namespace": Cache(ttl=60)}, "namespace must be a namespace of a cache"),
        ({"max_body": 0}, "max_body must be a whole number of bytes, at least 1"),
        ({"max_body": 1.5}, "max_body must be a whole number of bytes, at least 1"),
        ({"scope": "user"}, "scope must be a key"),
        ({"resource": ""}, "resource"),
    ],
)
def test_options_that_make_no_sense_are_refused_when_the_app_is_built(
    options: dict[str, object], message: str
) -> None:
    given: dict[str, object] = {"namespace": Kept().pages, "resource": "public", **options}

    async def app(scope: object, receive: object, send: object) -> None: ...

    with pytest.raises((TypeError, ValueError), match=message):
        ResponseCacheMiddleware(app, **given)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]


def raw(*messages: Message) -> ASGIApp:
    """An app that sends exactly these messages, whatever it is asked."""

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            for message in messages:
                await send(message)

    return app


START: Message = {
    "type": "http.response.start",
    "status": 200,
    "headers": [(b"content-type", b"text/plain"), (b"Cache-Status", b"ExampleCDN; hit")],
}


def through(app: ASGIApp, kept: Kept, **options: object) -> ResponseCacheMiddleware:
    return ResponseCacheMiddleware(app, namespace=kept.pages, resource="raw", **options)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]


def test_something_this_does_not_know_how_to_keep_is_passed_on_as_it_comes() -> None:
    # Trailers, a file for the server to send, whatever comes next: held no longer.
    kept = Kept()
    odd: Message = {"type": "http.response.zerocopysend", "file": 3}
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    async def receive() -> Message:
        return {"type": "http.request", "body": b""}

    scope: Scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "query_string": b"",
        "headers": [],
    }
    body: Message = {"type": "http.response.body", "body": b"part", "more_body": True}

    async def run() -> None:
        await through(raw(START, body, odd), kept)(scope, receive, send)
        await through(raw(odd), kept)(scope, receive, send)

    anyio.run(run)
    marked = sent[0]
    assert marked["type"] == "http.response.start"
    assert (b"cache-status", b"ExampleCDN; hit, paceapi; fwd=miss") in marked["headers"]
    assert sent[1:] == [body, odd, odd]


def test_an_app_that_never_finishes_its_response_has_what_it_sent_passed_on() -> None:
    kept = Kept()
    client = TestClient(through(raw(START), kept), raise_server_exceptions=False)
    for _ in range(2):  # as it would have been without this: the server's to complain of
        got = client.get("/")
        assert got.headers["cache-status"] == "ExampleCDN; hit, paceapi; fwd=miss"
    whole: Message = {"type": "http.response.body", "body": b"all of it"}
    client = TestClient(through(raw(START, whole, whole), kept))
    assert client.get("/").text == "all of it"  # and whatever comes after the end as well
    assert kept.watching.told[:2] == ["miss", "miss"]


def test_a_request_that_says_who_it_is_from_is_marked_as_passed_on() -> None:
    kept = Kept()
    whole: Message = {"type": "http.response.body", "body": b"theirs"}
    client = TestClient(through(raw(START, whole), kept))
    got = client.get("/", headers={"Authorization": "Bearer ada"})
    assert got.text == "theirs"
    assert got.headers["cache-status"] == "ExampleCDN; hit, paceapi; fwd=bypass"
    assert kept.watching.told == []


def test_an_app_that_sends_nothing_at_all_sends_nothing_through_this_either() -> None:
    kept = Kept()
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    async def receive() -> Message:
        return {"type": "http.request", "body": b""}

    scope: Scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "query_string": b"",
        "headers": [],
    }

    async def run() -> None:
        await through(raw(), kept)(scope, receive, send)

    anyio.run(run)
    assert sent == []


def test_a_response_too_long_to_keep_is_let_go_just_as_the_app_sent_it() -> None:
    kept = Kept()
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    async def receive() -> Message:
        return {"type": "http.request", "body": b""}

    scope: Scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "query_string": b"",
        "headers": [],
    }
    first: Message = {"type": "http.response.body", "body": b"12345", "more_body": True}
    last: Message = {"type": "http.response.body", "body": b"67890"}

    async def run() -> None:
        await through(
            raw(START, {"type": "http.response.body", "body": b"1234567890"}), kept, max_body=5
        )(scope, receive, send)
        await through(raw(START, first, last), kept, max_body=5)(scope, receive, send)

    anyio.run(run)
    whole, pieces = sent[:2], sent[2:]
    # In one piece: it is the end, and is said to be.
    assert whole[1] == {"type": "http.response.body", "body": b"1234567890", "more_body": False}
    # In two: what was held goes on with the piece that was one too many, and is the end too.
    assert pieces[1] == {"type": "http.response.body", "body": b"1234567890", "more_body": False}
    assert len(pieces) == 2
