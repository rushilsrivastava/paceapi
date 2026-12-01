"""The package's import surface and packaging metadata."""

import importlib.metadata
import importlib.resources

import paceapi


def test_version_matches_installed_metadata() -> None:
    assert paceapi.__version__ == importlib.metadata.version("paceapi")


def test_public_api_is_exactly_what_all_declares() -> None:
    assert set(paceapi.__all__) == {
        "DAY",
        "HOUR",
        "MINUTE",
        "SECOND",
        "ClientIP",
        "Decision",
        "FixedWindow",
        "InvalidRateError",
        "Limiter",
        "MemoryStore",
        "MissingKeyError",
        "PaceError",
        "Rate",
        "RateLimitExceeded",
        "RequestHeader",
        "SlidingWindow",
        "TokenBucket",
        "__version__",
        "client_ip",
        "combine",
        "first_of",
    }
    assert all(hasattr(paceapi, name) for name in paceapi.__all__)


def test_py_typed_marker_ships_with_the_package() -> None:
    assert importlib.resources.files("paceapi").joinpath("py.typed").is_file()
