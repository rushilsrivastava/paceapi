"""Limit signed-in callers by user and everyone else by address, at different rates."""

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, FastAPI, Header

from paceapi import Limiter, client_ip, first_of


@dataclass(frozen=True)
class User:
    id: int


# --8<-- [start:keys]
async def optional_user(
    authorization: Annotated[str | None, Header()] = None,
) -> User | None:
    # A stand-in for your real authentication. It returns None for a caller who is
    # not signed in, where a route that requires sign-in would answer 401.
    token = (authorization or "").removeprefix("Bearer user-")
    return User(int(token)) if token.isdigit() else None


async def user_key(user: Annotated[User | None, Depends(optional_user)]) -> str | None:
    return None if user is None else f"user:{user.id}"


# A signed-in caller is counted as that user; anyone else by their address.
caller = first_of(user_key, client_ip)


async def caller_rate(user: Annotated[User | None, Depends(optional_user)]) -> str:
    return "2/minute" if user is None else "10/minute"


# --8<-- [end:keys]


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:route]
    @app.get("/feed", dependencies=[Depends(limiter.limit(caller_rate, key=caller))])
    async def feed() -> dict[str, list[str]]:
        return {"items": []}

    # --8<-- [end:route]
    return app


limiter = Limiter()
app = create_app(limiter)
