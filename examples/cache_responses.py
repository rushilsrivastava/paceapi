"""Keep a route's response for each user, and drop it when they change what it shows."""

from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

from paceapi import Cache


class User(BaseModel):
    id: int


class Preferences(BaseModel):
    theme: str = "light"
    language: str = "en"


class Database:
    """A stand-in for your database, which notes each time it is read."""

    def __init__(self) -> None:
        self.preferences: dict[int, Preferences] = {}
        self.reads: list[int] = []

    async def preferences_of(self, user_id: int) -> Preferences:
        self.reads.append(user_id)
        return self.preferences.get(user_id, Preferences())

    async def save(self, user_id: int, preferences: Preferences) -> None:
        self.preferences[user_id] = preferences


def current_user(authorization: Annotated[str | None, Header()] = None) -> User:
    """A stand-in for your authentication: `Authorization: Bearer <user id>`."""
    scheme, _, user_id = (authorization or "").partition(" ")
    if scheme != "Bearer" or not user_id.isdecimal():
        raise HTTPException(401, "Not signed in")
    return User(id=int(user_id))


CurrentUser = Annotated[User, Depends(current_user)]


def user_id(user: User) -> int:
    return user.id


def create_app(cache: Cache, db: Database) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:responses]
    users = cache.namespace("user", ttl=300)

    # Placed below `@app.get`, so auth runs before cache lookup.
    # `private=True`: one copy for each user, whatever token or cookie they signed in
    # with, sent as `Cache-Control: private`.
    @app.get("/preferences")
    @users.response("preferences", entity=user_id, private=True, client_ttl=30)
    async def preferences(user: CurrentUser) -> Preferences:
        return await db.preferences_of(user.id)

    # Invalidates only this user's cached preferences after the write succeeds.
    @app.put("/preferences")
    @users.invalidates("preferences", entity=user_id)
    async def change(user: CurrentUser, new: Preferences) -> Preferences:
        await db.save(user.id, new)
        return new

    # --8<-- [end:responses]
    return app


# --8<-- [start:cache]
# The headers callers sign in with. A route that is neither `private=True` nor
# `shared=True` caches a copy per caller, keyed on their values. Without `credentials`,
# such a route does not cache signed-in requests.
cache = Cache(credentials=["Authorization", "Cookie"])
# --8<-- [end:cache]
app = create_app(cache, Database())
