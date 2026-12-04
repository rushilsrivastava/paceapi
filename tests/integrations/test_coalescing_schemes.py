"""Coalescing behind a FastAPI security scheme: what was made for one key is that key's."""

import asyncio
from collections.abc import Sequence
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI
from fastapi.security import APIKeyHeader

from paceapi.integrations.starlette import CoalescingMiddleware
from tests.integrations.test_held_places import Door, asking, until

pytestmark = pytest.mark.anyio

ME = "/me"
A = {"X-API-Key": "a"}
B = {"X-API-Key": "b"}


def known_by_a_key(
    door: Door, *, needed: bool = True, credentials: Sequence[str] | None = None
) -> FastAPI:
    """An app whose callers are known by an API key, in a header of its own.

    Args:
        door: What keeps a request in the endpoint until it is opened.
        needed: Whether a request without a key is turned away.
        credentials: What the middleware is told of, where that is not its default.
    """
    key = APIKeyHeader(name="X-API-Key", auto_error=needed)
    app = FastAPI()
    if credentials is None:
        app.add_middleware(CoalescingMiddleware)
    else:
        app.add_middleware(CoalescingMiddleware, credentials=credentials)

    @app.get(ME)
    async def me(mine: Annotated[str | None, Depends(key)]) -> str:
        await door.through()
        return mine or "nobody"

    return app


async def test_what_was_made_for_one_api_key_is_not_shared_with_another() -> None:
    door = Door()
    app = known_by_a_key(door)
    one = asyncio.create_task(asking(app, ME, **A))
    await until(lambda: door.inside == 1)
    other = asyncio.create_task(asking(app, ME, **B))
    await asyncio.sleep(0.01)
    assert door.inside == 1  # nothing the middleware was told of tells them apart: it waits
    door.open.set()
    assert [answer.json() for answer in [*await one, *await other]] == ["a", "b"]
    assert door.inside == 2


async def test_one_api_keys_own_requests_are_answered_by_one() -> None:
    door = Door()
    app = known_by_a_key(door)
    mine = asyncio.create_task(asking(app, ME, ME, **A))
    await until(lambda: door.inside == 1)
    await asyncio.sleep(0.01)
    door.open.set()
    assert [answer.json() for answer in await mine] == ["a", "a"]
    assert door.inside == 1


async def test_a_request_with_a_key_is_not_sent_what_was_made_for_nobody() -> None:
    door = Door()
    app = known_by_a_key(door, needed=False)
    nobody = asyncio.create_task(asking(app, ME))
    await until(lambda: door.inside == 1)
    keyed = asyncio.create_task(asking(app, ME, **A))
    await asyncio.sleep(0.01)
    assert door.inside == 1
    door.open.set()
    assert [answer.json() for answer in [*await nobody, *await keyed]] == ["nobody", "a"]
    assert door.inside == 2


async def test_requests_that_carry_no_key_are_answered_by_one() -> None:
    door = Door()
    app = known_by_a_key(door, needed=False)
    both = asyncio.create_task(asking(app, ME, ME))
    await until(lambda: door.inside == 1)
    await asyncio.sleep(0.01)
    door.open.set()
    assert [answer.json() for answer in await both] == ["nobody", "nobody"]
    assert door.inside == 1


async def test_a_middleware_told_of_the_keys_header_takes_two_keys_for_two_callers() -> None:
    door = Door()
    app = known_by_a_key(door, credentials=["Authorization", "Cookie", "X-API-Key"])
    one = asyncio.create_task(asking(app, ME, **A))
    other = asyncio.create_task(asking(app, ME, **B))
    await until(lambda: door.inside == 2)  # neither waited for the other
    door.open.set()
    assert [answer.json() for answer in [*await one, *await other]] == ["a", "b"]
