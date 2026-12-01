"""An app whose key and rate functions are defined under string annotations.

`from __future__ import annotations` turns every annotation into a string.
FastAPI resolves them against this module, so the limit must still work.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException

from paceapi import MINUTE, Limiter, Rate


@dataclass(frozen=True)
class Account:
    id: int
    plan: str


def account(authorization: Annotated[str | None, Header()] = None) -> Account:
    if authorization is None:
        raise HTTPException(401, "Not signed in")
    return Account(int(authorization), "pro" if authorization == "7" else "free")


def account_key(who: Annotated[Account, Depends(account)]) -> str:
    return f"account:{who.id}"


def account_rate(who: Annotated[Account, Depends(account)]) -> Rate:
    return Rate(3, MINUTE) if who.plan == "pro" else Rate(1, MINUTE)


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    @app.get("/reports", dependencies=[Depends(limiter.limit(account_rate, key=account_key))])
    async def reports(who: Annotated[Account, Depends(account)]) -> int:
        return who.id

    return app
