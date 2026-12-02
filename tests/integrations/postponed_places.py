"""Endpoints that hold a place, in a module whose annotations are postponed, as most are."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from fastapi import Depends, FastAPI
from pydantic import BaseModel

if TYPE_CHECKING:
    from paceapi.traffic.concurrency import ConcurrencyLimit


class Report(BaseModel):
    month: str
    by: str


def current_user() -> str:
    return "ada"


def an_app(limit: ConcurrencyLimit) -> FastAPI:
    app = FastAPI()

    @app.get("/reports/{month}")
    @limit.held(key="user")
    async def report(month: str, user: Annotated[str, Depends(current_user)]) -> Report:
        return Report(month=month, by=user)

    return app
