"""What a MongoDB store takes for a database, and what it refuses when it is made."""

from urllib.parse import urlsplit

import pymongo
import pytest
from pymongo import AsyncMongoClient, ReadPreference, WriteConcern

from paceapi.stores.mongodb import MongoStore

NOWHERE = "mongodb://127.0.0.1:1"
"""An address nothing listens at. No client here ever connects."""

PRIVATE_URL = "mongodb://admin:hunter2@db.internal:27017/app"


class Lookalike:
    """What a database from another library looks like to a store: the same names."""

    write_concern = WriteConcern(w=1)
    read_preference = ReadPreference.PRIMARY

    def __getitem__(self, name: str) -> object:
        return object()


_INVALID: list[object] = [
    NOWHERE,
    NOWHERE.encode(),
    pymongo.MongoClient(NOWHERE, connect=False),
    pymongo.MongoClient(NOWHERE, connect=False)["app"],
    AsyncMongoClient(NOWHERE, connect=False),
    AsyncMongoClient(NOWHERE, connect=False)["app"]["things"],
    Lookalike(),
    object(),
    None,
]


@pytest.mark.parametrize("given", _INVALID)
def test_what_is_not_an_async_database_is_refused_when_the_store_is_made(given: object) -> None:
    with pytest.raises(TypeError, match=r"MongoStore takes a pymongo AsyncDatabase"):
        MongoStore(given)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - invalid type under test


def test_an_async_database_is_accepted() -> None:
    client: AsyncMongoClient[dict[str, object]] = AsyncMongoClient(NOWHERE, connect=False)
    assert isinstance(MongoStore(client["app"]), MongoStore)


def test_a_url_that_is_refused_is_not_repeated_with_its_password() -> None:
    with pytest.raises(TypeError) as refused:
        MongoStore(
            PRIVATE_URL  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - URL string under test
        )
    assert "hunter2" not in str(refused.value)
    assert "got a URL" in str(refused.value)


_NAMED: list[tuple[object, str]] = [
    (urlsplit(PRIVATE_URL), "SplitResult"),
    ([PRIVATE_URL], "list"),
    ({"url": PRIVATE_URL}, "dict"),
    (AsyncMongoClient(NOWHERE, connect=False, appname="hunter2"), "AsyncMongoClient"),
    (None, "None"),
]


@pytest.mark.parametrize(("given", "named"), _NAMED)
def test_what_is_refused_is_named_by_its_type_and_never_repeated(given: object, named: str) -> None:
    # A parsed URL, a settings object or a client can each carry a password in its repr.
    with pytest.raises(TypeError) as refused:
        MongoStore(given)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - invalid type under test
    assert "hunter2" not in str(refused.value)
    assert str(refused.value).endswith(f"got {named}.")


@pytest.mark.parametrize("token_ttl", [0, -1, float("inf"), float("nan")])
def test_a_tokens_life_is_more_than_nothing_and_not_for_ever(token_ttl: float) -> None:
    client: AsyncMongoClient[dict[str, object]] = AsyncMongoClient(NOWHERE, connect=False)
    with pytest.raises(ValueError, match="token_ttl must be more than zero and finite"):
        MongoStore(client["app"], token_ttl=token_ttl)


@pytest.mark.parametrize("token_ttl", ["3600", True, None])
def test_a_tokens_life_is_a_number(token_ttl: object) -> None:
    client: AsyncMongoClient[dict[str, object]] = AsyncMongoClient(NOWHERE, connect=False)
    with pytest.raises(TypeError, match="token_ttl must be a number of seconds"):
        MongoStore(
            client["app"],
            token_ttl=token_ttl,  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - invalid type under test
        )


@pytest.mark.parametrize("create_indexes", ["yes", 1, None])
def test_create_indexes_must_be_a_bool(create_indexes: object) -> None:
    client: AsyncMongoClient[dict[str, object]] = AsyncMongoClient(NOWHERE, connect=False)
    with pytest.raises(TypeError, match="create_indexes must be a bool"):
        MongoStore(
            client["app"],
            create_indexes=create_indexes,  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - invalid type under test
        )


def test_an_unacknowledged_write_concern_is_refused() -> None:
    client: AsyncMongoClient[dict[str, object]] = AsyncMongoClient(NOWHERE, connect=False)
    db = client.get_database("app", write_concern=WriteConcern(w=0))
    with pytest.raises(ValueError, match="acknowledged write concern"):
        MongoStore(db)


@pytest.mark.parametrize(
    "preference",
    [
        ReadPreference.SECONDARY,
        ReadPreference.SECONDARY_PREFERRED,
        ReadPreference.PRIMARY_PREFERRED,
        ReadPreference.NEAREST,
    ],
)
def test_a_non_primary_read_preference_is_refused(preference: object) -> None:
    client: AsyncMongoClient[dict[str, object]] = AsyncMongoClient(NOWHERE, connect=False)
    db = client.get_database("app", read_preference=preference)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type] - parametrized read preference
    with pytest.raises(ValueError, match=r"ReadPreference\.PRIMARY"):
        MongoStore(db)
