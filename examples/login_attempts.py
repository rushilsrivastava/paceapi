"""Slow down password guessing without getting in the way of people who sign in."""

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from paceapi import Limiter, client_ip, combine

PASSWORDS = {"ada": "correct horse"}  # a stand-in for your user table


# --8<-- [start:key]
class Credentials(BaseModel):
    # Without a longest length, a made-up name could be a key of any size.
    username: str = Field(max_length=255)
    password: str


async def account(credentials: Credentials) -> str:
    # The name as you would look it up, so that "Ada " and "ada" are one account.
    return "account:" + credentials.username.strip().casefold()


# --8<-- [end:key]


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:route]
    # Five wrong passwords for one account from one address in fifteen
    # minutes, and that address has to wait before it tries that account
    # again. A login that works counts for nothing.
    wrong_passwords = limiter.limit(
        "5/15 minutes", count="failures", failures={401}, key=combine(account, client_ip)
    )
    # Every attempt from an address counts against this one, whatever comes of it.
    attempts = limiter.limit("20/minute")

    @app.post("/login", dependencies=[Depends(attempts), Depends(wrong_passwords)])
    async def login(credentials: Credentials) -> dict[str, str]:
        if PASSWORDS.get(credentials.username) != credentials.password:
            raise HTTPException(status_code=401, detail="Wrong username or password.")
        return {"signed in as": credentials.username}

    # --8<-- [end:route]
    return app


limiter = Limiter()
app = create_app(limiter)
