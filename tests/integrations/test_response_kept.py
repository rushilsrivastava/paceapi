"""What `@ns.response` keeps and what it leaves alone: built responses, and what goes wrong."""

import dataclasses
from collections.abc import Iterator

import pytest
from fastapi import BackgroundTasks, FastAPI, HTTPException, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.testclient import TestClient
from starlette.background import BackgroundTask

from paceapi import Cache, MemoryStore
from tests.integrations.responses import ADA, BY_HEADER, MADE, STORED, Kept, Watching


def test_a_response_the_endpoint_built_is_kept_byte_for_byte() -> None:
    kept, app = Kept(), FastAPI()
    image = b"\x89PNG\r\n\x1a\n\xff\x00 not text at all"

    @app.get("/page")
    @kept.pages.response("html")
    async def page() -> HTMLResponse:
        kept.called()
        return HTMLResponse("<p>hello</p>", headers={"X-Frame-Options": "DENY"})

    @app.get("/image")
    @kept.pages.response("image", client_ttl=3600)
    async def picture() -> Response:
        kept.called()
        return Response(image, media_type="image/png", headers={"ETag": '"its-own"'})

    with TestClient(app) as client:
        made, sent_again = client.get("/page"), client.get("/page")
        for got in (made, sent_again):
            assert got.text == "<p>hello</p>"
            assert got.headers["content-type"] == "text/html; charset=utf-8"
            assert got.headers["x-frame-options"] == "DENY"
            assert got.headers["content-length"] == "12"
        assert made.headers["cache-status"] == STORED
        assert sent_again.headers["cache-status"].startswith("paceapi; hit")
        assert made.headers["etag"] == sent_again.headers["etag"]
        assert made.headers["etag"].startswith('"')  # strong: these very bytes are sent each time
        for got in (client.get("/image"), client.get("/image")):
            assert got.content == image
            assert got.headers["content-type"] == "image/png"
            assert got.headers["etag"] == '"its-own"'
            assert got.headers["cache-control"] == "max-age=3600"
        assert client.get("/image", headers={"If-None-Match": '"its-own"'}).status_code == 304
    assert kept.calls == 2


def test_a_built_response_with_another_status_that_succeeded_is_kept_with_it() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/made")
    @kept.pages.response("made")
    async def made() -> JSONResponse:
        return JSONResponse({"made": kept.called()}, status_code=203)

    with TestClient(app) as client:
        for _ in range(2):
            got = client.get("/made")
            assert (got.status_code, got.json()) == (203, {"made": 1})


def test_what_did_not_succeed_is_never_kept() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/missing")
    @kept.pages.response("missing")
    async def missing() -> JSONResponse:
        return JSONResponse({"made": kept.called()}, status_code=404)

    @app.get("/part")
    @kept.pages.response("part")
    async def part() -> Response:
        return Response(str(kept.called()), status_code=206)

    @app.get("/refused")
    @kept.pages.response("refused")
    async def refused() -> int:
        raise HTTPException(403, f"refused {kept.called()}")

    @app.get("/quietly", status_code=200)
    @kept.pages.response("quietly")
    async def quietly(response: Response) -> int:
        response.status_code = 500
        return kept.called()

    with TestClient(app) as client:
        assert [client.get("/missing").json() for _ in range(2)] == [{"made": 1}, {"made": 2}]
        assert client.get("/missing").headers["cache-status"] == MADE
        assert [client.get("/part").text for _ in range(2)] == ["4", "5"]
        assert [client.get("/refused").json() for _ in range(2)] == [
            {"detail": "refused 6"},
            {"detail": "refused 7"},
        ]
        assert [client.get("/quietly").json() for _ in range(2)] == [8, 9]


def test_a_response_that_sets_a_cookie_is_never_kept() -> None:
    # Kept, it would hand one caller's cookie to the next.
    kept, app = Kept(), FastAPI()

    @app.get("/built")
    @kept.pages.response("built")
    async def built() -> Response:
        response = Response(str(kept.called()))
        response.set_cookie("session", "ada")
        return response

    @app.get("/returned")
    @kept.pages.response("returned")
    async def returned(response: Response) -> int:
        response.set_cookie("session", "ada")
        return kept.called()

    with TestClient(app) as client:
        for path in ("/built", "/returned"):
            first = client.get(path)
            client.cookies.clear()  # or the next request would say who it is from
            second = client.get(path)
            client.cookies.clear()
            assert first.text != second.text
            assert "session=ada" in second.headers["set-cookie"]
            assert second.headers["cache-status"] == MADE
            assert "etag" not in second.headers


def test_a_response_that_is_streamed_or_has_work_to_do_afterwards_is_passed_on_as_it_is() -> None:
    kept, app = Kept(), FastAPI()
    done: list[str] = []

    def chunks() -> Iterator[bytes]:
        yield b"one "
        yield str(kept.called()).encode()

    @app.get("/stream")
    @kept.pages.response("stream")
    async def stream() -> StreamingResponse:
        return StreamingResponse(chunks(), media_type="text/plain")

    @app.get("/after")
    @kept.pages.response("after")
    async def after() -> Response:
        number = kept.called()
        return Response(str(number), background=BackgroundTask(done.append, f"after {number}"))

    @app.get("/tasks")
    @kept.pages.response("tasks")
    async def tasks(later: BackgroundTasks) -> int:
        # Tasks of FastAPI's own belong to the request. The value is kept, and they are not.
        number = kept.called()
        later.add_task(done.append, f"task {number}")
        return number

    with TestClient(app) as client:
        assert [client.get("/stream").text for _ in range(2)] == ["one 1", "one 2"]
        assert [client.get("/after").text for _ in range(2)] == ["3", "4"]
        assert [client.get("/tasks").json() for _ in range(2)] == [5, 5]
    assert done == ["after 3", "after 4", "task 5"]


def test_a_response_the_endpoint_says_is_not_to_be_kept_is_not() -> None:
    kept, app = Kept(BY_HEADER), FastAPI()

    @app.get("/built")
    @kept.pages.response("built")
    async def built() -> Response:
        return Response(str(kept.called()), headers={"Cache-Control": "max-age=5, No-Store"})

    @app.get("/returned")
    @kept.pages.response("returned")
    async def returned(response: Response) -> int:
        response.headers["Cache-Control"] = "no-store"
        return kept.called()

    @app.get("/private")
    @kept.pages.response("private")
    async def private() -> Response:
        # For one user, says the endpoint, and nothing here says which: so for nobody else.
        return Response(str(kept.called()), headers={"Cache-Control": "private"})

    @app.get("/private/{user_id}")
    @kept.users.response("private", entity="user_id")
    async def private_to(user_id: int) -> Response:
        return Response(str(kept.called()), headers={"Cache-Control": "private"})

    with TestClient(app) as client:
        assert [client.get("/built").text for _ in range(2)] == ["1", "2"]
        assert [client.get("/returned").json() for _ in range(2)] == [3, 4]
        assert [client.get("/private").text for _ in range(2)] == ["5", "6"]
        # An entity says what a response is about, and not whose it is.
        assert [client.get("/private/1").text for _ in range(2)] == ["7", "8"]
        assert [client.get("/private/1", headers=ADA).text for _ in range(2)] == ["9", "9"]


@dataclasses.dataclass
class Point:
    x: int


def test_a_value_that_cannot_be_kept_is_sent_all_the_same() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/point")
    @kept.pages.response("point", type=object)
    async def point() -> Point:
        return Point(kept.called())  # FastAPI can send it, and plain JSON cannot keep it

    with TestClient(app) as client:
        assert [client.get("/point").json() for _ in range(2)] == [{"x": 1}, {"x": 2}]
        assert client.get("/point").headers["cache-status"] == MADE
    assert [(told.operation, type(told.error)) for told in kept.watching.errors] == [
        ("set", TypeError)
    ] * 3


class Down:
    """A store that fails at whatever it is asked."""

    def __getattr__(self, name: str) -> object:
        async def fails(*args: object, **kwargs: object) -> object:
            msg = f"the store is down for {name}"
            raise ConnectionError(msg)

        return fails


def test_a_store_that_fails_is_never_the_callers_problem() -> None:
    watching, app = Watching(), FastAPI()
    pages = Cache(Down(), ttl=60, observers=[watching]).namespace("page")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType] - a double
    calls: list[int] = []

    @app.get("/count")
    @pages.response("count")
    async def count() -> int:
        calls.append(1)
        return len(calls)

    with TestClient(app) as client:
        got = [client.get("/count") for _ in range(2)]
    assert [each.json() for each in got] == [1, 2]
    assert got[1].headers["cache-status"] == MADE
    assert "etag" in got[1].headers  # it has one all the same
    assert {told.operation for told in watching.errors} == {"get"}


def test_a_response_made_while_its_resource_was_invalidated_is_sent_and_not_kept() -> None:
    store = MemoryStore()
    kept, app = Kept(), FastAPI()
    pages = Cache(store, clock=kept.clock, ttl=60).namespace("page")

    @app.get("/slow")
    @pages.response("slow")
    async def slow() -> int:
        number = kept.called()
        if number == 1:
            await pages.invalidate("slow")  # the data changed while it was being read
        return number

    with TestClient(app) as client:
        first = client.get("/slow")
        assert first.json() == 1
        assert first.headers["cache-status"] == MADE  # out of date before it was made
        assert client.get("/slow").json() == 2
        assert client.get("/slow").json() == 2


def test_a_route_needs_a_time_to_live_from_somewhere() -> None:
    pages = Cache().namespace("page")
    with pytest.raises(TypeError, match="ttl"):
        pages.response("count")
    with pytest.raises(TypeError, match="already has an entity"):
        Cache(ttl=60).namespace("user").entity(1).response("x", entity="user_id")


def test_what_cannot_be_an_endpoint_is_refused() -> None:
    pages = Cache(ttl=60).namespace("page")
    with pytest.raises(
        TypeError, match="entity names 'user_id', which is not an argument of count"
    ):

        @pages.response("count", entity="user_id")
        async def count() -> int:
            return 1

    with pytest.raises(TypeError, match="goes on a function"):
        pages.response("count")(type("Endpoint", (), {}))
