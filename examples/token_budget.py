"""Charge each customer for the tokens a reply used, which is only known afterwards."""

from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

from paceapi import Limiter, Meter, TokenBucket

CUSTOMERS = {"acme-key": "acme", "globex-key": "globex"}  # a stand-in for your API keys


class Prompt(BaseModel):
    prompt: str


class Reply(BaseModel):
    text: str
    tokens: int


async def ask_the_model(prompt: str) -> Reply:
    # A stand-in for a real model, which says how many tokens a reply used.
    return Reply(text=prompt.upper(), tokens=400)


# --8<-- [start:key]
async def customer_key(x_api_key: Annotated[str | None, Header()] = None) -> str:
    # The budget belongs to a customer you have checked, not to whatever a header says.
    customer = CUSTOMERS.get(x_api_key or "")
    if customer is None:
        raise HTTPException(401, "Unknown API key")
    return f"customer:{customer}"


# --8<-- [end:key]


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:route]
    budget = limiter.meter("1000/day", key=customer_key)

    @app.post("/chat")
    async def chat(prompt: Prompt, meter: Annotated[Meter, Depends(budget)]) -> Reply:
        # A caller with anything left of the day's budget gets this far.
        reply = await ask_the_model(prompt.prompt)
        # What the reply cost is known only now, and is counted whatever is left.
        await meter.charge(reply.tokens)
        return reply

    # --8<-- [end:route]
    return app


# --8<-- [start:limiter]
limiter = Limiter(algorithm=TokenBucket())
# --8<-- [end:limiter]
app = create_app(limiter)
