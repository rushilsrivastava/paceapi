"""Keep what anyone may read in front of the app, and what is someone's own on its route."""

from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException

from paceapi import Cache
from paceapi.integrations.starlette import ResponseCacheMiddleware


class Catalogue:
    """A stand-in for your database, which notes each time it is read."""

    def __init__(self) -> None:
        self.products = {1: "tea", 2: "cups"}
        self.baskets = {"ada": ["tea"]}
        self.reads: list[str] = []

    async def product(self, product_id: int) -> str | None:
        self.reads.append(f"product {product_id}")
        return self.products.get(product_id)

    async def basket(self, user: str) -> list[str]:
        self.reads.append(f"basket of {user}")
        return self.baskets.get(user, [])

    async def rename(self, product_id: int, name: str) -> None:
        self.products[product_id] = name


def current_user(authorization: Annotated[str | None, Header()] = None) -> str:
    """A stand-in for your authentication: `Authorization: Bearer <name>`."""
    scheme, _, name = (authorization or "").partition(" ")
    if scheme != "Bearer" or not name:
        raise HTTPException(401, "Not signed in")
    return name


def create_app(cache: Cache, db: Catalogue) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:middleware]
    pages = cache.namespace("pages", ttl=60)
    baskets = cache.namespace("basket", ttl=60)

    # In front of the whole app: what is the same for everyone is answered from here
    # for a minute without the app being reached. A request that says who it is from,
    # with an Authorization header or a cookie, is passed on and nothing is kept for it.
    app.add_middleware(ResponseCacheMiddleware, namespace=pages, resource="public", client_ttl=30)

    @app.get("/products/{product_id}")
    async def product(product_id: int) -> dict[str, object]:
        name = await db.product(product_id)
        if name is None:
            raise HTTPException(404, "No such product")
        return {"id": product_id, "name": name}

    # What is someone's own is kept on its route, which runs once they are known.
    @app.get("/basket")
    @baskets.response("basket", entity="user")
    async def basket(user: Annotated[str, Depends(current_user)]) -> list[str]:
        return await db.basket(user)

    @app.put("/products/{product_id}")
    async def rename(product_id: int, name: str) -> dict[str, object]:
        await db.rename(product_id, name)
        await pages.invalidate("public")  # every page kept in front is out of date now
        return {"id": product_id, "name": name}

    # --8<-- [end:middleware]
    return app


# The headers callers sign in with, so the basket is cached per caller.
cache = Cache(credentials=["Authorization", "Cookie"])
app = create_app(cache, Catalogue())
