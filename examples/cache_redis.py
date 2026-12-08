"""Keep a cache in Redis, so every process shares it, and each release keeps its own."""

import os

from fastapi import FastAPI
from redis.asyncio import from_url

from paceapi import Cache
from paceapi.stores.redis import RedisStore

COUNTRIES = {"NZ": "New Zealand", "PT": "Portugal"}
LOADS: list[str] = []  # what was worked out, to show what the cache saves


def create_app(cache: Cache, greeting: str = "Hello") -> FastAPI:
    app = FastAPI()

    # --8<-- [start:namespaces]
    # What a user is shown is worked out by this release's code, and is kept for this
    # release: the one before it and the one after it each keep their own.
    users = cache.namespace("user", ttl=300)
    # A country's name is the same whichever release reads it, so it is kept across them.
    countries = cache.namespace("country", ttl=86400, persistent=True)
    # --8<-- [end:namespaces]

    @users.cached("greeting", entity="user_id")
    async def greet(user_id: int) -> str:
        LOADS.append(f"greeting for {user_id}")
        return f"{greeting}, user {user_id}"

    @app.get("/users/{user_id}/greeting")
    async def greeting_for(user_id: int) -> str:
        return await greet(user_id)

    @app.get("/countries/{code}")
    async def country(code: str) -> str:
        async def look_up() -> str:
            LOADS.append(f"country {code}")
            return COUNTRIES[code]

        return await countries.get_or_set(code, look_up, type=str)

    # --8<-- [start:after-rollout]
    @app.post("/admin/purge-other-releases")
    async def purge_other_releases() -> dict[str, int]:
        # What the release before this one cached is never read again, and stays in the
        # store until its time is up. Once every process runs this release, this removes it.
        return {"removed": await cache.purge_other_releases()}

    # --8<-- [end:after-rollout]
    return app


# --8<-- [start:store]
# The client is yours: create it as you would for anything else, and close it when
# your app shuts down. Nothing connects until the first request.
redis = from_url("redis://localhost:6379")
# The release is whatever names this build of your app: here, a variable your deploy sets.
cache = Cache(RedisStore(redis), release=os.environ.get("RELEASE"), store_timeout=0.25)
# --8<-- [end:store]
app = create_app(cache)
