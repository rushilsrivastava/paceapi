"""FastAPI app migrated from fastapi-limiter to paceapi."""

from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from paceapi import SECOND, Limiter, Rate, RateLimitExceeded


# --8<-- [start:identifier]
async def current_user(authorization: Annotated[str | None, Header()] = None) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing bearer token")
    return authorization.removeprefix("Bearer ")


async def user_key(user: Annotated[str, Depends(current_user)]) -> str:
    return f"user:{user}"


# --8<-- [end:identifier]


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:callback]
    # Replaces fastapi-limiter's `callback=` with a standard FastAPI exception handler.
    @app.exception_handler(RateLimitExceeded)
    async def rate_limited(_: Request, exc: RateLimitExceeded) -> JSONResponse:
        headers = dict(exc.headers or {})
        return JSONResponse(
            {"detail": "Too many requests", "retry_after": int(headers["Retry-After"])},
            status_code=exc.status_code,
            headers=headers,
        )

    # --8<-- [end:callback]

    # --8<-- [start:routes]
    # Replaces `Depends(RateLimiter(times=2, seconds=5))` or `pyrate_limiter` `Rate(2, 5s)`.
    @app.get("/ping", dependencies=[Depends(limiter.limit(Rate(2, 5 * SECOND)))])
    async def ping() -> dict[str, str]:
        return {"msg": "pong"}

    # Replaces `identifier=` with a FastAPI dependency key; 401s are never counted.
    @app.get("/me", dependencies=[Depends(limiter.limit("3/minute", key=user_key))])
    async def me(user: Annotated[str, Depends(current_user)]) -> dict[str, str]:
        return {"user": user}

    # --8<-- [end:routes]
    return app


# --8<-- [start:setup]
# No global `FastAPILimiter.init(redis)` needed; pass `RedisStore(client)` in production.
limiter = Limiter()
# --8<-- [end:setup]
app = create_app(limiter)
