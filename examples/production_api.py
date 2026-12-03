"""Production FastAPI stack combining rate limiting, caching, and traffic management."""

import asyncio
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel
from starlette.requests import HTTPConnection

from paceapi import Cache, ConcurrencyLimit, Deadline, Limiter, LoadShedder
from paceapi.integrations.starlette import (
    CoalescingMiddleware,
    ConcurrencyLimitMiddleware,
    DeadlineMiddleware,
    LoadSheddingMiddleware,
    RateLimitMiddleware,
    ResponseCacheMiddleware,
)

TOKENS = {"paid-ada": ("ada", "paid"), "free-bob": ("bob", "free")}


class Project(BaseModel):
    id: str
    name: str


class Store:
    """In-memory stand-in for an application database."""

    def __init__(self, *, ready: bool = True) -> None:
        self.catalog: list[dict[str, object]] = [
            {"id": "tea", "price_cents": 800},
            {"id": "cup", "price_cents": 1500},
        ]
        self.projects: dict[str, list[Project]] = {
            "ada": [Project(id="p1", name="Core API")],
            "bob": [Project(id="p2", name="Starter")],
        }
        self.catalog_reads = 0
        self.project_reads: list[str] = []
        self.export_started = asyncio.Event()
        self.export_release = asyncio.Event()
        if ready:
            self.export_release.set()

    async def list_catalog(self) -> list[dict[str, object]]:
        self.catalog_reads += 1
        await asyncio.sleep(0)
        return list(self.catalog)

    async def list_projects(self, user_id: str) -> list[Project]:
        self.project_reads.append(user_id)
        return list(self.projects.get(user_id, []))

    async def add_project(self, user_id: str, project: Project) -> Project:
        self.projects.setdefault(user_id, []).append(project)
        return project

    async def run_export(self, user_id: str) -> dict[str, object]:
        self.export_started.set()
        await self.export_release.wait()
        return {"user": user_id, "count": len(self.projects.get(user_id, []))}


# --8<-- [start:auth]
def priority(conn: HTTPConnection) -> str | None:
    """Classify requests for load shedding before routing or auth dependencies run."""
    if conn.url.path == "/healthz":
        return None
    token = conn.headers.get("authorization", "").removeprefix("Bearer ")
    account = TOKENS.get(token)
    return account[1] if account is not None else "anonymous"


async def current_user(authorization: Annotated[str | None, Header()] = None) -> str:
    token = (authorization or "").removeprefix("Bearer ")
    account = TOKENS.get(token)
    if account is None:
        raise HTTPException(401, "Invalid or missing bearer token")
    return account[0]


async def user_key(user: Annotated[str, Depends(current_user)]) -> str:
    return f"user:{user}"


# --8<-- [end:auth]


def create_app(  # noqa: PLR0913 - dependency-injected primitives for deterministic testing
    *,
    limiter: Limiter,
    cache: Cache,
    shedder: LoadShedder,
    app_deadline: Deadline,
    app_concurrency: ConcurrencyLimit,
    export_concurrency: ConcurrencyLimit,
    export_deadline: Deadline,
    db: Store,
    global_rate: str = "100/minute",
    user_rate: str = "20/minute",
) -> FastAPI:
    app = FastAPI()

    # --8<-- [start:middleware]
    public = cache.namespace("public", ttl=60)
    users = cache.namespace("user", ttl=300)

    # Middleware runs bottom-to-top on inbound requests:
    # LoadShedding -> Deadline -> RateLimit -> Coalescing -> ResponseCache -> Concurrency -> App
    app.add_middleware(ConcurrencyLimitMiddleware, limit=app_concurrency)
    app.add_middleware(
        ResponseCacheMiddleware,
        namespace=public,
        resource="catalog",
        client_ttl=15,
    )
    app.add_middleware(CoalescingMiddleware)
    app.add_middleware(RateLimitMiddleware, limiter=limiter, rates=global_rate, scope="global")
    app.add_middleware(DeadlineMiddleware, deadline=app_deadline)
    app.add_middleware(LoadSheddingMiddleware, shedder=shedder, priority=priority)
    # --8<-- [end:middleware]

    # --8<-- [start:routes]
    @users.cached("projects", entity="user_id", key=("user_id",))
    async def load_projects(user_id: str) -> list[Project]:
        return await db.list_projects(user_id)

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/catalog")
    async def catalog() -> list[dict[str, object]]:
        return await db.list_catalog()

    @app.get(
        "/me/projects",
        dependencies=[Depends(limiter.limit(user_rate, key=user_key))],
    )
    async def get_projects(user: Annotated[str, Depends(current_user)]) -> list[Project]:
        return await load_projects(user)

    @app.post(
        "/me/projects",
        dependencies=[Depends(limiter.limit(user_rate, key=user_key))],
    )
    @users.invalidates("projects", entity="user")
    async def create_project(
        project: Project,
        user: Annotated[str, Depends(current_user)],
    ) -> Project:
        return await db.add_project(user, project)

    @app.post(
        "/me/export",
        dependencies=[Depends(limiter.limit(user_rate, key=user_key))],
    )
    @export_concurrency.held(key="user")
    @export_deadline.enforced()
    async def export_data(user: Annotated[str, Depends(current_user)]) -> dict[str, object]:
        return await db.run_export(user)

    # --8<-- [end:routes]
    return app


# --8<-- [start:primitives]
limiter = Limiter()
cache = Cache(ttl=300)
shedder = LoadShedder({"anonymous": 0.5, "free": 0.8}, max_in_flight=200, max_lag=0.25)
app_deadline = Deadline(30)
app_concurrency = ConcurrencyLimit(100, wait=0.5)
export_concurrency = ConcurrencyLimit(2, retry_after=5)
export_deadline = Deadline(10)
# --8<-- [end:primitives]

app = create_app(
    limiter=limiter,
    cache=cache,
    shedder=shedder,
    app_deadline=app_deadline,
    app_concurrency=app_concurrency,
    export_concurrency=export_concurrency,
    export_deadline=export_deadline,
    db=Store(),
)
