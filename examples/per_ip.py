"""Limit each caller by network address, behind a load balancer."""

from fastapi import Depends, FastAPI

from paceapi import ClientIP, Limiter

# --8<-- [start:key]
# List only your load balancer's addresses, never a whole private subnet: only
# connections from these are trusted to supply `X-Forwarded-For`.
caller = ClientIP(trusted_proxies=["10.0.0.5", "10.0.0.6"])
# --8<-- [end:key]


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:route]
    @app.get("/search", dependencies=[Depends(limiter.limit("5/minute", key=caller))])
    async def search(q: str = "") -> dict[str, str]:
        return {"query": q}

    # --8<-- [end:route]
    return app


limiter = Limiter()
app = create_app(limiter)
