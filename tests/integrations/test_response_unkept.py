"""A response that is not kept: its route says why, once, by its endpoint's name."""

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI, Response
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.routing import Route

from paceapi.integrations.starlette import ResponseCacheMiddleware
from tests.integrations.responses import MADE, STORED, Kept

ONCE = "This is logged once for each route."


def warned(caplog: pytest.LogCaptureFixture) -> list[str]:
    assert {record.levelno for record in caplog.records} <= {logging.WARNING}
    return [record.getMessage() for record in caplog.records]


def test_a_body_that_is_not_in_memory_is_said_once_not_to_be_kept(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    kept, app = Kept(), FastAPI()
    report = tmp_path / "report.csv"
    report.write_text("day,total\n")

    def rows() -> Iterator[bytes]:
        yield b"day,total\n"

    @app.get("/streamed")
    @kept.pages.response("streamed", shared=True)
    async def streamed() -> Response:
        return StreamingResponse(rows(), media_type="text/csv")

    @app.get("/filed", response_class=FileResponse)
    @kept.pages.response("filed", shared=True)
    async def filed() -> str:
        return str(report)

    with TestClient(app) as client, caplog.at_level(logging.WARNING, logger="paceapi"):
        for path in ("/streamed", "/filed"):
            for _ in range(3):
                got = client.get(path)
                assert (got.text, got.headers["cache-status"]) == ("day,total\n", MADE)
    told = warned(caplog)
    assert len(told) == 2  # once for each route, however many requests
    for line, owner in zip(told, ("streamed", "filed"), strict=True):
        assert line.startswith(f"{owner}(): a response was not cached, because its body is not")
        assert "StreamingResponse" in line
        assert line.endswith(ONCE)


def test_a_background_task_is_said_once_to_keep_a_response_from_being_kept(
    caplog: pytest.LogCaptureFixture,
) -> None:
    kept, app, ran = Kept(), FastAPI(), list[int]()

    @app.get("/sent")
    @kept.pages.response("sent", shared=True)
    async def sent() -> Response:
        return PlainTextResponse("sent", background=BackgroundTask(ran.append, kept.called()))

    with TestClient(app) as client, caplog.at_level(logging.WARNING, logger="paceapi"):
        assert [client.get("/sent").headers["cache-status"] for _ in range(2)] == [MADE, MADE]
    assert ran == [1, 2]
    (line,) = warned(caplog)
    assert line.startswith("sent(): a response was not cached, because it has a background task")
    assert line.endswith(ONCE)


def test_a_cookie_is_said_once_to_keep_a_response_from_being_kept(
    caplog: pytest.LogCaptureFixture,
) -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/built")
    @kept.pages.response("built", shared=True)
    async def built() -> Response:
        response = PlainTextResponse("built")
        response.set_cookie("seen", "yes")
        return response

    @app.get("/returned")
    @kept.pages.response("returned", shared=True)
    async def returned(response: Response) -> str:
        response.set_cookie("seen", "yes")
        return "returned"

    with TestClient(app) as client, caplog.at_level(logging.WARNING, logger="paceapi"):
        for path in ("/built", "/returned"):
            for _ in range(2):
                got = client.get(path)
                assert got.headers["cache-status"] == MADE
                assert got.headers["set-cookie"].startswith("seen=yes")
    told = warned(caplog)
    assert len(told) == 2
    for line, owner in zip(told, ("built", "returned"), strict=True):
        assert line.startswith(f"{owner}(): a response was not cached, because it sets a cookie")
        assert line.endswith(ONCE)


def test_a_header_a_response_varies_by_and_its_route_does_not_list_is_named(
    caplog: pytest.LogCaptureFixture,
) -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/unlisted")
    @kept.pages.response("unlisted", shared=True, vary=["Accept"])
    async def unlisted(response: Response) -> str:
        response.headers["Vary"] = "Accept, Accept-Language"
        return "bonjour"

    @app.get("/listed")
    @kept.pages.response("listed", shared=True, vary=["Accept-Language"])
    async def listed(response: Response) -> str:
        response.headers["Vary"] = "Accept-Language"
        return "bonjour"

    with TestClient(app) as client, caplog.at_level(logging.WARNING, logger="paceapi"):
        assert [client.get("/unlisted").headers["cache-status"] for _ in range(2)] == [MADE] * 2
        assert client.get("/listed").headers["cache-status"] == STORED
    (line,) = warned(caplog)
    assert line.startswith(
        "unlisted(): a response was not cached, because it has Vary: accept-language"
    )
    assert 'vary=["accept-language"]' in line
    assert line.endswith(ONCE)


def test_each_reason_is_said_once_for_a_route(caplog: pytest.LogCaptureFixture) -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/either")
    @kept.pages.response("either", shared=True)
    async def either(*, cookie: bool = False) -> Response:
        if cookie:
            response = PlainTextResponse("with a cookie")
            response.set_cookie("seen", "yes")
            return response
        return StreamingResponse(iter([b"streamed"]))

    with TestClient(app) as client, caplog.at_level(logging.WARNING, logger="paceapi"):
        for _ in range(2):
            assert client.get("/either").text == "streamed"
            assert client.get("/either?cookie=true").text == "with a cookie"
    told = warned(caplog)
    assert ["its body is not" in line for line in told] == [True, False]
    assert ["sets a cookie" in line for line in told] == [False, True]


def test_what_an_endpoint_says_of_one_response_is_not_warned_of(
    caplog: pytest.LogCaptureFixture,
) -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/said/{what}")
    @kept.pages.response("said", shared=True)
    async def said(what: str) -> Response:
        return PlainTextResponse(str(kept.called()), headers={"Cache-Control": what})

    @app.get("/missing")
    @kept.pages.response("missing", shared=True)
    async def missing() -> Response:
        return PlainTextResponse("no such thing", 404)

    @app.get("/part")
    @kept.pages.response("part", shared=True)
    async def part(response: Response) -> str:
        response.status_code = 206
        return "some of it"

    with TestClient(app) as client, caplog.at_level(logging.WARNING, logger="paceapi"):
        for path in ("/said/no-store", "/said/no-cache", "/said/private", "/missing", "/part"):
            assert [client.get(path).headers["cache-status"] for _ in range(2)] == [MADE] * 2
    assert caplog.records == []


def test_a_middleware_that_keeps_responses_warns_of_none(
    caplog: pytest.LogCaptureFixture,
) -> None:
    kept = Kept()

    async def cookie(request: Request) -> Response:
        response = PlainTextResponse("with a cookie")
        response.set_cookie("seen", "yes")
        return response

    async def stream(request: Request) -> Response:
        return StreamingResponse(iter([b"streamed"]), headers={"Vary": "Accept-Language"})

    app = Starlette(
        routes=[Route("/cookie", cookie), Route("/stream", stream)],
        middleware=[Middleware(ResponseCacheMiddleware, namespace=kept.pages, resource="all")],
    )
    with caplog.at_level(logging.WARNING, logger="paceapi"):
        # A client for each: the cookie one is sent would keep the other from being looked for.
        with TestClient(app) as client:
            assert [client.get("/stream").headers["cache-status"] for _ in range(2)] == [MADE] * 2
        with TestClient(app) as client:
            assert client.get("/cookie").headers["cache-status"] == MADE
            assert "hit" not in client.get("/cookie").headers["cache-status"]  # has the cookie
    assert caplog.records == []
