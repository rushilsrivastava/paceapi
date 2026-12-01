"""The example apps under examples/, driven as a caller would.

The documentation shows these files as they are, so these tests are what
keep the documentation true.
"""

import importlib.util
from pathlib import Path
from types import ModuleType

from fastapi import FastAPI
from fastapi.testclient import TestClient

from paceapi import FixedWindow, Limiter
from paceapi.testing import FrozenClock

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def load(name: str) -> ModuleType:
    """Load examples/<name>.py by path, so nothing depends on how tests are run."""
    spec = importlib.util.spec_from_file_location(f"example_{name}", EXAMPLES / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build(name: str) -> tuple[FastAPI, Limiter]:
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow())
    app = load(name).create_app(limiter)
    assert isinstance(app, FastAPI)
    return app, limiter


def codes(
    client: TestClient, path: str, count: int, headers: dict[str, str] | None = None
) -> list[int]:
    return [client.get(path, headers=headers).status_code for _ in range(count)]


def test_every_example_also_builds_an_app_of_its_own() -> None:
    names = sorted(path.stem for path in EXAMPLES.glob("*.py"))
    assert names == ["anonymous_or_user", "per_ip", "per_user", "plan_tiers", "tenant_quota"]
    for name in names:
        module = load(name)
        assert isinstance(module.app, FastAPI)
        assert isinstance(module.limiter, Limiter)


def test_per_ip_counts_each_forwarded_caller_and_ignores_forged_headers() -> None:
    app, _ = build("per_ip")
    with TestClient(app, client=("10.0.0.5", 50000)) as proxy:
        one = {"x-forwarded-for": "198.51.100.9"}
        other = {"x-forwarded-for": "198.51.100.10"}
        assert codes(proxy, "/search", 6, one) == [200] * 5 + [429]
        assert codes(proxy, "/search", 1, other) == [200]
    with TestClient(app, client=("203.0.113.7", 50000)) as direct:
        forged = [{"x-forwarded-for": f"1.1.1.{n}"} for n in range(6)]
        assert [direct.get("/search", headers=h).status_code for h in forged] == [200] * 5 + [429]


def test_per_user_limits_each_user_and_counts_nothing_for_strangers() -> None:
    app, _ = build("per_user")
    with TestClient(app) as client:
        alice = {"authorization": "Bearer user-1"}
        bob = {"authorization": "Bearer user-2"}
        assert codes(client, "/me/reports", 4, alice) == [200, 200, 200, 429]
        assert codes(client, "/me/reports", 1, bob) == [200]
        assert codes(client, "/me/reports", 2) == [401, 401]


def test_per_user_answers_a_denial_in_its_own_words() -> None:
    app, _ = build("per_user")
    with TestClient(app) as client:
        alice = {"authorization": "Bearer user-1"}
        codes(client, "/me/reports", 3, alice)
        denied = client.get("/me/reports", headers=alice)
    assert denied.status_code == 429
    assert denied.json() == {"error": "slow_down", "retry_after_seconds": 60}
    assert denied.headers["retry-after"] == "60"


def test_plan_tiers_gives_each_plan_its_own_rate() -> None:
    app, _ = build("plan_tiers")
    with TestClient(app) as client:
        assert codes(client, "/v1/data", 3, {"x-api-key": "free-key"}) == [200, 200, 429]
        assert codes(client, "/v1/data", 21, {"x-api-key": "pro-key"}) == [200] * 20 + [429]
        assert codes(client, "/v1/data", 1, {"x-api-key": "made-up"}) == [401]
        assert codes(client, "/v1/data", 1) == [401]


def test_anonymous_or_user_covers_both_kinds_of_caller() -> None:
    app, _ = build("anonymous_or_user")
    with TestClient(app, client=("203.0.113.7", 50000)) as client:
        signed_in = {"authorization": "Bearer user-1"}
        assert codes(client, "/feed", 3) == [200, 200, 429]  # anonymous: 2 a minute
        assert codes(client, "/feed", 11, signed_in) == [200] * 10 + [429]  # signed in: 10


def test_tenant_quota_is_one_allowance_across_routes() -> None:
    app, _ = build("tenant_quota")
    with TestClient(app) as client:
        acme, globex = {"x-tenant": "acme"}, {"x-tenant": "globex"}
        assert codes(client, "/invoices", 2, acme) == [200, 200]
        assert codes(client, "/customers", 3, acme) == [200, 200, 429]  # the same four
        assert codes(client, "/invoices", 1, acme) == [429]
        assert codes(client, "/invoices", 1, globex) == [200]
