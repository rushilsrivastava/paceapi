"""The package's import surface and packaging metadata."""

import importlib.metadata
import importlib.resources
import tomllib
from pathlib import Path

import paceapi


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
        "Decision",
        "FixedWindow",
        "InvalidRateError",
        "Limiter",
        "MemoryStore",
        "Meter",
        "MissingKeyError",
        "PaceError",
        "Rate",
        "RateLimitExceeded",
        "RequestHeader",
        "SlidingWindow",
        "StoreUnavailableError",
        "TokenBucket",
        "__version__",
        "authenticated_user",
        "client_ip",
        "combine",
        "first_of",
    }
    assert all(hasattr(paceapi, name) for name in paceapi.__all__)


def test_py_typed_marker_ships_with_the_package() -> None:
    assert importlib.resources.files("paceapi").joinpath("py.typed").is_file()


def test_the_redis_extra_and_the_tests_agree_on_the_oldest_redis_py() -> None:
    # CI proves the floor through the test group, so the extra must promise the same one.
    project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
    extra = project["project"]["optional-dependencies"]["redis"]
    tested = [line for line in project["dependency-groups"]["test"] if line.startswith("redis")]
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


def test_the_built_wheel_is_type_checked_with_every_extra_installed() -> None:
    # CI checks that the wheel's public API is completely typed, from an environment that
    # holds only what it installs. A module behind an extra names that extra's types in
    # its signatures, so without the extra the check finds them unknown.
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text())
    extras = sorted(project["project"]["optional-dependencies"])
    workflow = (root / ".github" / "workflows" / "ci.yml").read_text()
    assert f'uv pip install "paceapi[{",".join(extras)}] @ file://' in workflow
