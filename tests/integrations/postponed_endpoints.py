"""Endpoints defined under string annotations, as in most apps.

`from __future__ import annotations` turns every annotation into a string, to be
read against this module. A decorator that wraps an endpoint must still let
FastAPI read them, on every FastAPI this package supports.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from starlette.requests import Request  # noqa: TC002 - needed when the annotations are read
from starlette.responses import Response  # noqa: TC002 - as above

if TYPE_CHECKING:
    from decimal import Decimal

    from paceapi import Cache


class User(BaseModel):
    id: int
    name: str


class Profile(BaseModel):
    id: int
    bio: str


def current_user(authorization: Annotated[str | None, Header()] = None) -> User:
    if authorization != "Bearer ada":
        raise HTTPException(401, "Not signed in")
    return User(id=1, name="Ada")


CurrentUser = Annotated[User, Depends(current_user)]


def whose(user: User) -> int:
    return user.id


async def plain(item_id: int, user: CurrentUser, q: str | None = None) -> Profile:
    return Profile(id=item_id, bio=f"{user.name} {q}")


async def with_both(request: Request, response: Response, user: CurrentUser) -> Profile:
    return Profile(id=user.id, bio=request.url.path)


async def with_more(item_id: int, *rest: str, **more: int) -> Profile:
    return Profile(id=item_id, bio="")


async def unreadable(item_id: int, price: Decimal) -> Profile:
    return Profile(id=item_id, bio=str(price))


def router(cache: Cache, calls: list[str]) -> APIRouter:
    """Routes whose responses are kept, and one that makes them out of date."""
    users = cache.namespace("user")
    routes = APIRouter()

    @routes.get("/me")
    @users.response("profile", scope=whose)
    async def me(user: CurrentUser, q: str | None = None) -> Profile:
        calls.append("me")
        return Profile(id=user.id, bio=f"{user.name} {q}")

    @routes.get("/sync")
    @users.response("sync", scope=whose)
    def sync(user: CurrentUser) -> Profile:
        calls.append("sync")
        return Profile(id=user.id, bio="sync")

    @routes.put("/me")
    @users.invalidates("profile", scope=whose)
    async def change(user: CurrentUser) -> Profile:
        calls.append("change")
        return Profile(id=user.id, bio="changed")

    return routes
