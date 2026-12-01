"""The real servers the Redis store is tested against, and helpers for using them.

`just services` starts the servers with Docker Compose, on ports that are not
Redis's own.
"""

import asyncio
import os
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager, suppress
from typing import cast
from urllib.parse import urlsplit

from redis.asyncio import Redis, RedisCluster

from paceapi.rates import Rate
from paceapi.stores.limiting import Algorithm, Bucket, Decision, LimiterStore, State

SERVERS = {
    "redis7": "redis://127.0.0.1:6390",
    "redis8": "redis://127.0.0.1:6391",
    "valkey8": "redis://127.0.0.1:6392",
}
CLUSTER = "redis://127.0.0.1:6393"


def address(name: str, default: str) -> str:
    """Where a server is, unless `PACEAPI_TEST_<NAME>` says otherwise."""
    return os.environ.get(f"PACEAPI_TEST_{name.upper()}", default)


def connect(name: str) -> Redis:
    """A client for one of the servers. It connects when it is first used."""
    # redis-py leaves this method's extra keyword arguments untyped.
    return Redis.from_url(address(name, SERVERS[name]))  # pyright: ignore[reportUnknownMemberType]


class Prefixed:
    """A store whose keys no other test uses, so tests can share a server.

    The prefix is a hash tag, so the keys of one call also share a slot on
    the cluster, as the limiter's own keys do.
    """

    def __init__(self, inner: LimiterStore, prefix: str) -> None:
        self._inner = inner
        self._prefix = prefix

    def key(self, name: str) -> str:
        return f"{{{self._prefix}}}:{name}"

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        renamed = [Bucket(self.key(b.key), b.algorithm, b.rate) for b in buckets]
        return await self._inner.apply(renamed, cost=cost, force=force, now=now)


class Counting:
    """A client that counts the round trips it makes to a real server."""

    def __init__(self, client: Redis | RedisCluster) -> None:
        self._client = client
        self.round_trips = 0

    async def evalsha(self, sha: str, numkeys: int, *keys_and_args: str | bytes) -> object:
        self.round_trips += 1
        return cast("object", await self._client.evalsha(sha, numkeys, *keys_and_args))

    async def eval(self, script: str, numkeys: int, *keys_and_args: str | bytes) -> object:
        self.round_trips += 1
        return cast("object", await self._client.eval(script, numkeys, *keys_and_args))

    def as_client(self) -> Redis:
        """Itself, as the store's type for a client. It has the two methods the store uses."""
        return cast("Redis", self)


class Plain:
    """A built-in algorithm in plain clothes, so that the store runs it in Python."""

    def __init__(self, inner: Algorithm) -> None:
        self._inner = inner

    @property
    def name(self) -> str:
        return self._inner.name

    def step(
        self, state: State | None, rate: Rate, now: float, cost: int, *, force: bool
    ) -> tuple[State, Decision]:
        return self._inner.step(state, rate, now, cost, force=force)


@asynccontextmanager
async def far_away(url: str, delay: float) -> AsyncGenerator[str]:
    """A real server at the end of a slow line: everything arrives, `delay` seconds late each way.

    Yields the address to connect to. Close the clients before leaving.
    """
    target = urlsplit(url)

    async def carry(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
        with suppress(ConnectionError):
            while chunk := await source.read(65536):
                await asyncio.sleep(delay)
                sink.write(chunk)
                await sink.drain()
        sink.close()

    async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        there, back = await asyncio.open_connection(target.hostname, target.port)
        await asyncio.gather(carry(reader, back), carry(there, writer))

    async with await asyncio.start_server(relay, "127.0.0.1", 0) as server:
        yield f"redis://127.0.0.1:{server.sockets[0].getsockname()[1]}"
