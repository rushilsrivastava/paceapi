"""Invalidation and a database session that is committed after the endpoint has returned."""

import asyncio

import httpx

from paceapi import Cache
from tests.examples.test_examples import load


def test_a_read_between_the_write_and_its_commit_does_not_keep_what_is_out_of_date() -> None:
    # The usual shape of a FastAPI app: the session comes from a dependency that yields,
    # and is committed there, once the endpoint has returned. An invalidation on the
    # endpoint would run before that, and a read in between would ask the database,
    # be told the old name, and keep it for ten minutes.
    module = load("cache_after_commit")
    db = module.Database()
    app = module.create_app(Cache(), db)

    async def scene(client: httpx.AsyncClient) -> None:
        assert (await client.get("/users/1/name")).json() == "Ada"
        db.answering.clear()  # the next commit takes its time
        write = asyncio.create_task(client.put("/users/1/name", params={"name": "Countess"}))
        # The endpoint has returned and its commit has begun: nothing is committed yet.
        await asyncio.wait_for(db.committing.wait(), 5)
        between = await asyncio.wait_for(client.get("/users/1/name"), 5)
        assert between.json() == "Ada"  # true at that moment
        db.answering.set()
        assert (await asyncio.wait_for(write, 5)).status_code == 200
        assert db.names[1] == "Countess"
        assert (await client.get("/users/1/name")).json() == "Countess"

    async def played() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://app") as client:
            await scene(client)

    asyncio.run(played())
