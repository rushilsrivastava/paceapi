"""Charge each customer for the tokens a reply used, which is only known afterwards."""

import asyncio
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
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


async def stream_from_the_model(prompt: str) -> AsyncIterator[tuple[str, int]]:
    # A stand-in for a model that streams its reply, and says what each piece used.
    for word in prompt.split():
        await asyncio.sleep(0)
        yield word.upper() + " ", 100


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
    # One budget for a customer, whichever route spends it: that is what the scope
    # says. Without one, each route would keep a budget of its own.
    budget = limiter.meter("1000/day", key=customer_key, scope="tokens")

    @app.post("/chat")
    async def chat(prompt: Prompt, meter: Annotated[Meter, Depends(budget)]) -> Reply:
        # A caller with anything left of the day's budget gets this far.
        reply = await ask_the_model(prompt.prompt)
        # What the reply cost is known only now, and is counted whatever is left.
        await meter.charge(reply.tokens)
        return reply

    # --8<-- [end:route]

    # --8<-- [start:stream]
    @app.post("/chat/stream")
    async def chat_stream(
        prompt: Prompt, meter: Annotated[Meter, Depends(budget)]
    ) -> StreamingResponse:
        async def reply() -> AsyncIterator[str]:
            used = 0
            try:
                async for piece, tokens in stream_from_the_model(prompt.prompt):
                    used += tokens
                    yield piece
            finally:
                # Whether the reply ended or the caller hung up, what was sent
                # is charged. A caller who hangs up cancels this task, and a
                # charge is counted all the same.
                await meter.charge(used)

        return StreamingResponse(reply(), media_type="text/plain")

    # --8<-- [end:stream]
    return app


# --8<-- [start:limiter]
limiter = Limiter(algorithm=TokenBucket())
# --8<-- [end:limiter]
app = create_app(limiter)
