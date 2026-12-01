"""Limit the messages on a WebSocket, as well as the connections."""

import math
from typing import Annotated

from fastapi import Depends, FastAPI, WebSocket

from paceapi import Limiter, Meter


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:route]
    connections = limiter.limit("10/minute")
    messages = limiter.meter("3/minute", scope="chat messages")

    @app.websocket("/chat", dependencies=[Depends(connections)])
    async def chat(websocket: WebSocket, meter: Annotated[Meter, Depends(messages)]) -> None:
        await websocket.accept()
        async for text in websocket.iter_text():
            decision = await meter.take()
            if decision.allowed:
                await websocket.send_text(text.upper())
            else:
                wait = math.ceil(decision.retry_after)
                await websocket.send_text(f"Slow down: try again in {wait} seconds.")

    # --8<-- [end:route]
    return app


limiter = Limiter()
app = create_app(limiter)
