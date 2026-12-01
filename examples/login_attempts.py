"""Slow down password guessing without getting in the way of people who sign in."""

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from paceapi import Limiter, client_ip, combine

PASSWORDS = {"ada": "correct horse"}  # a stand-in for your user table


# --8<-- [start:key]
class Credentials(BaseModel):
    username: str = Field(max_length=255)  # longer than any real name is not a name
    password: str


def folded(username: str) -> str:
    # One rule for which spellings are one account, used to count and to look up.
    return username.strip().casefold()


async def account(credentials: Credentials) -> str:
    return "account:" + folded(credentials.username)


# --8<-- [end:key]


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:route]
    # Every attempt from an address counts against this one, whatever comes of it.
    attempts = limiter.limit("20/minute")
    # Five wrong passwords for one account from one address in fifteen
    # minutes, and that address has to wait before it tries that account
    # again. A login that works counts for nothing.
    wrong_for_an_account = limiter.limit(
        "5/15 minutes", count="failures", failures={401}, key=combine(account, client_ip)
    )
    # Thirty wrong passwords from one address in an hour, whichever accounts
    # they were for, and that address has to wait.
    wrong_from_an_address = limiter.limit("30/hour", count="failures", failures={401})

    @app.post(
        "/login",
        dependencies=[
            Depends(attempts),
            Depends(wrong_for_an_account),
            Depends(wrong_from_an_address),
        ],
    )
    async def login(credentials: Credentials) -> dict[str, str]:
        name = folded(credentials.username)
        if PASSWORDS.get(name) != credentials.password:
            raise HTTPException(status_code=401, detail="Wrong username or password.")
        return {"signed in as": name}

    # --8<-- [end:route]
    return app


limiter = Limiter()
app = create_app(limiter)
