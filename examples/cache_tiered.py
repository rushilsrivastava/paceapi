"""Keep what is read far more than it changes in memory as well, for a few seconds."""

from fastapi import FastAPI

from paceapi import Cache, MemoryStore, TieredStore


class Settings:
    """A stand-in for your database, which notes each time it is read."""

    def __init__(self) -> None:
        self.flags = {"new-checkout": False}
        self.reads = 0

    async def all_flags(self) -> dict[str, bool]:
        self.reads += 1
        return dict(self.flags)

    async def switch(self, name: str, *, on: bool) -> None:
        self.flags[name] = on


def create_app(cache: Cache, db: Settings) -> FastAPI:
    app = FastAPI()
    flags = cache.namespace("flags", ttl=300)

    @flags.cached("all")
    async def all_flags() -> dict[str, bool]:
        return await db.all_flags()

    @flags.invalidates("all")
    async def switch_flag(name: str, *, on: bool) -> None:
        await db.switch(name, on=on)

    @app.get("/flags")
    async def read_flags() -> dict[str, bool]:
        return await all_flags()

    @app.put("/flags/{name}")
    async def write_flag(name: str, on: bool) -> dict[str, bool]:  # noqa: FBT001 - a query parameter
        await switch_flag(name, on=on)
        return await all_flags()

    return app


# --8<-- [start:tiered]
# The store every worker shares: in production, RedisStore(client).
shared = MemoryStore()

# Flags are read on every request and changed a few times a week. For two seconds after
# a read, this process answers from its own memory and asks the shared store nothing.
# Another worker's change is seen within those two seconds, and the worker that makes a
# change sees it at once. It is one cache's store: give a cache of what each user must
# read as they wrote it the shared store itself.
cache = Cache(TieredStore(shared, local_ttl=2.0))
# --8<-- [end:tiered]
app = create_app(cache, Settings())
