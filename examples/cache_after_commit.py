"""Invalidate after the write is committed, where a dependency does the committing."""

import asyncio
from collections.abc import AsyncGenerator
from typing import Annotated

from fastapi import Depends, FastAPI

from paceapi import Cache


class Database:
    """A stand-in for your database: what is in it is what has been committed."""

    def __init__(self) -> None:
        self.names = {1: "Ada", 2: "Grace"}
        self.answering = asyncio.Event()  # cleared by a test, to make a commit take its time
        self.answering.set()

    async def write(self, names: dict[int, str]) -> None:
        await self.answering.wait()
        self.names.update(names)


class Session:
    """A unit of work. What it changes is seen by others once it is committed."""

    def __init__(self, db: Database) -> None:
        self._db = db
        self.renamed: dict[int, str] = {}

    async def name_of(self, user_id: int) -> str:
        return self.renamed.get(user_id, self._db.names[user_id])

    async def commit(self) -> None:
        if self.renamed:
            await self._db.write(self.renamed)


def create_app(cache: Cache, db: Database) -> FastAPI:
    app = FastAPI()
    users = cache.namespace("user", ttl=600)

    # --8<-- [start:session]
    async def session() -> AsyncGenerator[Session]:
        opened = Session(db)
        yield opened  # the endpoint runs here, and returns
        await opened.commit()
        # Only now can anyone else read what was written, so only now is what was
        # kept out of date. Invalidated before the commit, a read in between would
        # load the old name and keep it.
        for user_id in opened.renamed:
            await users.scope(user_id).invalidate("name")

    # --8<-- [end:session]

    @app.get("/users/{user_id}/name")
    async def name(user_id: int, db: Annotated[Session, Depends(session)]) -> str:
        return await users.scope(user_id).get_or_set("name", lambda: db.name_of(user_id), type=str)

    # --8<-- [start:write]
    @app.put("/users/{user_id}/name")
    async def rename(user_id: int, name: str, db: Annotated[Session, Depends(session)]) -> str:
        db.renamed[user_id] = name  # nothing is invalidated here: nothing is committed yet
        return name

    # --8<-- [end:write]
    return app


cache = Cache()
app = create_app(cache, Database())
