"""Keep a user's profile in a cache, and drop it when the profile changes."""

from fastapi import FastAPI, HTTPException

from paceapi import Cache

PROFILES = {1: {"name": "Ada"}, 2: {"name": "Grace"}}  # a stand-in for your database
LOADS: list[int] = []  # whose profile was loaded from it, to show what the cache saves


async def load_profile(user_id: int) -> dict[str, str]:
    LOADS.append(user_id)
    return dict(PROFILES[user_id])


def create_app(cache: Cache) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:cache]
    # Everything about users is kept for ten minutes unless a call says otherwise.
    users = cache.namespace("user", ttl=600)

    @app.get("/users/{user_id}")
    async def profile(user_id: int) -> object:
        if user_id not in PROFILES:
            raise HTTPException(status_code=404, detail="No such user.")
        # Loaded the first time, and served from the cache after that.
        return await users.scope(user_id).get_or_set("profile", lambda: load_profile(user_id))

    @app.put("/users/{user_id}")
    async def rename(user_id: int, name: str) -> dict[str, str]:
        PROFILES[user_id] = {"name": name}
        # Whatever is cached for this user is out of date now. Nobody else's is.
        await users.scope(user_id).invalidate()
        return PROFILES[user_id]

    # --8<-- [end:cache]
    return app


cache = Cache()
app = create_app(cache)
