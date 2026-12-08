"""An app that kept its responses with fastapi-cache2, after moving to paceapi."""

from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

from paceapi import Cache
from paceapi.cache.serializers import PickleSerializer


class User(BaseModel):
    id: int


class Article(BaseModel):
    id: int
    title: str


class Database:
    """A stand-in for your database, which notes each time it is read."""

    def __init__(self) -> None:
        self.articles = {1: Article(id=1, title="Tea"), 2: Article(id=2, title="Cups")}
        self.saved: dict[int, list[int]] = {}
        self.reads: list[str] = []

    async def all_articles(self, language: str) -> list[Article]:
        self.reads.append(f"articles in {language}")
        return list(self.articles.values())

    async def saved_by(self, user_id: int) -> list[Article]:
        self.reads.append(f"saved by {user_id}")
        return [self.articles[each] for each in self.saved.get(user_id, [])]

    async def rates(self) -> dict[str, float]:
        self.reads.append("rates")
        return {"EUR": 0.92, "NZD": 1.71}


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

    # --8<-- [start:namespaces]
    # A namespace is an object you make once, where it was a string on each decorator.
    pages = cache.namespace("page", ttl=60)
    users = cache.namespace("user", ttl=300)
    # --8<-- [end:namespaces]

    # --8<-- [start:route]
    # Was: @cache(expire=60)
    @app.get("/articles")
    @pages.response("articles", vary=["Accept-Language"])
    async def articles(accept_language: Annotated[str, Header()] = "en") -> list[Article]:
        return await db.all_articles(accept_language)

    # --8<-- [end:route]

    # --8<-- [start:per_user]
    # Was: @cache(expire=300, namespace="saved", key_builder=a_builder_that_read_the_user)
    # A browser that has a copy does not hear of what is cleared here. `client_ttl=0` has
    # it ask every time, so that a user sees their own change at once.
    @app.get("/me/saved")
    @users.response("saved", entity=user_id, client_ttl=0)
    async def saved(user: CurrentUser) -> list[Article]:
        return await db.saved_by(user.id)

    # --8<-- [end:per_user]

    # --8<-- [start:clear]
    # Was a call to FastAPICache.clear in the endpoint, which cleared it for every user.
    @app.put("/me/saved/{article_id}")
    @users.invalidates("saved", entity=user_id)
    async def save(user: CurrentUser, article_id: int) -> list[int]:
        if article_id not in db.articles:
            raise HTTPException(404, "No such article")
        mine = db.saved.setdefault(user.id, [])
        # Said twice, by a client that never heard back, it is saved once.
        if article_id not in mine:
            mine.append(article_id)
        return mine

    # In an app of your own this is behind whatever lets only an administrator in.
    @app.post("/admin/articles/refresh")
    async def refresh_articles() -> None:
        # Was a call to FastAPICache.clear, with the namespace "articles".
        await pages.invalidate("articles")

    # --8<-- [end:clear]

    # --8<-- [start:function]
    # Was: @cache(expire=3600) on a function that is not an endpoint.
    @pages.cached("rates", ttl=3600)
    async def rates() -> dict[str, float]:
        return await db.rates()

    # --8<-- [end:function]

    @app.get("/rates")
    async def read_rates() -> dict[str, float]:
        return await rates()

    # --8<-- [start:coder]
    # Was: @cache(coder=PickleCoder). Unpickling runs code, there as here: keep pickles
    # only in a store that nothing you do not trust can write to.
    blobs = cache.namespace("blob", ttl=600, serializer=PickleSerializer())
    # --8<-- [end:coder]

    @app.get("/blob")
    async def blob() -> dict[str, float]:
        return await blobs.get_or_set("rates", db.rates, type=dict[str, float])

    return app


# --8<-- [start:setup]
# Was: FastAPICache.init(RedisBackend(redis), prefix="myapp") when the app started.
# A cache is an object like any other. With no store it keeps its values in memory; give
# it RedisStore(redis) to share them, and enabled=False to switch it off from a setting.
# `credentials` names the headers callers sign in with, so a route can be cached per
# caller. Without it, signed-in requests are not cached.
cache = Cache(prefix="myapp", credentials=["Authorization", "Cookie"])
# --8<-- [end:setup]
app = create_app(cache, Database())
