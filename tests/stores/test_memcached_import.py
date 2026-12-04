"""paceapi works without emcache, and says so plainly when the Memcached store is asked for."""

import importlib
import importlib.abc
import subprocess
import sys
from collections.abc import Sequence
from importlib.machinery import ModuleSpec
from types import ModuleType

import pytest


class Refusing(importlib.abc.MetaPathFinder):
    """Makes `import emcache` fail the way it does when a module cannot be found."""

    def __init__(self, missing: str) -> None:
        self._missing = missing

    def find_spec(
        self, fullname: str, path: Sequence[str] | None, target: ModuleType | None = None
    ) -> ModuleSpec | None:
        if fullname == "emcache":
            msg = f"No module named {self._missing!r}"
            raise ModuleNotFoundError(msg, name=self._missing)
        return None


def without(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    """Import the Memcached store afresh, with `import emcache` failing for want of `missing`."""
    for name in list(sys.modules):
        if name == "paceapi.stores.memcached" or name.split(".")[0] == "emcache":
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(sys, "meta_path", [Refusing(missing), *sys.meta_path])
    importlib.import_module("paceapi.stores.memcached")


def test_importing_paceapi_does_not_import_emcache() -> None:
    code = "import paceapi, sys; print(sorted({'emcache'} & set(sys.modules)))"
    done = subprocess.run(  # noqa: S603 - our own interpreter, running our own one-liner
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert done.stdout.strip() == "[]"


def test_the_memcached_store_says_how_to_install_what_it_needs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ImportError, match=r"pip install 'paceapi\[memcached\]'"):
        without(monkeypatch, "emcache")


def test_an_emcache_missing_one_of_its_own_dependencies_says_which(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ModuleNotFoundError, match="cyemcache"):
        without(monkeypatch, "cyemcache")
