"""paceapi works without redis-py, and says so plainly when the Redis store is asked for."""

import importlib
import importlib.abc
import subprocess
import sys
from collections.abc import Sequence
from importlib.machinery import ModuleSpec
from types import ModuleType

import pytest


class Refusing(importlib.abc.MetaPathFinder):
    """Makes `import redis` fail the way it does when a module cannot be found."""

    def __init__(self, missing: str) -> None:
        self._missing = missing

    def find_spec(
        self, fullname: str, path: Sequence[str] | None, target: ModuleType | None = None
    ) -> ModuleSpec | None:
        if fullname == "redis":
            msg = f"No module named {self._missing!r}"
            raise ModuleNotFoundError(msg, name=self._missing)
        return None


def without(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    """Import the Redis store afresh, with `import redis` failing for want of `missing`."""
    for name in list(sys.modules):
        if name == "paceapi.stores.redis" or name.split(".")[0] == "redis":
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(sys, "meta_path", [Refusing(missing), *sys.meta_path])
    importlib.import_module("paceapi.stores.redis")


def test_importing_paceapi_imports_neither_redis_nor_fastapi() -> None:
    code = "import paceapi, sys; print(sorted({'redis', 'fastapi'} & set(sys.modules)))"
    done = subprocess.run(  # noqa: S603 - our own interpreter, running our own one-liner
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert done.stdout.strip() == "[]"


def test_the_redis_store_says_how_to_install_what_it_needs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ImportError, match=r"pip install 'paceapi\[redis\]'"):
        without(monkeypatch, "redis")


def test_a_redis_py_older_than_eight_is_refused_and_told_how_to_upgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Versions 5.3 to 7 open connections one at a time. A burst on a cold pool then waits
    # long enough to be taken for an outage, and is let through.
    import redis  # noqa: PLC0415 - only this test needs it

    monkeypatch.delitem(sys.modules, "paceapi.stores.redis", raising=False)
    monkeypatch.setattr(redis, "__version__", "7.4.1")
    with pytest.raises(ImportError, match=r"redis-py 8 or newer.*7\.4\.1.*pip install -U"):
        importlib.import_module("paceapi.stores.redis")


def test_a_redis_py_missing_one_of_its_own_dependencies_says_which(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ModuleNotFoundError, match="hiredis"):
        without(monkeypatch, "hiredis")
