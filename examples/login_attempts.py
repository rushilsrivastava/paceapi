"""Slow down password guessing without getting in the way of people who sign in."""

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel

from paceapi import Limiter

PASSWORDS = {"ada": "correct horse"}  # a stand-in for your user table


class Credentials(BaseModel):
    username: str
    password: str


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:route]
    # Five wrong passwords from one address in fifteen minutes, and that
    # address has to wait. A login that works counts for nothing.
    attempts = limiter.limit("5/15 minutes", count="failures", failures={401})

    @app.post("/login", dependencies=[Depends(attempts)])
    async def login(credentials: Credentials) -> dict[str, str]:
        if PASSWORDS.get(credentials.username) != credentials.password:
            raise HTTPException(status_code=401, detail="Wrong username or password.")
        return {"signed in as": credentials.username}

    # --8<-- [end:route]
    return app


limiter = Limiter()
app = create_app(limiter)
