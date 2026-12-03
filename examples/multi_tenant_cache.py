"""Multi-tenant SaaS caching with typed models, stale-while-revalidate, and scoped invalidation."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from pydantic import BaseModel

from paceapi import Cache


class TenantSettings(BaseModel):
    timezone: str = "UTC"
    locale: str = "en-US"


class DashboardSummary(BaseModel):
    tenant_id: str
    period: str
    active_users: int
    version: int


class SaaSStore:
    """In-memory stand-in for a multi-tenant database."""

    def __init__(self) -> None:
        self.settings: dict[str, TenantSettings] = {
            "acme": TenantSettings(timezone="America/Los_Angeles"),
            "globex": TenantSettings(timezone="Europe/London"),
        }
        self.plans: dict[str, dict[str, object]] = {
            "pro": {"seats": 25, "retention_days": 90},
            "enterprise": {"seats": 500, "retention_days": 365},
        }
        self.dashboard_versions: dict[str, int] = {"acme": 0, "globex": 0}
        self.queries: list[tuple[str, str]] = []

    async def get_settings(self, tenant_id: str) -> TenantSettings:
        self.queries.append(("settings", tenant_id))
        return self.settings.get(tenant_id, TenantSettings())

    async def save_settings(self, tenant_id: str, settings: TenantSettings) -> TenantSettings:
        self.settings[tenant_id] = settings
        return settings

    async def compute_dashboard(self, tenant_id: str, period: str) -> DashboardSummary:
        self.queries.append(("dashboard", f"{tenant_id}:{period}"))
        self.dashboard_versions[tenant_id] = self.dashboard_versions.get(tenant_id, 0) + 1
        return DashboardSummary(
            tenant_id=tenant_id,
            period=period,
            active_users=42,
            version=self.dashboard_versions[tenant_id],
        )

    async def get_plan(self, plan_id: str) -> dict[str, object]:
        self.queries.append(("plan", plan_id))
        return dict(self.plans[plan_id])


def create_app(cache: Cache, db: SaaSStore) -> FastAPI:
    # --8<-- [start:lifespan]
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        yield
        await cache.drain()

    app = FastAPI(lifespan=lifespan)
    # --8<-- [end:lifespan]

    # --8<-- [start:namespaces]
    # Release-isolated tenant data: rolling deploys never mix incompatible formats.
    tenants = cache.namespace("tenant", ttl=300)
    # Persistent reference data: survives deploys without a cold start.
    plans = cache.namespace("plan", ttl=3600, persistent=True)
    # --8<-- [end:namespaces]

    # --8<-- [start:cached]
    @tenants.cached("settings", entity="tenant_id", key=("tenant_id",))
    async def load_settings(tenant_id: str) -> TenantSettings:
        return await db.get_settings(tenant_id)

    @tenants.cached(
        "dashboard",
        entity="tenant_id",
        key=("tenant_id", "period"),
        ttl=60,
        stale=300,
        refresh_after=45,
        lock=True,
    )
    async def load_dashboard(tenant_id: str, period: str) -> DashboardSummary:
        return await db.compute_dashboard(tenant_id, period)

    @plans.cached("details", key=("plan_id",))
    async def load_plan(plan_id: str) -> dict[str, object]:
        return await db.get_plan(plan_id)

    # --8<-- [end:cached]

    # --8<-- [start:routes]
    @app.get("/tenants/{tenant_id}/settings")
    async def get_settings(tenant_id: str) -> TenantSettings:
        return await load_settings(tenant_id)

    @app.put("/tenants/{tenant_id}/settings")
    @tenants.invalidates("settings", entity="tenant_id")
    async def update_settings(tenant_id: str, body: TenantSettings) -> TenantSettings:
        return await db.save_settings(tenant_id, body)

    @app.get("/tenants/{tenant_id}/dashboard")
    async def get_dashboard(tenant_id: str, period: str = "7d") -> DashboardSummary:
        return await load_dashboard(tenant_id, period)

    @app.post("/tenants/{tenant_id}/reset")
    async def reset_tenant(tenant_id: str) -> dict[str, str]:
        # One constant-time write invalidates both settings and dashboards for this tenant.
        await tenants.entity(tenant_id).invalidate()
        return {"reset": tenant_id}

    @app.get("/plans/{plan_id}")
    async def get_plan(plan_id: str) -> dict[str, object]:
        return await load_plan(plan_id)

    # --8<-- [end:routes]
    return app


cache = Cache(release="v1")
app = create_app(cache, SaaSStore())
