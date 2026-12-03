"""What a held place bounds: the endpoint, and not what the route's dependencies open."""

import asyncio
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI

from paceapi import ConcurrencyLimit
from paceapi.integrations.starlette import ConcurrencyLimitMiddleware
from tests.integrations.test_held_places import Door, asking, until

pytestmark = pytest.mark.anyio


class Pool:
    """A stand-in for a pool of database connections, which notes how many are out."""

    def __init__(self) -> None:
        self.opened = 0

    async def session(self) -> str:
        self.opened += 1
        return "a session"


def an_app(pool: Pool, door: Door, held: ConcurrencyLimit | None) -> FastAPI:
    app = FastAPI()

    async def report(db: Annotated[str, Depends(pool.session)]) -> int:
        del db
        return await door.through()

    app.get("/report")(report if held is None else held.held()(report))
    return app


async def test_a_place_on_a_route_is_taken_after_its_dependencies_have_run() -> None:
    # Which is why a request that fails authentication takes no place. It is also why
    # three requests open three sessions for a limit of one.
    pool, door, reports = Pool(), Door(), ConcurrencyLimit(1)
    three = asyncio.create_task(asking(an_app(pool, door, reports), *["/report"] * 3))
    await until(lambda: door.inside == 1 and reports.in_flight == 1)
    await asyncio.sleep(0.01)
    assert pool.opened == 3
    door.open.set()
    assert sorted(answer.status_code for answer in await three) == [200, 503, 503]


async def test_a_place_for_the_whole_app_is_taken_before_any_dependency_runs() -> None:
    pool, door, everything = Pool(), Door(), ConcurrencyLimit(1)
    app = an_app(pool, door, None)
    app.add_middleware(ConcurrencyLimitMiddleware, limit=everything)
    three = asyncio.create_task(asking(app, *["/report"] * 3))
    await until(lambda: door.inside == 1 and everything.in_flight == 1)
    await asyncio.sleep(0.01)
    assert pool.opened == 1
    door.open.set()
    assert sorted(answer.status_code for answer in await three) == [200, 503, 503]
