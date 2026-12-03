"""Say that what a namespace's values mean has changed, so the old ones are not read."""

from fastapi import FastAPI

from paceapi import Cache

LOADS: list[int] = []  # each time a total was worked out, to show what the cache saves


def create_app(cache: Cache, *, in_cents: bool = True) -> FastAPI:
    app = FastAPI()

    if in_cents:
        # --8<-- [start:schema]
        # A total used to be kept in dollars and is now kept in cents. Both are whole
        # numbers, so nothing about a value kept last week says which it is. Raising
        # the number says so: what was kept under the old one is a miss from now on.
        orders = cache.namespace("order", ttl=86400, persistent=True, schema=2)
        # --8<-- [end:schema]
    else:
        orders = cache.namespace("order", ttl=86400, persistent=True)

    @app.get("/orders/{order_id}/total")
    async def total(order_id: int) -> int:
        async def work_out() -> int:
            LOADS.append(order_id)
            return 1999 if in_cents else 20

        return await orders.entity(order_id).get_or_set("total", work_out, type=int)

    return app


cache = Cache()
app = create_app(cache)
