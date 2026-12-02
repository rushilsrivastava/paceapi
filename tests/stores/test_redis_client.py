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
        redis.Redis.from_url(NOWHERE),  # pyright: ignore[reportUnknownMemberType] - not async
        None,
    ],
)
def test_what_is_not_an_asyncio_client_is_refused_when_the_store_is_made(given: object) -> None:
    # Taken, every call to it fails. A limiter reads that as its store being down and
    # lets every request through: a limit switched off for good, with a line in a log.
    with pytest.raises(TypeError, match=r"RedisStore takes an asyncio client.*redis\.asyncio"):
        RedisStore(given)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]


def test_an_asyncio_client_is_taken_whichever_kind_it_is() -> None:
    one = Redis.from_url(NOWHERE)  # pyright: ignore[reportUnknownMemberType]
    for client in (one, RedisCluster.from_url(NOWHERE)):
        assert isinstance(RedisStore(client), RedisStore)
