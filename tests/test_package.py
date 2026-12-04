"""The package's import surface and packaging metadata."""

import importlib.metadata
import importlib.resources
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import paceapi
from paceapi.integrations import starlette


def test_version_matches_installed_metadata() -> None:
    assert paceapi.__version__ == importlib.metadata.version("paceapi")


def test_public_api_is_exactly_what_all_declares() -> None:
    assert set(paceapi.__all__) == {
        "DAY",
        "HOUR",
        "MINUTE",
        "SECOND",
        "Cache",
        "ClientIP",
        "ConcurrencyLimit",
        "ConcurrencyLimitExceeded",
        "Deadline",
        "DeadlineExceeded",
        "Decision",
        "FixedWindow",
        "IETFRateLimitHeaders",
        "InvalidRateError",
        "JSONSerializer",
        "Limiter",
        "LoadShedder",
        "MemoryStore",
        "Meter",
        "MissingKeyError",
        "Namespace",
        "Overloaded",
        "PaceError",
        "PickleSerializer",
        "Rate",
        "RateLimitExceeded",
        "RequestHeader",
        "SlidingWindow",
        "Slot",
        "StoreUnavailableError",
        "TieredStore",
        "TokenBucket",
        "XRateLimitHeaders",
        "__version__",
        "authenticated_user",
        "client_ip",
        "combine",
        "first_of",
    }
    assert all(hasattr(paceapi, name) for name in paceapi.__all__)


def test_plumbing_is_not_among_what_a_module_publishes() -> None:
    # What the library calls and nobody else is told to: importable, and not public.
    fastapi = importlib.import_module("paceapi.integrations.fastapi")
    concurrency = importlib.import_module("paceapi.traffic.concurrency")
    keys = importlib.import_module("paceapi.keys")
    assert sorted(fastapi.__all__) == ["too_many_requests"]
    assert sorted(concurrency.__all__) == ["ConcurrencyLimit", "Slot"]
    assert sorted(keys.__all__) == [
        "ClientIP",
        "ConnectionKey",
        "Key",
        "RequestHeader",
        "authenticated_user",
        "client_ip",
        "combine",
        "first_of",
    ]
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("paceapi.cache.decorators")
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("paceapi.flight")


def test_py_typed_marker_ships_with_the_package() -> None:
    assert importlib.resources.files("paceapi").joinpath("py.typed").is_file()


def test_the_redis_extra_and_the_tests_agree_on_the_oldest_redis_py() -> None:
    # CI proves the floor through the test group, so the extra must promise the same one.
    project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
    extra = project["project"]["optional-dependencies"]["redis"]
    tested = [line for line in project["dependency-groups"]["test"] if line.startswith("redis")]
    assert extra == tested
    assert len(extra) == 1


def test_the_mongodb_extra_and_the_tests_agree_on_the_oldest_pymongo() -> None:
    project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
    extra = project["project"]["optional-dependencies"]["mongodb"]
    tested = [line for line in project["dependency-groups"]["test"] if line.startswith("pymongo")]
    assert extra == tested
    assert len(extra) == 1


def test_the_memcached_extra_and_the_tests_agree_on_the_oldest_emcache() -> None:
    project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
    extra = project["project"]["optional-dependencies"]["memcached"]
    tested = [line for line in project["dependency-groups"]["test"] if line.startswith("emcache")]
    assert extra == tested
    assert len(extra) == 1


def test_the_otel_extra_and_the_tests_agree_on_the_oldest_opentelemetry() -> None:
    project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
    extra = project["project"]["optional-dependencies"]["otel"]
    tested = [
        line for line in project["dependency-groups"]["test"] if line.startswith("opentelemetry")
    ]
    api, sdk = tested
    assert extra == [api]
    # The API and the SDK are released together, and the tests need a matching pair.
    assert sdk == api.replace("opentelemetry-api", "opentelemetry-sdk")


def test_the_pydantic_extra_and_the_tests_agree_on_the_oldest_pydantic() -> None:
    project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
    extra = project["project"]["optional-dependencies"]["pydantic"]
    tested = [line for line in project["dependency-groups"]["test"] if line.startswith("pydantic")]
    floors, pythons = zip(*(line.split("; ") for line in tested), strict=True)
    # The oldest Python is tested with the floor the extra promises. Each later one
    # starts at the first release that has wheels for it, which cannot be older.
    assert [floors[0]] == extra
    assert list(floors) == sorted(floors, key=lambda floor: int(floor.split(".")[1]))
    assert pythons == (
        "python_version < '3.13'",
        "python_version == '3.13'",
        "python_version == '3.14'",
        "python_version >= '3.15'",
    )


def test_a_cache_without_declared_types_never_imports_pydantic() -> None:
    script = (
        "import asyncio, sys\n"
        "from paceapi import Cache\n"
        "async def main():\n"
        "    things = Cache(ttl=60).namespace('thing')\n"
        "    await things.set('it', [1, 2])\n"
        "    assert await things.get('it') == [1, 2]\n"
        "asyncio.run(main())\n"
        "print(sorted(name for name in sys.modules if name.startswith('pydantic')))\n"
    )
    done = subprocess.run(  # noqa: S603 - our own interpreter, running these few lines
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )
    assert done.stdout.strip() == "[]"


def test_the_built_wheel_is_type_checked_with_every_extra_installed() -> None:
    # CI checks that the wheel's public API is completely typed, from an environment that
    # holds only what it installs. A module behind an extra names that extra's types in
    # its signatures, so without the extra the check finds them unknown.
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text())
    extras = sorted(project["project"]["optional-dependencies"])
    workflow = (root / ".github" / "workflows" / "ci.yml").read_text()
    assert f'uv pip install "paceapi[{",".join(extras)}] @ file://' in workflow


def test_the_starlette_integration_exports_exactly_what_it_declares() -> None:
    assert sorted(starlette.__all__) == [
        "CoalescingMiddleware",
        "ConcurrencyLimitMiddleware",
        "DeadlineMiddleware",
        "LoadSheddingMiddleware",
        "RateLimitMiddleware",
        "ResponseCacheMiddleware",
    ]
    assert all(hasattr(starlette, name) for name in starlette.__all__)


def test_just_build_checks_a_built_package_as_ci_does() -> None:
    # CONTRIBUTING says `just check` runs what CI gates on. Of the package, CI checked
    # three things more: the type marker, what the sdist holds, and that the wheel imports.
    root = Path(__file__).resolve().parents[1]
    workflow = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    recipe = (root / "justfile").read_text(encoding="utf-8").partition("\nbuild:")[2]
    recipe = recipe.partition("\n\n")[0]
    held = re.search(r"grep -vE '([^']+)'", workflow)
    assert held is not None
    assert f"grep -vE '{held[1]}'" in recipe  # the same list of what an sdist may hold
    assert 'grep -qx "paceapi/py.typed"' in recipe
    assert "import paceapi" in recipe
