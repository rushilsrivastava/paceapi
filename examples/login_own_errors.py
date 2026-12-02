"""Slow down password guessing in an app that raises errors of its own."""

from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from paceapi import Limiter, Meter, client_ip, combine

PASSWORDS = {"ada": "correct horse"}  # a stand-in for your user table


class Credentials(BaseModel):
    username: str = Field(max_length=255)
    password: str


async def account(credentials: Credentials) -> str:
    return "account:" + credentials.username.strip().casefold()


class WrongPasswordError(Exception):
    """The app's own error, which a handler below answers with a 401."""


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    @app.exception_handler(WrongPasswordError)
    async def unauthorized(request: Request, error: WrongPasswordError) -> JSONResponse:
        del request, error
        return JSONResponse({"detail": "Wrong username or password."}, status_code=401)

    # --8<-- [start:route]
    # A meter admits callers with remaining budget and charges only what the endpoint reports.
    guesses = limiter.meter("5/15 minutes", key=combine(account, client_ip))

    @app.post("/login")
    async def login(
        credentials: Credentials, meter: Annotated[Meter, Depends(guesses)]
    ) -> dict[str, str]:
        name = credentials.username.strip().casefold()
        if PASSWORDS.get(name) != credentials.password:
            # Charge here, where the failure is known. `count="failures"` would see
            # `WrongPasswordError` as a 500, before the handler maps it to 401.
            await meter.charge(1)
            raise WrongPasswordError
        return {"signed in as": name}

    # --8<-- [end:route]
    return app


limiter = Limiter()
app = create_app(limiter)
