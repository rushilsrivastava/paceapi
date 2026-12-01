"""Give each customer the rate their plan allows."""

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException

from paceapi import MINUTE, Limiter, Rate


@dataclass(frozen=True)
class Customer:
    id: str
    plan: str


# A stand-in for wherever you keep API keys.
CUSTOMERS = {
    "free-key": Customer("acme", "free"),
    "pro-key": Customer("globex", "pro"),
}


# --8<-- [start:sources]
async def customer(x_api_key: Annotated[str | None, Header()] = None) -> Customer:
    found = CUSTOMERS.get(x_api_key or "")
    if found is None:
        raise HTTPException(401, "Unknown API key")
    return found


async def customer_key(who: Annotated[Customer, Depends(customer)]) -> str:
    return f"customer:{who.id}"


async def plan_rate(who: Annotated[Customer, Depends(customer)]) -> Rate:
    return Rate(20, MINUTE) if who.plan == "pro" else Rate(2, MINUTE)


# --8<-- [end:sources]


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:route]
    @app.get("/v1/data", dependencies=[Depends(limiter.limit(plan_rate, key=customer_key))])
    async def data(who: Annotated[Customer, Depends(customer)]) -> dict[str, str]:
        return {"customer": who.id}

    # --8<-- [end:route]
    return app


limiter = Limiter()
app = create_app(limiter)
