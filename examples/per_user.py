"""Limit each signed-in user, whatever address they come from."""

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from paceapi import Limiter, RateLimitExceeded


@dataclass(frozen=True)
class User:
    id: int


# --8<-- [start:auth]
async def current_user(authorization: Annotated[str | None, Header()] = None) -> User:
    # A stand-in for your real authentication: a token of the form "Bearer user-<id>".
    token = (authorization or "").removeprefix("Bearer user-")
    if not token.isdigit():
        raise HTTPException(401, "Not signed in")
    return User(int(token))


async def user_key(user: Annotated[User, Depends(current_user)]) -> str:
    return f"user:{user.id}"


# --8<-- [end:auth]


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:route]
    @app.get("/me/reports", dependencies=[Depends(limiter.limit("3/minute", key=user_key))])
    async def reports(user: Annotated[User, Depends(current_user)]) -> dict[str, int]:
        return {"user": user.id}

    # --8<-- [end:route]

    # --8<-- [start:handler]
    @app.exception_handler(RateLimitExceeded)
    async def slow_down(_: Request, error: RateLimitExceeded) -> JSONResponse:
        headers = dict(error.headers or {})
        body = {"error": "slow_down", "retry_after_seconds": int(headers["Retry-After"])}
        return JSONResponse(body, status_code=error.status_code, headers=headers)

    # --8<-- [end:handler]
    return app


limiter = Limiter()
app = create_app(limiter)
