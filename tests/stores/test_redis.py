"""The Redis store, against real servers."""

import pytest
from redis.asyncio import Redis, RedisCluster
from redis.exceptions import RedisClusterException

pytestmark = pytest.mark.anyio


async def test_each_server_answers(redis_client: Redis, prefix: str) -> None:
    assert await redis_client.eval("return ARGV[1]", 0, prefix) == prefix.encode()


async def test_the_cluster_enforces_one_slot_per_command(
    cluster_client: RedisCluster, prefix: str
) -> None:
    # Keys in different slots cannot be used by one script. That is the rule the
    # limiter's bucket keys have to live with, and the reason for their hash tag.
    script = "return #KEYS"
    apart = [f"{prefix}:a", f"{prefix}:b", f"{prefix}:c", f"{prefix}:d"]
    together = [f"{{{prefix}}}:a", f"{{{prefix}}}:b", f"{{{prefix}}}:c", f"{{{prefix}}}:d"]
    with pytest.raises(RedisClusterException, match="same key slot"):
        await cluster_client.eval(script, len(apart), *apart)
    assert await cluster_client.eval(script, len(together), *together) == len(together)
