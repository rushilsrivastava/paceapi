"""The real servers the Redis store is tested against, and helpers for using them.

`just services` starts the servers with Docker Compose, on ports that are not
Redis's own.
"""

import asyncio
import os
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from typing import cast
from urllib.parse import urlsplit

from redis.asyncio import Redis, RedisCluster

from paceapi.rates import Rate
from paceapi.stores.caching import (
    CacheStore,
    Entry,
    LockingStore,
    SelectiveSweepingStore,
    SweepingStore,
)
from paceapi.stores.limiting import Algorithm, Bucket, BucketState, Decision, LimiterStore

SERVERS = {
    "redis7": "redis://127.0.0.1:6390",
    "redis8": "redis://127.0.0.1:6391",
    "valkey8": "redis://127.0.0.1:6392",
}
CLUSTER = "redis://127.0.0.1:6393"
MONGO_SERVERS = {
    "mongo7": "mongodb://127.0.0.1:27018",
    "mongo8": "mongodb://127.0.0.1:27019",
}
MEMCACHED = ("127.0.0.1", 11212)


def address(name: str, default: str) -> str:
    """Where a server is, unless `PACEAPI_TEST_<NAME>` says otherwise."""
    return os.environ.get(f"PACEAPI_TEST_{name.upper()}", default)


def connect(name: str) -> Redis:
    """A client for one of the servers. It connects when it is first used."""
    # redis-py leaves this method's extra keyword arguments untyped.
    return Redis.from_url(address(name, SERVERS[name]))  # pyright: ignore[reportUnknownMemberType]


class Pauses:
    """In place of `random.uniform`: notes how long each pause may be, and picks its length.

    A pause is as long as it may be, or no time at all, so that a test does not
    depend on chance.
    """

    def __init__(self, *, longest: bool) -> None:
        self.longest = longest
        self.bounds: list[float] = []

    def __call__(self, low: float, high: float) -> float:
        self.bounds.append(high)
        return high if self.longest else low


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

    async def execute_command(self, *args: str | bytes) -> object:
        self.round_trips += 1
        # redis-py leaves this method's extra keyword arguments untyped.
        run = cast("Callable[..., Awaitable[object]]", self._client.execute_command)  # pyright: ignore[reportUnknownMemberType]
        return await run(*args)

    def as_client(self) -> Redis:
        """Itself, as the store's type for a client. It has the methods the store uses."""
        return cast("Redis", self)


class Plain:
    """A built-in algorithm in plain clothes, so that the store runs it in Python."""

    def __init__(self, inner: Algorithm) -> None:
        self._inner = inner

    @property
    def name(self) -> str:
        return self._inner.name

    def step(
        self, state: BucketState | None, rate: Rate, now: float, cost: int, *, force: bool
    ) -> tuple[BucketState, Decision]:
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


class PrefixedCache:
    """A cache store whose keys and tokens no other test uses, all under one hash tag."""

    def __init__(self, inner: CacheStore, prefix: str, client: Redis | RedisCluster) -> None:
        self._inner = inner
        self._prefix = prefix
        self._client = client

    def key(self, name: str) -> str:
        return f"{{{self._prefix}}}:{name}"

    async def forget(self, token: str) -> None:
        """Drop a token, as a server short of memory may."""
        await self._client.delete(self.key(token))

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        return await self._inner.read(self.key(key), [self.key(t) for t in tokens], now=now)

    async def write(  # noqa: PLR0913 - the protocol's own arguments
        self,
        key: str,
        value: bytes,
        *,
        tokens: Sequence[str],
        seen: Sequence[str] | None,
        ttl: float,
        now: float | None,
        renew: str | None = None,
    ) -> bool:
        return await self._inner.write(
            self.key(key),
            value,
            tokens=[self.key(t) for t in tokens],
            seen=seen,
            ttl=ttl,
            now=now,
            renew=None if renew is None else self.key(renew),
        )

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        await self._inner.remove(self.key(key), renew=None if renew is None else self.key(renew))

    async def replace(self, token: str) -> None:
        await self._inner.replace(self.key(token))

    async def sweep(self, prefix: str) -> int:
        return await cast("SweepingStore", self._inner).sweep(self.key(prefix))

    async def sweep_if(self, prefix: str, gone: Callable[[str], bool]) -> int:
        mine = len(self.key(""))  # a key is asked about as the test named it
        return await cast("SelectiveSweepingStore", self._inner).sweep_if(
            self.key(prefix), lambda key: gone(key[mine:])
        )


class PrefixedLocks:
    """A store's locks under names no other test uses."""

    def __init__(self, inner: LockingStore, prefix: str) -> None:
        self._inner = inner
        self._prefix = prefix

    async def acquire(self, name: str, *, ttl: float) -> str | None:
        return await self._inner.acquire(f"{{{self._prefix}}}:{name}", ttl=ttl)

    async def release(self, name: str, held: str) -> None:
        await self._inner.release(f"{{{self._prefix}}}:{name}", held)
