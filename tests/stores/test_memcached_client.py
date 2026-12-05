"""What a Memcached store takes for a client, and what it refuses when it is made."""

from typing import cast
from urllib.parse import urlsplit

import emcache
import pytest

from paceapi.stores.memcached import MemcachedStore


class FromAnotherLibrary:
    """A client with the seven names a store calls, none of them async: pymemcache's shape."""

    def get(self, key: bytes) -> object:
        return None

    def gets(self, key: bytes) -> object:
        return None

    def gets_many(self, keys: object) -> dict[bytes, object]:
        return {}

    def set(self, key: bytes, value: bytes, expire: int = 0) -> bool:
        return True

    def add(self, key: bytes, value: bytes, expire: int = 0) -> bool:
        return True

    def cas(self, key: bytes, value: bytes, cas: int, expire: int = 0) -> bool:
        return True

    def delete(self, key: bytes) -> bool:
        return True


_INVALID: list[object] = [
    "memcached://127.0.0.1:11211",
    b"127.0.0.1:11211",
    [emcache.MemcachedHostAddress("127.0.0.1", 11211)],
    FromAnotherLibrary(),
    object(),
    None,
]


@emcache.Client.register
class DummyClient:
    """Minimal shape of an emcache.Client for offline construction checks.

    Registered as one, which is how a client class that does not inherit from
    `emcache.Client` says that it is one.
    """

    async def get(self, key: bytes) -> object:
        return None

    async def gets(self, key: bytes) -> object:
        return None

    async def gets_many(self, keys: object) -> dict[bytes, object]:
        return {}

    async def set(self, key: bytes, value: bytes, *, exptime: int = 0) -> None: ...

    async def add(self, key: bytes, value: bytes, *, exptime: int = 0) -> None: ...

    async def cas(self, key: bytes, value: bytes, cas: int, *, exptime: int = 0) -> None: ...

    async def delete(self, key: bytes) -> None: ...


@pytest.mark.parametrize("given", _INVALID)
def test_what_is_not_an_emcache_client_is_refused_when_the_store_is_made(given: object) -> None:
    with pytest.raises(TypeError, match=r"MemcachedStore takes an emcache\.Client"):
        MemcachedStore(given)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - invalid type under test


def test_a_url_that_is_refused_is_not_repeated_with_its_password() -> None:
    with pytest.raises(TypeError) as refused:
        MemcachedStore(
            "memcached://user:hunter2@cache.internal:11211"  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - URL string under test
        )
    assert "hunter2" not in str(refused.value)
    assert "got a URL" in str(refused.value)


@pytest.mark.parametrize(
    ("given", "named"),
    [
        (urlsplit("memcached://user:hunter2@cache.internal:11211"), "SplitResult"),
        (["memcached://user:hunter2@cache.internal:11211"], "list"),
        (FromAnotherLibrary(), "FromAnotherLibrary"),
        (None, "None"),
    ],
)
def test_what_is_refused_is_named_by_its_type_and_never_repeated(given: object, named: str) -> None:
    # A parsed URL or a settings object can carry a password in its repr.
    with pytest.raises(TypeError) as refused:
        MemcachedStore(given)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - invalid type under test
    assert "hunter2" not in str(refused.value)
    assert str(refused.value).endswith(f"got {named}.")


def test_a_valid_client_is_accepted() -> None:
    store = MemcachedStore(cast("emcache.Client", DummyClient()))
    assert isinstance(store, MemcachedStore)


@pytest.mark.parametrize("token_ttl", [0, -1, float("inf"), float("nan")])
def test_a_tokens_life_is_more_than_nothing_and_not_for_ever(token_ttl: float) -> None:
    with pytest.raises(ValueError, match="token_ttl must be more than zero and finite"):
        MemcachedStore(cast("emcache.Client", DummyClient()), token_ttl=token_ttl)


@pytest.mark.parametrize("token_ttl", ["3600", True, None])
def test_a_tokens_life_is_a_number(token_ttl: object) -> None:
    with pytest.raises(TypeError, match="token_ttl must be a number of seconds"):
        MemcachedStore(
            cast("emcache.Client", DummyClient()),
            token_ttl=token_ttl,  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - invalid type under test
        )
