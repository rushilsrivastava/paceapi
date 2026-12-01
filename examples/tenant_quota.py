"""Give each tenant one allowance that all of its requests draw on."""

from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException

from paceapi import Limiter


async def tenant_key(x_tenant: Annotated[str | None, Header()] = None) -> str:
    # A stand-in for however you work out which tenant a request belongs to.
    if not x_tenant:
        raise HTTPException(400, "Which tenant?")
    return f"tenant:{x_tenant}"


def create_app(limiter: Limiter) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:quota]
    # Without a scope, each route would keep its own count. The scope makes
    # every route this is attached to draw on one allowance per tenant.
    quota = limiter.limit("4/minute", key=tenant_key, scope="tenant-quota")

    @app.get("/invoices", dependencies=[Depends(quota)])
    async def invoices() -> dict[str, list[str]]:
        return {"invoices": []}

    @app.get("/customers", dependencies=[Depends(quota)])
    async def customers() -> dict[str, list[str]]:
        return {"customers": []}

    # --8<-- [end:quota]
    return app


limiter = Limiter()
app = create_app(limiter)
