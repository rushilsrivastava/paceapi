"""Limits by user in an app that signs people in with fastapi-users.

fastapi-users is not installed here. `StandIn` below has the one method this
recipe uses, with the same name, arguments and results, so the lines that
matter are the ones you would write with the real library.
"""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException

from paceapi import Limiter, client_ip, first_of


@dataclass(frozen=True)
class User:
    """What fastapi-users hands you: your user model, with an `id`."""

    id: uuid.UUID
    email: str
    is_active: bool = True


class StandIn:
    """Stands in for a `FastAPIUsers` object. The token is looked up in a dictionary."""

    def __init__(self, users: dict[str, User]) -> None:
        self._users = users

    def current_user(
        self, *, optional: bool = False, active: bool = False
    ) -> Callable[..., Awaitable[User | None]]:
        async def dependency(authorization: Annotated[str | None, Header()] = None) -> User | None:
            user = self._users.get((authorization or "").removeprefix("Bearer "))
            if user is not None and active and not user.is_active:
                user = None
            if user is None and not optional:
                raise HTTPException(status_code=401, detail="Unauthorized")
            return user

        return dependency


fastapi_users = StandIn(
    {
        "ada-token": User(uuid.UUID(int=1), "ada@example.com"),
        "grace-token": User(uuid.UUID(int=2), "grace@example.com"),
    }
)

# --8<-- [start:keys]
# These two lines are fastapi-users' own.
current_active_user = fastapi_users.current_user(active=True)
current_user_if_any = fastapi_users.current_user(active=True, optional=True)


async def user_key(user: Annotated[User, Depends(current_active_user)]) -> str:
    # The id is a UUID with one database and something else with another.
    return f"user:{user.id}"


async def user_key_if_any(
    user: Annotated[User | None, Depends(current_user_if_any)],
) -> str | None:
    return None if user is None else f"user:{user.id}"


# --8<-- [end:keys]


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:routes]
    per_user = limiter.limit("3/minute", key=user_key)
    # Someone who is signed in is counted as that user, and anyone else by address.
    per_caller = limiter.limit("3/minute", key=first_of(user_key_if_any, client_ip))

    @app.get("/me", dependencies=[Depends(per_user)])
    async def me(user: Annotated[User, Depends(current_active_user)]) -> dict[str, str]:
        return {"email": user.email}

    @app.get("/articles", dependencies=[Depends(per_caller)])
    async def articles() -> list[str]:
        return ["On counting", "On waiting"]

    # --8<-- [end:routes]
    return app


limiter = Limiter()
app = create_app(limiter)
