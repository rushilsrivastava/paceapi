"""paceapi works without pymongo, and says so plainly when the MongoDB store is asked for."""

import importlib
import importlib.abc
import subprocess
import sys
from collections.abc import Sequence
from importlib.machinery import ModuleSpec
from types import ModuleType

import pytest


class Refusing(importlib.abc.MetaPathFinder):
    """Makes `import pymongo` fail the way it does when a module cannot be found."""

    def __init__(self, missing: str) -> None:
        self._missing = missing

    def find_spec(
        self, fullname: str, path: Sequence[str] | None, target: ModuleType | None = None
    ) -> ModuleSpec | None:
        if fullname == "pymongo":
            msg = f"No module named {self._missing!r}"
            raise ModuleNotFoundError(msg, name=self._missing)
        return None


def without(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    """Import the MongoDB store afresh, with `import pymongo` failing for want of `missing`."""
    for name in list(sys.modules):
        if name == "paceapi.stores.mongodb" or name.split(".")[0] in {"pymongo", "bson"}:
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(sys, "meta_path", [Refusing(missing), *sys.meta_path])
    importlib.import_module("paceapi.stores.mongodb")


def test_importing_paceapi_does_not_import_pymongo() -> None:
    code = "import paceapi, sys; print(sorted({'pymongo', 'bson'} & set(sys.modules)))"
    done = subprocess.run(  # noqa: S603 - our own interpreter, running our own one-liner
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert done.stdout.strip() == "[]"


def test_the_mongo_store_says_how_to_install_what_it_needs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ImportError, match=r"pip install 'paceapi\[mongodb\]'"):
        without(monkeypatch, "pymongo")


class _NoAsyncSubmodule(importlib.abc.MetaPathFinder):
    """Simulates PyMongo < 4.9 where `pymongo.asynchronous` does not exist."""

    def find_spec(
        self, fullname: str, path: Sequence[str] | None, target: ModuleType | None = None
    ) -> ModuleSpec | None:
        if fullname == "pymongo.asynchronous" or fullname.startswith("pymongo.asynchronous."):
            msg = "No module named 'pymongo.asynchronous'"
            raise ModuleNotFoundError(msg, name="pymongo.asynchronous")
        return None


def test_a_pymongo_older_than_4_13_is_refused_and_told_how_to_upgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pymongo  # noqa: PLC0415 - only this test needs it

    monkeypatch.delitem(sys.modules, "paceapi.stores.mongodb", raising=False)
    monkeypatch.setattr(pymongo, "version_tuple", (4, 12, 0))
    monkeypatch.setattr(pymongo, "__version__", "4.12.0")
    with pytest.raises(ImportError, match=r"pymongo 4\.13 or newer.*4\.12\.0.*pip install -U"):
        importlib.import_module("paceapi.stores.mongodb")


def test_a_pymongo_without_async_submodules_still_gets_the_upgrade_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pymongo  # noqa: PLC0415 - only this test needs it

    for name in list(sys.modules):
        if name == "paceapi.stores.mongodb" or name.startswith("pymongo.asynchronous"):
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(pymongo, "version_tuple", (4, 8, 0))
    monkeypatch.setattr(pymongo, "__version__", "4.8.0")
    monkeypatch.setattr(sys, "meta_path", [_NoAsyncSubmodule(), *sys.meta_path])
    with pytest.raises(ImportError, match=r"pymongo 4\.13 or newer.*4\.8\.0.*pip install -U"):
        importlib.import_module("paceapi.stores.mongodb")


def test_a_pymongo_missing_one_of_its_own_dependencies_says_which(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ModuleNotFoundError, match="dnspython"):
        without(monkeypatch, "dnspython")
