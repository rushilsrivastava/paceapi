"""A store that keeps bucket state in Redis, so every process shares one count.

This module needs redis-py, which comes with the `redis` extra:
`pip install "paceapi[redis]"`. Nothing else in paceapi imports it.
"""

import asyncio
import hashlib
import logging
import math
import random
import time
import weakref
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Final, cast, final

from paceapi._logs import say
from paceapi.ratelimit.algorithms import FixedWindow, SlidingWindow, TokenBucket
from paceapi.stores import _redis_cache_scripts as cache_scripts
from paceapi.stores import _redis_scripts as scripts
from paceapi.stores._redis_cache import RedisCache, reads_as
from paceapi.stores._redis_values import (
    OWN_CLOCK_GRACE,
    change,
    decode,
    seconds,
    seconds_of,
    text,
)
from paceapi.stores.caching import Entry
from paceapi.stores.limiting import Algorithm, Bucket, Decision, LimiterStore, evaluate

try:
    import redis
    from redis.asyncio import Redis, RedisCluster
    from redis.exceptions import NoScriptError
except ModuleNotFoundError as _error:
    if _error.name != "redis":  # redis-py is installed, and something it needs is not
        raise
    _needs_redis = "RedisStore needs redis-py. Install it with: pip install 'paceapi[redis]'"
    raise ImportError(_needs_redis) from None

_OLDEST_REDIS_PY: Final = 8
"""The oldest major version of redis-py the store works with.

From 5.3 to 7, redis-py opened connections one at a time. A burst that
arrived before the pool was warm then waited long enough for a limiter to
take it for an outage, and by default that lets the burst through.
"""

if int(redis.__version__.partition(".")[0]) < _OLDEST_REDIS_PY:
    _too_old = (
        f"RedisStore needs redis-py {_OLDEST_REDIS_PY} or newer, and found {redis.__version__}. "
        "Upgrade it with: pip install -U 'paceapi[redis]'"
    )
    raise ImportError(_too_old)


@final
class _Script:
    """A Lua script the server runs as one atomic step."""

    def __init__(self, source: str) -> None:
        self._source = source
        # Redis names a script by the SHA-1 of its text. Nothing is being kept secret.
        self._sha = hashlib.sha1(source.encode(), usedforsecurity=False).hexdigest()

    async def run(
        self, client: Redis | RedisCluster, keys: Sequence[str], args: Sequence[str | bytes]
    ) -> object:
        try:
            return cast("object", await client.evalsha(self._sha, len(keys), *keys, *args))
        except NoScriptError:
            # The server has not seen the script yet, or has forgotten it after
            # a restart or a failover. EVAL runs it and leaves it cached again.
            return cast("object", await client.eval(self._source, len(keys), *keys, *args))


_READ: Final = _Script(scripts.READ)
_WRITE: Final = _Script(scripts.WRITE)
_STEP: Final = _Script(scripts.STEP)
_CACHE: Final = {
    "read": _Script(cache_scripts.READ),
    "write": _Script(cache_scripts.WRITE),
    "remove": _Script(cache_scripts.REMOVE),
    "one": _Script(cache_scripts.ONE),
    "release": _Script(cache_scripts.RELEASE),
}


@final
class _Server:
    """A client, as the cache's side of the store uses it."""

    def __init__(self, client: Redis | RedisCluster) -> None:
        self._client = client
        self.cluster = isinstance(client, RedisCluster)
        self.reads_as = reads_as(client)

    async def script(self, name: str, keys: Sequence[str], args: Sequence[str | bytes]) -> object:
        return await _CACHE[name].run(self._client, keys, args)

    async def command(self, *args: str | bytes) -> object:
        # redis-py leaves this method's extra keyword arguments untyped, and the next one's.
        run = cast("Callable[..., Awaitable[object]]", self._client.execute_command)  # pyright: ignore[reportUnknownMemberType]
        return await run(*args)

    def scan(self, match: str, count: int) -> AsyncIterator[object]:
        scan = cast("Callable[..., AsyncIterator[object]]", self._client.scan_iter)  # pyright: ignore[reportUnknownMemberType]
        return scan(match=match, count=count)


_MOST_AT_ONCE: Final = 64
"""The most calls a store has in flight at once, whatever the pool allows."""

_ATTEMPTS: Final = 32
"""How often a write that keeps losing races is tried before the call gives up."""

_SAY_SO_EVERY: Final = 60.0
"""The shortest time, in seconds, between two log lines about giving up on a key."""

_TWINS: Final[dict[type[Algorithm], str]] = {
    FixedWindow: "fixed-window",
    SlidingWindow: "sliding-window",
    TokenBucket: "token-bucket",
}
"""The algorithms the step script can run, and what it calls them.

They are recognised by type, not by name, so that another algorithm which
happens to share a name is never run by the wrong code.
"""


@final
class _Direct:
    """The store without its line: every call goes straight to the server."""

    def __init__(self, client: Redis | RedisCluster) -> None:
        self._client = client
        self._said_so = -math.inf

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None = None
    ) -> list[Decision]:
        if cost < 0:
            msg = f"cost must not be negative; got {cost!r}."
            raise ValueError(msg)
        if not buckets:
            return []
        keys = [bucket.key for bucket in buckets]
        grace = 0 if now is None else OWN_CLOCK_GRACE
        twins = [_TWINS.get(type(bucket.algorithm)) for bucket in buckets]
        if None in twins:
            return await self._run_here(buckets, keys, cost=cost, force=force, now=now, grace=grace)
        at = "" if now is None else f"{now:.17g}"
        args = [f"{cost:d}", "1" if force else "0", at, str(grace)]
        for bucket, twin in zip(buckets, twins, strict=True):
            args += [str(twin), str(bucket.rate.limit), f"{bucket.rate.period:.17g}"]
        reply = cast("list[object]", await _STEP.run(self._client, keys, args))
        return [
            Decision(
                allowed=text(reply[4 * index]) == "1",
                rate=bucket.rate,
                remaining=int(float(text(reply[4 * index + 1]))),
                reset_after=float(text(reply[4 * index + 2])),
                retry_after=float(text(reply[4 * index + 3])),
            )
            for index, bucket in enumerate(buckets)
        ]

    async def _run_here(  # noqa: PLR0913 - one private call carrying a step's inputs
        self,
        buckets: Sequence[Bucket],
        keys: Sequence[str],
        *,
        cost: int,
        force: bool,
        now: float | None,
        grace: int,
    ) -> list[Decision]:
        """Read, decide in this process, and write only if nothing changed in between."""
        decisions: list[Decision] = []
        lost = 0
        # A forced cost is for work already done, so it is never given up on.
        while force or lost < _ATTEMPTS:
            whole, micros, stored, digests = cast(
                "tuple[object, object, list[object], list[object]]",
                await _READ.run(self._client, keys, ()),
            )
            moment = seconds(whole, micros) if now is None else now
            states = [decode(value, moment) for value in stored]
            new_states, decisions = evaluate(buckets, states, cost=cost, force=force, now=moment)
            if new_states is None:
                return decisions
            changes: list[str] = []
            for digest, state, decision in zip(digests, new_states, decisions, strict=True):
                changes += change(text(digest), state, moment, decision.reset_after, grace)
            if await _WRITE.run(self._client, keys, changes) == 1:
                return decisions
            # Another process changed a key first. Wait a moment, a little
            # longer each time and never the same as the others, then look again.
            lost += 1
            await asyncio.sleep(random.uniform(0, 0.001 * min(lost, _ATTEMPTS)))  # noqa: S311 - jitter
        # The keys never stood still. Nothing was counted, so the cost cannot
        # be said to fit, and letting it through would make contention a way
        # around a limit.
        if time.monotonic() - self._said_so >= _SAY_SO_EVERY:
            self._said_so = time.monotonic()
            say(
                logging.WARNING,
                "A rate-limit key in Redis changed %d times running while a cost was being "
                "counted against it, so the request was answered as over the limit. "
                "This is logged at most once every %d seconds.",
                _ATTEMPTS,
                _SAY_SO_EVERY,
            )
        return [_too_busy(decision) for decision in decisions]


@final
class RedisStore:
    """Keep bucket state in Redis, where every process sees the same counts.

    ```python
    from redis.asyncio import from_url

    limiter = Limiter(RedisStore(from_url("redis://localhost:6379")))
    ```

    A step is atomic across all its buckets, as every store's is. State is
    kept only for as long as it means something, so idle buckets leave nothing
    behind. Without an explicit time the server's clock is used, which is the
    same for every process.

    The built-in algorithms run inside Redis as one script, so a call is one
    round trip however many rates it has. An algorithm of your own works too:
    its `step` runs in your process between a read and a write that only goes
    through if nothing changed. That costs two round trips, callers in one
    process take turns at a key, and a call that keeps losing to other
    processes is in the end answered as over the limit, never let through.
    A forced cost is the exception: it keeps being tried for as long as its
    caller waits.

    The store has at most half of the client's connection pool in use at
    once, and no more than 64 calls, a limiter's and a cache's together. A
    burst waits in line, where the pool on its own would raise once it ran
    out. A limiter does not count that
    wait against its `store_timeout`. Each store takes half of its client's
    pool, so limiters that share a client should share the store as well.

    The same store keeps a cache's values:
    `Cache(RedisStore(client))`. A value is a hash at its key and each of
    its tokens a small key of its own, and both run out on the server. On
    one server every call a cache makes is one script. On a cluster the
    cache's token and the namespace's are in slots of their own and are
    read by a command each, just before the script that reads the rest. A
    client made with `decode_responses=True` hands back text, so through
    one a cache can keep JSON and cannot keep pickles, nor a response
    whose body is not text: such a value is refused when it is written,
    with a `ValueError`, and is made again each time it is asked for.

    Args:
        client: A redis-py asyncio client, standalone or cluster, that your
            app created. The store uses it as it is and never closes it.
        token_ttl: How many seconds a cache's token is kept when nothing is
            written under it. Asking for a value that is not cached makes
            its tokens, and this is how long they stay if nothing follows:
            five minutes, so that requests for things that do not exist
            leave nothing behind for long. A value that is kept makes its
            tokens outlive it, whatever this is. It has to be longer than
            the slowest thing a cache loads, or that value's tokens are
            gone before it arrives and it is not kept.

    Raises:
        TypeError: If `client` is a URL, or a client from `redis` itself
            and not from `redis.asyncio`.
        ValueError: If `token_ttl` is not more than zero and finite.
    """

    def __init__(self, client: Redis | RedisCluster, *, token_ttl: float = 300.0) -> None:
        _a_client(client)
        self._direct = _Direct(client)
        self._cached = RedisCache(_Server(client), seconds_of("token_ttl", token_ttl))
        self._room = asyncio.Semaphore(_most_at_once(client))
        # One lock for each key that callers are waiting at, forgotten as
        # soon as nobody is.
        self._turns: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None = None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        """Read a cached value and the tokens that say whether it is still good.

        The rules are set out on [`CacheStore`][paceapi.stores.caching.CacheStore].
        """
        async with self._room:
            return await self._cached.read(key, tokens, now)

    async def write(  # noqa: PLR0913 - the protocol's own arguments
        self,
        key: str,
        value: bytes,
        *,
        tokens: Sequence[str],
        seen: Sequence[str] | None = None,
        ttl: float,
        now: float | None = None,
        renew: str | None = None,
    ) -> bool:
        """Store a cached value, unless it was worked out under tokens that have changed."""
        async with self._room:
            return await self._cached.write(
                key, value, tokens=tokens, seen=seen, ttl=ttl, now=now, renew=renew
            )

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        """Remove a cached value, if it is there."""
        async with self._room:
            await self._cached.remove(key, renew)

    async def replace(self, token: str) -> None:
        """Give a token a new value, which makes everything written under it stale."""
        async with self._room:
            await self._cached.replace(token)

    async def acquire(self, name: str, *, ttl: float) -> str | None:
        """Take a lock for a cache, if no process holds it.

        The rules are set out on [`LockingStore`][paceapi.stores.caching.LockingStore].
        """
        async with self._room:
            return await self._cached.acquire(name, ttl)

    async def release(self, name: str, held: str) -> None:
        """Let go of a lock, if it is still the holding that `held` proves."""
        async with self._room:
            await self._cached.release(name, held)

    async def sweep(self, prefix: str) -> int:
        """Remove every cached value whose key starts with `prefix`, 500 at a time."""
        async with self._room:
            return await self._cached.sweep(prefix)

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None = None
    ) -> list[Decision]:
        """Apply one cost to several buckets as a single atomic step.

        The rules are set out on
        [`LimiterStore`][paceapi.stores.limiting.LimiterStore].
        """
        async with self.turn(buckets) as ready:
            return await ready.apply(buckets, cost=cost, force=force, now=now)

    @asynccontextmanager
    async def turn(self, buckets: Sequence[Bucket]) -> AsyncGenerator[LimiterStore]:
        """Wait in line for one step on some buckets.

        `apply` does this for you. A limiter does it separately, so that it
        can tell the wait in line from the wait for the server. See
        [`QueueingStore`][paceapi.stores.limiting.QueueingStore].

        ```python
        async with store.turn(buckets) as ready:
            decisions = await ready.apply(buckets, cost=1, force=False, now=None)
        ```

        Args:
            buckets: The buckets the step is going to be applied to.

        Yields:
            The store without its line. Its `apply` takes the same buckets
            and goes straight to the server.
        """
        if all(type(bucket.algorithm) in _TWINS for bucket in buckets):
            async with self._room:
                yield self._direct
            return
        # An algorithm of the caller's own. Callers in this process take
        # turns at a key, because racing each other would cost every loser
        # another read and write for nothing.
        turn = self._turns.get(buckets[0].key)
        if turn is None:
            turn = self._turns[buckets[0].key] = asyncio.Lock()
        async with turn, self._room:
            yield self._direct


def _too_busy(decision: Decision) -> Decision:
    """The decision for a cost that could not be counted because its key kept changing."""
    return Decision(
        allowed=False,
        rate=decision.rate,
        remaining=0,
        reset_after=decision.reset_after,
        retry_after=max(1.0, decision.retry_after),
    )


def _a_client(client: object) -> None:
    """Refuse what could never be asked anything: a URL, or the client that is not async.

    Taken, every call to it fails, a limiter reads that as its store being
    down, and every request is let through: a limit switched off for good.
    Only what is surely wrong is refused, so that whatever wraps a client,
    or stands in for one in a test, is still taken.
    """
    if client is None or isinstance(client, (str, bytes, redis.Redis, redis.RedisCluster)):
        # A URL is not repeated: it may carry a password, and this ends up in logs.
        given = "a URL" if isinstance(client, (str, bytes)) else repr(client)
        msg = (
            "RedisStore takes an asyncio client, such as redis.asyncio.Redis.from_url(...) "
            f"gives; got {given}. A URL is not a client, and one from `redis` itself, "
            "which is not async, would hold up every request while it waits."
        )
        raise TypeError(msg)


def _most_at_once(client: object) -> int:
    """How many calls a store may have in flight: half the client's pool, within reason.

    A redis-py pool raises when it runs out of connections. Half leaves the
    rest of an app that shares the client room of its own.
    """
    pool = getattr(client, "connection_pool", None)
    size: object = getattr(pool, "max_connections", None)
    if size is None:  # a cluster client keeps a pool for each node instead
        size = getattr(client, "connection_kwargs", {}).get("max_connections")
    if not isinstance(size, int):
        return _MOST_AT_ONCE
    return max(1, min(size // 2, _MOST_AT_ONCE))
