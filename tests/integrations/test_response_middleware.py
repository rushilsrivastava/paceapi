"""Responses kept in front of an app: `ResponseCacheMiddleware`, for routes anyone may read."""

from collections.abc import AsyncIterator
from typing import Annotated

import anyio
import pytest
from fastapi import FastAPI, Header
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response, StreamingResponse
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocket

from paceapi import Cache, ClientIP, RequestHeader, client_ip, combine, first_of
from paceapi.integrations.starlette import ResponseCacheMiddleware
from tests.integrations import postponed_keys
from tests.integrations.responses import BYPASSED, FOR_A_CDN, MADE, STORED, Kept, Watching
from tests.integrations.test_response_kept import Down


def by_tenant_header(x_tenant: Annotated[str | None, Header()] = None) -> str | None:
    """A key as FastAPI resolves one: called with the request alone, it would see no header."""
    return x_tenant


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
        Route("/small-stream", pages.small_stream, methods=["GET", "POST"]),
        Route("/varies", pages.varies),
        Route("/fails", pages.fails),
        WebSocketRoute("/ws", pages.echo),
    ]
    kept_by = Middleware(
        ResponseCacheMiddleware,
        namespace=kept.pages,
        resource="public",
        **options,  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - passed through as given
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
        # And what nothing is kept of is not held either: it comes as the app sends it.
        streamed = client.get("/small-stream", headers={"Cache-Control": "no-store"})
        assert "content-length" not in streamed.headers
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
        # HEAD is left alone as well: a body that was never sent cannot be kept.
        assert "cache-status" not in client.head("/hello/ada").headers
        assert "cache-status" not in client.head("/hello/ada").headers
        # And what is left alone is not held either: it comes as the app sends it.
        assert "content-length" not in client.post("/small-stream").headers
    assert kept.calls == 6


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
    with TestClient(site(kept, entity=RequestHeader("Authorization"), client_ttl=30)) as client:
        ada, grace = {"Authorization": "Bearer ada"}, {"Authorization": "Bearer grace"}
        assert client.get("/hello/ada", headers=ada).text == "hello ada 1"
        assert client.get("/hello/ada", headers=grace).text == "hello ada 2"
        hers = client.get("/hello/ada", headers=ada)
        assert hers.text == "hello ada 1"
        # Kept for one caller, it says so to every cache on the way, whatever else it says.
        assert hers.headers["cache-control"] == "private, max-age=30"
        # With nobody named there is nobody to keep it for.
        assert client.get("/hello/ada").text == "hello ada 3"
        nobody = client.get("/hello/ada")
        assert nobody.text == "hello ada 4"
        assert nobody.headers["cache-status"] == BYPASSED


def test_with_a_key_what_an_app_calls_public_is_sent_one_way_kept_or_passed_on() -> None:
    # One caller on one address is told the same of a response, whichever way it went:
    # that it is theirs. Not that it is anyone's as well, nor by a header a CDN goes by in
    # place of `Cache-Control`.
    cache = Cache(ttl=60)

    async def page(request: Request) -> PlainTextResponse:
        status = 404 if "missing" in request.query_params else 200
        headers = {"Cache-Control": "public, max-age=60", **FOR_A_CDN}
        return PlainTextResponse("page", status, headers=headers)

    app = Starlette(
        routes=[Route("/page", page)],
        middleware=[
            Middleware(
                ResponseCacheMiddleware,
                namespace=cache.namespace("page"),
                resource="page",
                entity=RequestHeader("Authorization"),
            )
        ],
    )
    ada = {"Authorization": "Bearer ada"}
    with TestClient(app) as client:
        made, kept = client.get("/page", headers=ada), client.get("/page", headers=ada)
        passed_on = client.get("/page?missing=1", headers=ada)
    assert "hit" in kept.headers["cache-status"]
    said = [each.headers["cache-control"] for each in (made, kept, passed_on)]
    assert said == ["max-age=60, private"] * 3
    for each in (made, kept, passed_on):
        assert [name for name in FOR_A_CDN if name in each.headers] == []


def test_without_a_key_what_an_app_says_to_a_cdn_stands() -> None:
    # What is kept there is for anyone, and a CDN may keep it as the app says.
    cache = Cache(ttl=60)

    async def page(request: Request) -> PlainTextResponse:
        status = 404 if "missing" in request.query_params else 200
        headers = {"Cache-Control": "public, max-age=60", **FOR_A_CDN}
        return PlainTextResponse("page", status, headers=headers)

    keeps = Middleware(ResponseCacheMiddleware, namespace=cache.namespace("page"), resource="page")
    with TestClient(Starlette(routes=[Route("/page", page)], middleware=[keeps])) as client:
        made, kept, passed_on = (
            client.get("/page"),
            client.get("/page"),
            client.get("/page?missing=1"),
        )
    assert "hit" in kept.headers["cache-status"]
    for each in (made, kept, passed_on):
        assert each.headers["cache-control"] == "public, max-age=60"
        assert {name: each.headers.get(name) for name in FOR_A_CDN} == FOR_A_CDN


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


def test_with_a_key_what_is_kept_is_invalidated_for_one_caller_or_for_all() -> None:
    # Each caller's responses are filed under that caller. The resource of nobody in
    # particular is not theirs, so invalidating it alone leaves them as they are.
    kept, app = Kept(), FastAPI()
    by_key = RequestHeader("X-API-Key")
    options = {"namespace": kept.pages, "resource": "public", "entity": by_key}
    app.add_middleware(ResponseCacheMiddleware, **options)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]

    @app.get("/count")
    async def count() -> int:
        return kept.called()

    @app.post("/forget/{what}")
    async def forget(what: str, request: Request) -> None:
        if what == "nobodys":
            await kept.pages.invalidate("public")
        elif what == "mine":
            whose = await by_key(request)
            assert whose is not None
            await kept.pages.entity(whose).invalidate("public")
        else:
            await kept.pages.invalidate()

    ada, grace = {"X-API-Key": "ada"}, {"X-API-Key": "grace"}

    def counts(client: TestClient) -> list[int]:
        return [client.get("/count", headers=who).json() for who in (ada, grace)]

    with TestClient(app) as client:
        assert counts(client) == [1, 2]
        client.post("/forget/nobodys")
        assert counts(client) == [1, 2]
        client.post("/forget/mine", headers=ada)
        assert counts(client) == [3, 2]
        client.post("/forget/everyones")
        assert counts(client) == [4, 5]


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"namespace": Cache(ttl=60)}, "namespace must be a namespace of a cache"),
        ({"max_body": 0}, "max_body must be at least 1"),
        ({"max_body": 1.5}, "max_body must be a whole number of bytes"),
        ({"max_body": True}, "max_body must be a whole number of bytes"),
        ({"entity": "user"}, "entity must be a key"),
        ({"entity": by_tenant_header}, "by_tenant_header needs more than the connection"),
        # Written for FastAPI, under an annotation that cannot be read here.
        ({"entity": postponed_keys.unread}, "unread needs more than .* could not be read"),
        (
            {"entity": postponed_keys.unread_after_the_request},
            r"unread_after_the_request needs more than .* `Annotated\[.*\]` could not be read",
        ),
        ({"entity": client_ip}, "an address does not say whose a response is"),
        ({"entity": ClientIP(trusted_proxies=["10.0.0.1"])}, "an address does not say whose"),
        # An address behind another key is an address all the same, for whoever that names nobody.
        ({"entity": first_of(RequestHeader("X-API-Key"), client_ip)}, "an address does not say"),
        (
            {"entity": first_of(RequestHeader("X-A"), first_of(RequestHeader("X-B"), ClientIP()))},
            "an address does not say whose",
        ),
        ({"entity": combine(client_ip, ClientIP())}, "an address does not say whose"),
        ({"credentials": "Authorization"}, "credentials must be a list of header names"),
        ({"credentials": [b"Authorization"]}, "credentials must be a list of header names"),
        # Text is a sequence too: taken letter by letter, it would tell nobody apart.
        ({"vary": "Accept-Language"}, "vary must be a list of header names"),
        # And what is said to be wrong is what was given, not the credentials beside it.
        ({"vary": ["Accept Language"]}, r"vary must be .* names; got \['Accept Language'\]"),
        ({"resource": ""}, "resource"),
    ],
)
def test_options_that_make_no_sense_are_refused_when_the_app_is_built(
    options: dict[str, object], message: str
) -> None:
    given: dict[str, object] = {"namespace": Kept().pages, "resource": "public", **options}

    async def app(scope: object, receive: object, send: object) -> None: ...

    with pytest.raises((TypeError, ValueError), match=message):
        ResponseCacheMiddleware(app, **given)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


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
    return ResponseCacheMiddleware(app, namespace=kept.pages, resource="raw", **options)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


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


@pytest.mark.parametrize("says_who", [{"Authorization": "Bearer ada"}, {"Cookie": "session=ada"}])
def test_a_request_that_says_who_it_is_from_is_marked_as_passed_on(
    says_who: dict[str, str],
) -> None:
    kept = Kept()
    whole: Message = {"type": "http.response.body", "body": b"theirs"}
    client = TestClient(through(raw(START, whole), kept))
    got = client.get("/", headers=says_who)
    assert got.text == "theirs"
    assert got.headers["cache-status"] == "ExampleCDN; hit, paceapi; fwd=bypass"
    assert kept.watching.told == []  # passed on before anything was looked for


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


def test_a_response_is_told_by_what_was_asked_for_wherever_the_app_is_mounted() -> None:
    # Mounted, the route a request matched is the mount itself: every path under it.
    kept = Kept()
    pages = Pages(kept)
    shop = Starlette(
        routes=[Route("/{name}", pages.hello)],
        middleware=[Middleware(ResponseCacheMiddleware, namespace=kept.pages, resource="shop")],
    )
    inner = Middleware(ResponseCacheMiddleware, namespace=kept.pages, resource="mounted")
    app = Starlette(
        routes=[
            Mount("/shop", app=shop),
            Mount("/also", routes=[Route("/{name}", pages.hello)], middleware=[inner]),
        ]
    )
    with TestClient(app) as client:
        for under in ("/shop", "/also"):
            tea = client.get(f"{under}/tea").text
            assert tea.startswith("hello tea")
            assert client.get(f"{under}/cups").text.startswith("hello cups")  # not the tea
            assert client.get(f"{under}/tea").text == tea


def test_a_response_is_told_by_the_host_that_was_asked() -> None:
    kept = Kept()

    async def home(request: Request) -> Response:
        return PlainTextResponse(f"home of {request.headers['host']} {kept.called()}")

    with TestClient(through(Starlette(routes=[Route("/", home)]), kept)) as client:
        ours = client.get("/", headers={"Host": "a.example.org"}).text
        assert ours == "home of a.example.org 1"
        assert client.get("/", headers={"Host": "b.example.org"}).text == "home of b.example.org 2"
        assert client.get("/", headers={"Host": "A.Example.org"}).text == ours  # a name has no case


def test_a_response_is_told_by_whether_it_was_asked_for_over_https() -> None:
    # An app that sends plain HTTP on to HTTPS does so itself, inside this: a response
    # kept for one must not answer the other in its place.
    kept = Kept()
    app = site(kept)
    with TestClient(app, base_url="https://shop.example") as secure:
        assert secure.get("/hello/ada").text == "hello ada 1"
        assert secure.get("/hello/ada").text == "hello ada 1"
    with TestClient(app, base_url="http://shop.example") as plain:
        assert plain.get("/hello/ada").text == "hello ada 2"  # the app was reached
        assert plain.get("/hello/ada").text == "hello ada 2"
    with TestClient(app, base_url="https://shop.example") as secure:
        assert secure.get("/hello/ada").text == "hello ada 1"


def test_a_key_that_names_nobody_is_as_good_as_none() -> None:
    kept = Kept()

    async def blank(request: Request) -> str | None:
        return "  " if "x-blank" in request.headers else None

    with TestClient(site(kept, entity=blank)) as client:
        for headers in ({"X-Blank": "1"}, {}):
            assert client.get("/hello/ada", headers=headers).headers["cache-status"] == BYPASSED
    assert kept.calls == 2


def test_other_headers_that_say_who_a_request_is_from_can_be_named() -> None:
    kept = Kept()
    with TestClient(site(kept)) as client:
        # Not known to say who: kept for anyone, and sent to anyone. The docstring says so.
        assert client.get("/hello/ada", headers={"X-API-Key": "ada"}).text == "hello ada 1"
        assert client.get("/hello/ada", headers={"X-API-Key": "grace"}).text == "hello ada 1"
    named = ["Authorization", "Cookie", "X-API-Key"]
    with TestClient(site(kept, credentials=named)) as client:
        assert client.get("/hello/ada").text == "hello ada 2"
        theirs = client.get("/hello/ada", headers={"x-api-key": "ada"})
        assert theirs.text == "hello ada 3"
        assert theirs.headers["cache-status"] == BYPASSED
        # Whoever keeps this further on is told what it was answered by.
        assert client.get("/hello/ada").headers["vary"] == "Authorization, Cookie, X-API-Key"
    with TestClient(site(kept, vary=["Accept-Language"])) as client:
        assert client.get("/varies").headers["vary"] == "Accept-Language, Authorization, Cookie"


def test_a_time_to_live_of_the_middlewares_own_comes_before_the_namespaces() -> None:
    kept = Kept()
    with TestClient(site(kept, ttl=5)) as client:
        assert client.get("/hello/ada").text == "hello ada 1"
        assert client.get("/hello/ada").headers["cache-status"] == "paceapi; hit; ttl=5"
        kept.clock.advance(6)
        assert client.get("/hello/ada").text == "hello ada 2"


def record() -> tuple[list[Message], Send, Receive]:
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    async def receive() -> Message:
        return {"type": "http.request", "body": b""}

    return sent, send, receive


SCOPE: Scope = {"type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": []}


def test_a_response_is_sent_on_as_soon_as_it_is_whole_and_not_when_the_app_is_done() -> None:
    # What an app does after its last byte, a background task for one, is no part of
    # its response: the client is not kept waiting for it.
    kept = Kept()
    sent, send, receive = record()
    order: list[str] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"all of it"})
        order.append(f"sent {len(sent)} before its task")
        msg = "the task after it failed"
        raise RuntimeError(msg)

    async def run() -> None:
        with pytest.raises(RuntimeError, match="the task after it failed"):
            await through(app, kept)(SCOPE, receive, send)
        await through(app, kept)(SCOPE, receive, send)  # kept all the same, and sent from there

    anyio.run(run)
    assert order == ["sent 2 before its task"]
    assert [each["type"] for each in sent] == ["http.response.start", "http.response.body"] * 2
    assert (b"cache-status", b"paceapi; hit; ttl=60") in sent[2]["headers"]


@pytest.mark.parametrize(
    "start",
    [
        {"status": 200, "headers": [(b"content-type", b"text/event-stream; charset=utf-8")]},
        {"status": 200, "headers": [(b"Content-Length", b"70000")]},  # longer than is kept
        {"status": 404, "headers": []},
        {"status": 200, "headers": [(b"set-cookie", b"session=ada")]},
        {"status": 200, "headers": [(b"cache-control", b"no-store")]},
        {"status": 200, "headers": [(b"vary", b"Accept-Language")]},
        {"status": 200, "headers": [], "trailers": True},
    ],
)
def test_a_response_that_will_not_be_kept_is_not_held_at_all(start: Message) -> None:
    # Events sent as they happen, above all: held, the client would see none of them.
    kept = Kept()
    sent, send, receive = record()
    seen: list[int] = []
    first: Message = {"type": "http.response.body", "body": b"data: 1\n\n", "more_body": True}

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", **start})
        await send(first)
        seen.append(len(sent))  # how much had reached the client while more was to come
        await send({"type": "http.response.body", "body": b"data: 2\n\n"})

    async def run() -> None:
        await through(app, kept, max_body=65_536)(SCOPE, receive, send)

    anyio.run(run)
    assert seen == [2]
    assert sent[1] == first
    assert kept.watching.told == ["miss"]


def test_what_an_app_sends_before_its_response_starts_is_passed_on_and_the_response_kept() -> None:
    # As Starlette's templates do under a test client. A test could not see caching otherwise.
    kept = Kept()
    sent, send, receive = record()
    note: Message = {"type": "http.response.debug", "info": {"template": "home.html"}}
    start: Message = {"type": "http.response.start", "status": 200, "headers": []}
    body: Message = {"type": "http.response.body", "body": b"home"}

    async def run() -> None:
        for _ in range(2):
            await through(raw(note, start, body), kept)(SCOPE, receive, send)

    anyio.run(run)
    assert sent[0] == note
    assert kept.watching.told == ["miss", "set", "hit"]


def test_header_names_are_taken_without_their_case() -> None:
    kept = Kept()
    start: Message = {
        "type": "http.response.start",
        "status": 200,
        "headers": [(b"ETag", b'"own"'), (b"Vary", b"Accept"), (b"Content-Length", b"4")],
    }
    body: Message = {"type": "http.response.body", "body": b"home"}
    client = TestClient(through(raw(start, body), kept, vary=["Accept"]))
    for _ in range(2):
        got = client.get("/")
        assert got.headers.get_list("etag") == ['"own"']
        assert got.headers.get_list("vary") == ["Accept, Authorization, Cookie"]
        assert got.headers.get_list("content-length") == ["4"]
        assert len(got.headers.get_list("cache-status")) == 1


def test_an_app_that_starts_twice_or_sends_a_body_first_is_passed_on_as_it_is() -> None:
    kept = Kept()
    sent, send, receive = record()
    start: Message = {"type": "http.response.start", "status": 200, "headers": []}
    body: Message = {"type": "http.response.body", "body": b"home"}

    async def run() -> None:
        await through(raw(start, start, body), kept)(SCOPE, receive, send)
        await through(raw(body, start, body), kept)(SCOPE, receive, send)

    anyio.run(run)
    assert [each["type"].rpartition(".")[2] for each in sent] == [
        "start",
        "start",
        "body",  # the first app, let go when it started again
        "body",
        "start",
        "body",  # the second: its early body passed on, and then a response like any other
    ]


def test_a_key_that_names_the_user_may_name_their_address_as_well() -> None:
    # Joined to what names the user, an address only tells more apart.
    kept = Kept()
    api_key = RequestHeader("X-API-Key")
    for key in (
        combine(api_key, client_ip),
        first_of(api_key, RequestHeader("Authorization")),
        combine(first_of(api_key, client_ip), RequestHeader("X-Tenant")),
    ):
        with TestClient(site(kept, entity=key)) as client:
            assert client.get("/hello/ada").headers["cache-status"] == BYPASSED  # nobody named


def test_a_caller_with_none_of_a_keys_headers_is_never_told_by_their_address() -> None:
    # Two users behind one address, signed in by cookie, and a key that would have fallen
    # back to the address for both: the second would have been sent the first one's page.
    kept = Kept()
    with pytest.raises(TypeError, match="an address does not say whose a response is"):
        site(kept, entity=first_of(RequestHeader("X-API-Key"), client_ip)).build_middleware_stack()


def test_with_a_key_what_is_passed_on_says_it_is_for_one_caller_too() -> None:
    # Too long to keep, not found, nobody named: made for one caller all the same, and no
    # cache on the way is to keep it for another.
    kept = Kept()
    ada = {"Authorization": "Bearer ada"}
    with TestClient(site(kept, entity=RequestHeader("Authorization"), max_body=2000)) as client:
        assert client.get("/big", headers=ada).headers["cache-control"] == "private"
        assert client.get("/stream", headers=ada).headers["cache-control"] == "private"
        assert client.get("/missing", headers=ada).headers["cache-control"] == "private"
        assert client.get("/hello/ada").headers["cache-control"] == "private"  # nobody named
        asked = {**ada, "Cache-Control": "no-store"}
        assert client.get("/hello/ada", headers=asked).headers["cache-control"] == "private"
    with TestClient(site(kept, max_body=2000)) as client:  # kept for anyone: nothing is added
        assert "cache-control" not in client.get("/big").headers
        assert "cache-control" not in client.get("/missing").headers


@pytest.mark.parametrize(
    ("theirs", "sent"),
    [
        ([(b"Cache-Control", b"max-age=60")], b"max-age=60, private"),
        # Anyone's and one caller's at once says nothing a cache can go by.
        ([(b"Cache-Control", b"Public, max-age=60")], b"max-age=60, private"),
        ([(b"cache-control", b"public, private")], b"private"),
        ([(b"cache-control", b"max-age=60"), (b"cache-control", b"no-transform")], None),
        ([(b"cache-control", b"PRIVATE, max-age=60")], b"PRIVATE, max-age=60"),
        # Private in one header only: the rest of the response is for one caller as well.
        (
            [(b"cache-control", b'private="Set-Cookie", max-age=60')],
            b'private="Set-Cookie", max-age=60, private',
        ),
    ],
)
def test_with_a_key_private_is_added_to_what_a_passed_on_response_says_of_itself(
    theirs: list[tuple[bytes, bytes]], sent: bytes | None
) -> None:
    kept = Kept()
    got, send, receive = record()
    start: Message = {
        "type": "http.response.start",
        "status": 200,
        # A cookie, so that it is not kept, and what a CDN goes by, named as an app may.
        "headers": [(b"set-cookie", b"session=ada"), (b"CDN-Cache-Control", b"max-age=9"), *theirs],
    }
    app = through(raw(start, {"type": "http.response.body", "body": b"hers"}), kept, entity=by_key)
    scope: Scope = {**SCOPE, "headers": [(b"x-api-key", b"ada")]}
    anyio.run(app, scope, receive, send)
    said = [value for name, value in got[0]["headers"] if name.lower() == b"cache-control"]
    assert said == [sent or b"max-age=60, no-transform, private"]
    assert (b"set-cookie", b"session=ada") in got[0]["headers"]
    assert b"cdn-cache-control" not in [name.lower() for name, _ in got[0]["headers"]]


by_key = RequestHeader("X-API-Key")


def test_with_a_store_that_cannot_be_read_a_response_is_not_held() -> None:
    # Nothing can be kept without the store, so there is nothing to hold a response for:
    # held, every client would wait for the last byte of every response while it is down.
    watching = Watching()
    pages = Cache(Down(), ttl=60, observers=[watching]).namespace("page")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - a double
    sent, send, receive = record()
    seen: list[int] = []
    first: Message = {"type": "http.response.body", "body": b"some ", "more_body": True}

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send(first)
        seen.append(len(sent))  # how much had reached the client while more was to come
        await send({"type": "http.response.body", "body": b"more"})

    kept_by = ResponseCacheMiddleware(app, namespace=pages, resource="raw")
    anyio.run(kept_by, SCOPE, receive, send)
    anyio.run(kept_by, {**SCOPE, "headers": [(b"cache-control", b"no-cache")]}, receive, send)
    assert seen == [2, 5]
    assert sent[1] == first
    assert (b"cache-status", MADE.encode()) in sent[0]["headers"]
    assert (b"cache-status", b"paceapi; fwd=request") in sent[3]["headers"]
    assert {told.operation for told in watching.errors} == {"get"}


def test_whatever_is_sent_says_which_headers_tell_callers_apart() -> None:
    # A cache further on, and a browser two people share, keep by the address and by
    # `Vary`. A response for a request that said who it was from, and one that is not
    # kept here at all, are told apart there by the same headers as one that is.
    kept = Kept()
    ada = {"Authorization": "Bearer ada"}
    with TestClient(site(kept, credentials=["Authorization", "Cookie", "X-API-Key"])) as client:
        told = "Authorization, Cookie, X-API-Key"
        assert client.get("/hello/ada").headers["vary"] == told  # kept
        assert client.get("/hello/ada", headers=ada).headers["vary"] == told  # passed on
        assert client.get("/hello/ada", headers={"X-API-Key": "k"}).headers["vary"] == told
        assert client.get("/missing").headers["vary"] == told  # not kept
        assert client.get("/varies").headers["vary"] == f"Accept-Language, {told}"  # with its own
        assert "vary" not in client.post("/hello/ada").headers  # no part of this


def test_with_a_key_whatever_is_sent_says_which_headers_tell_callers_apart() -> None:
    # Kept apart here by the key. A browser that two callers share keeps by `Vary`, and
    # would hand the second what it kept for the first.
    kept = Kept()
    ada = {"Authorization": "Bearer ada"}
    options = {"entity": RequestHeader("Authorization"), "client_ttl": 30, "max_body": 2000}
    with TestClient(site(kept, **options)) as client:
        made = client.get("/hello/ada", headers=ada)
        assert made.headers["vary"] == "Authorization, Cookie"
        hit = client.get("/hello/ada", headers=ada)
        assert hit.headers["cache-status"].startswith("paceapi; hit")
        assert hit.headers["vary"] == "Authorization, Cookie"
        known = client.get("/hello/ada", headers={**ada, "If-None-Match": hit.headers["etag"]})
        assert (known.status_code, known.headers["vary"]) == (304, "Authorization, Cookie")
        assert client.get("/big", headers=ada).headers["vary"] == "Authorization, Cookie"
        assert client.get("/hello/ada").headers["vary"] == "Authorization, Cookie"  # nobody
    # What tells responses apart here is the key, not those headers: with other cookies
    # the same caller is still answered from what is kept.
    with TestClient(site(kept, **options)) as client:
        client.cookies.set("seen", "1")
        again = client.get("/hello/ada", headers=ada)
        assert again.headers["cache-status"].startswith("paceapi; hit")


def test_with_no_header_named_none_is_said_to_tell_callers_apart() -> None:
    # An app behind something that has already let its callers in, and answers all alike.
    kept = Kept()
    ada = {"Authorization": "Bearer ada"}
    with TestClient(site(kept, credentials=[])) as client:
        made = client.get("/hello/ada", headers=ada)  # kept: nothing here says who it is from
        assert (made.text, made.headers["cache-status"]) == ("hello ada 1", STORED)
        hit = client.get("/hello/ada")
        assert hit.text == "hello ada 1"
        assert "vary" not in made.headers
        assert "vary" not in hit.headers
        assert "vary" not in client.get("/missing").headers


@pytest.mark.parametrize(
    "names", [["Authorization, Cookie"], ["Authorization "], ["Authorization:"], [""]]
)
def test_a_credential_that_could_never_be_a_header_name_is_refused(names: list[str]) -> None:
    # Two names in one piece of text match no header. The callers it was to tell apart
    # would be taken for one, and the second sent what was kept for the first.
    async def app(scope: Scope, receive: Receive, send: Send) -> None: ...

    with pytest.raises(ValueError, match="credentials must be a list of header names"):
        ResponseCacheMiddleware(
            app,
            namespace=Kept().pages,
            resource="public",
            credentials=names,
        )
