"""What a Redis store takes for a client, and what it refuses when it is made."""

import pytest
import redis
from redis.asyncio import Redis, RedisCluster

from paceapi.stores.redis import RedisStore

NOWHERE = "redis://127.0.0.1:1"
"""An address nothing listens at. No client here ever connects."""


@pytest.mark.parametrize(
    "given",
    [
        NOWHERE,  # what slowapi's `storage_uri=` takes
        NOWHERE.encode(),
        redis.Redis.from_url(NOWHERE),  # pyright: ignore[reportUnknownMemberType] - not async
        # Made without connecting: a cluster client asks its nodes who they are when it is made.
        object.__new__(redis.RedisCluster),
        None,
    ],
)
def test_what_is_not_an_asyncio_client_is_refused_when_the_store_is_made(given: object) -> None:
    # Taken, every call to it fails. A limiter reads that as its store being down and
    # lets every request through: a limit switched off for good, with a line in a log.
    with pytest.raises(TypeError, match=r"RedisStore takes an asyncio client.*redis\.asyncio"):
        RedisStore(given)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def test_an_asyncio_client_is_taken_whichever_kind_it_is() -> None:
    one = Redis.from_url(NOWHERE)  # pyright: ignore[reportUnknownMemberType]
    for client in (one, RedisCluster.from_url(NOWHERE)):
        assert isinstance(RedisStore(client), RedisStore)


def test_a_url_that_is_refused_is_not_repeated_with_its_password() -> None:
    # The refusal ends up in a traceback when the app starts, and in whatever keeps logs.
    with pytest.raises(TypeError) as refused:
        RedisStore("redis://:hunter2@cache.internal:6379/0")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    assert "hunter2" not in str(refused.value)
    assert "got a URL" in str(refused.value)
