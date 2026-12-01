"""Charge each caller for the tokens a reply used, which is only known afterwards."""

from typing import Annotated

from fastapi import Depends, FastAPI
from pydantic import BaseModel

from paceapi import Limiter, Meter, RequestHeader


class Prompt(BaseModel):
    prompt: str


class Reply(BaseModel):
    text: str
    tokens: int


async def ask_the_model(prompt: str) -> Reply:
    # A stand-in for a real model, which says how many tokens a reply used.
    return Reply(text=prompt.upper(), tokens=400)


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:route]
    budget = limiter.meter("1000/day", key=RequestHeader("X-Api-Key"))

    @app.post("/chat")
    async def chat(prompt: Prompt, meter: Annotated[Meter, Depends(budget)]) -> Reply:
        # A caller with anything left of the day's budget gets this far.
        reply = await ask_the_model(prompt.prompt)
        # What the reply cost is known only now, and is counted whatever is left.
        await meter.charge(reply.tokens)
        return reply

    # --8<-- [end:route]
    return app


limiter = Limiter()
app = create_app(limiter)
