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

    # Kept for each user for five minutes. The decorator goes under the route's own, on
    # the endpoint, which FastAPI calls only once the user is known: nobody who is not
    # signed in is sent what is kept. Their browser may keep it for half a minute, and
    # no cache on the way may keep it at all. `vary` names the header that says who is
    # asking, so that a browser two people use keeps it for the one who sent it.
    @app.get("/preferences")
    @users.response(
        "preferences", scope=user_id, client_ttl=30, private=True, vary=["Authorization"]
    )
    async def preferences(user: CurrentUser) -> Preferences:
        return await db.preferences_of(user.id)

    # Once this has returned, that user's kept response is out of date.
    @app.put("/preferences")
    @users.invalidates("preferences", scope=user_id)
    async def change(user: CurrentUser, new: Preferences) -> Preferences:
        await db.save(user.id, new)
        return new

    # --8<-- [end:responses]
    return app


cache = Cache()
app = create_app(cache, Database())
