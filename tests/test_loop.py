"""Which event loop the tests run on."""

import asyncio
import os

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

ASKED_FOR_UVLOOP = os.environ.get("PACEAPI_UVLOOP") == "1"


async def which() -> str:
    """Where the loop this runs on comes from."""
    return type(asyncio.get_running_loop()).__module__


@pytest.mark.anyio
async def test_the_suite_runs_on_the_loop_it_was_asked_for() -> None:
    # A job that asks for uvloop and is quietly given asyncio's own loop would prove nothing.
    assert (await which()).startswith("uvloop") == ASKED_FOR_UVLOOP


def test_a_test_client_runs_the_app_on_the_loop_that_was_asked_for() -> None:
    # Hundreds of tests reach the app through Starlette's client, which starts a loop of its own.
    async def said(request: Request) -> PlainTextResponse:
        del request
        return PlainTextResponse(await which())

    with TestClient(Starlette(routes=[Route("/", said)])) as client:
        assert client.get("/").text.startswith("uvloop") == ASKED_FOR_UVLOOP


def test_a_loop_a_test_starts_for_itself_is_the_one_that_was_asked_for() -> None:
    assert asyncio.run(which()).startswith("uvloop") == ASKED_FOR_UVLOOP
