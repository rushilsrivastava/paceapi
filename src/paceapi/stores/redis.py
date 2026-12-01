"""A store that keeps bucket state in Redis, so every process shares one count.

This module needs redis-py, which comes with the `redis` extra:
`pip install "paceapi[redis]"`. Nothing else in paceapi imports it.
"""

import asyncio
import hashlib
import math
import random
import weakref
from collections.abc import Sequence
from typing import Final, cast, final

from paceapi.ratelimit.algorithms import FixedWindow, SlidingWindow, TokenBucket
from paceapi.rates import Rate
from paceapi.stores import _redis_scripts as scripts
from paceapi.stores.limiting import Algorithm, Bucket, Decision, State, evaluate

try:
    from redis.asyncio import Redis, RedisCluster
    from redis.exceptions import NoScriptError
except ModuleNotFoundError as _error:
    if _error.name != "redis":  # redis-py is installed, and something it needs is not
        raise
    _needs_redis = "RedisStore needs redis-py. Install it with: pip install 'paceapi[redis]'"
    raise ImportError(_needs_redis) from None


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

_FORMAT: Final = "p1"
"""What every stored value starts with. See `_redis_scripts` for the format."""

_MOST_AT_ONCE: Final = 64
"""The most calls a store has in flight at once, whatever the pool allows."""

_ATTEMPTS: Final = 32
"""How often a write that keeps losing races is tried before the call gives up."""

_LONGEST_WAIT: Final = 0.1
"""How long a call waits for its turn, in seconds, before it is turned away."""


class _Busy(Exception):  # noqa: N818 - a signal inside this module, never raised to a caller
    """A call could not get its turn in time."""


_OWN_CLOCK_GRACE: Final = 60_000
"""Extra milliseconds a key is kept when the caller brings its own clock.

A key's time to live runs on the server's clock. When the time comes from the
server too, the two agree and a key lives exactly as long as its state. A
caller with a clock of its own, such as a test that holds time still, can take
longer in real time than the state lasts on its clock. The expiry stored in
the value is what decides, so the key only has to outlive it comfortably.
"""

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

    The store has at most half of the client's connection pool in use at
    once, and no more than 64 calls, where the pool on its own would raise
    once it ran out. A call waits up to a tenth of a second for its turn.
    After that it is answered as over the limit, because a burst too large
    to count is not something to let through.

    Args:
        client: A redis-py asyncio client, standalone or cluster, that your
            app created. The store uses it as it is and never closes it.
    """

    def __init__(self, client: Redis | RedisCluster) -> None:
        self._client = client
        self._room = asyncio.Semaphore(_most_at_once(client))
        # One lock for each key that callers are waiting at, forgotten as
        # soon as nobody is.
        self._turns: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None = None
    ) -> list[Decision]:
        """Apply one cost to several buckets as a single atomic step.

        The rules are set out on
        [`LimiterStore`][paceapi.stores.limiting.LimiterStore].
        """
        if cost < 0:
            msg = f"cost must not be negative; got {cost!r}."
            raise ValueError(msg)
        if not buckets:
            return []
        keys = [bucket.key for bucket in buckets]
        grace = 0 if now is None else _OWN_CLOCK_GRACE
        twins = [_TWINS.get(type(bucket.algorithm)) for bucket in buckets]
        try:
            if None not in twins:
                at = "" if now is None else f"{now:.17g}"
                args = [f"{cost:d}", "1" if force else "0", at, str(grace)]
                return await self._run_in_redis(buckets, keys, twins, args)
            # Callers in this process take turns at a key. Racing each other
            # would cost every loser another read and write for nothing.
            turn = self._turns.get(keys[0])
            if turn is None:
                turn = self._turns[keys[0]] = asyncio.Lock()
            async with _Turn(turn):
                return await self._run_here(
                    buckets, keys, cost=cost, force=force, now=now, grace=grace
                )
        except _Busy:
            # Nothing was counted, so the cost cannot be said to fit, and
            # letting it through would make a flood a way around a limit.
            return [_too_busy(bucket.rate) for bucket in buckets]

    async def _run(self, script: _Script, keys: Sequence[str], args: Sequence[str]) -> object:
        async with _Turn(self._room):
            return await script.run(self._client, keys, args)

    async def _run_in_redis(
        self,
        buckets: Sequence[Bucket],
        keys: Sequence[str],
        twins: Sequence[str | None],
        args: list[str],
    ) -> list[Decision]:
        for bucket, twin in zip(buckets, twins, strict=True):
            args += [str(twin), str(bucket.rate.limit), f"{bucket.rate.period:.17g}"]
        reply = cast("list[object]", await self._run(_STEP, keys, args))
        return [
            Decision(
                allowed=_text(reply[4 * index]) == "1",
                rate=bucket.rate,
                remaining=int(float(_text(reply[4 * index + 1]))),
                reset_after=float(_text(reply[4 * index + 2])),
                retry_after=float(_text(reply[4 * index + 3])),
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
        for attempt in range(_ATTEMPTS):
            seconds, micros, stored, digests = cast(
                "tuple[object, object, list[object], list[object]]",
                await self._run(_READ, keys, ()),
            )
            moment = _seconds(seconds, micros) if now is None else now
            states = [_decode(value, moment) for value in stored]
            new_states, decisions = evaluate(buckets, states, cost=cost, force=force, now=moment)
            if new_states is None:
                return decisions
            changes: list[str] = []
            for digest, state, decision in zip(digests, new_states, decisions, strict=True):
                changes += _change(_text(digest), state, moment, decision.reset_after, grace)
            if await self._run(_WRITE, keys, changes) == 1:
                return decisions
            # Another process changed a key first. Wait a moment, a little
            # longer each time and never the same as the others, then look again.
            await asyncio.sleep(random.uniform(0, 0.001 * (attempt + 1)))  # noqa: S311 - jitter
        raise _Busy  # the keys never stood still


@final
class _Turn:
    """Waits for a lock or a place among the calls in flight, but not for long."""

    def __init__(self, gate: asyncio.Lock | asyncio.Semaphore) -> None:
        self._gate = gate

    async def __aenter__(self) -> None:
        try:
            async with asyncio.timeout(_LONGEST_WAIT):
                await self._gate.acquire()
        except TimeoutError:
            raise _Busy from None

    async def __aexit__(self, *_: object) -> None:
        self._gate.release()


def _too_busy(rate: Rate) -> Decision:
    """The decision for a cost that could not be counted because the store was too busy."""
    return Decision(allowed=False, rate=rate, remaining=0, reset_after=1.0, retry_after=1.0)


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


def _change(
    digest: str, state: State, moment: float, keep: float, grace: int
) -> tuple[str, str, str]:
    """The three arguments the write script takes for one key."""
    if keep <= 0:
        return digest, "", "0"
    numbers = (moment + keep, *state)
    value = " ".join((_FORMAT, *(f"{number:.17g}" for number in numbers)))
    return digest, value, str(max(1, math.ceil(keep * 1000)) + grace)


def _decode(stored: object, moment: float) -> State | None:
    """Read a stored value: when its state stops meaning anything, then the state.

    The expiry travels with the state because the caller's clock decides when
    state is stale, and in a test that clock is not the server's. A value that
    paceapi did not write reads as nothing.
    """
    if stored is None:
        return None
    try:
        marker, *parts = _text(stored).split()
        expires_at, *numbers = (float(part) for part in parts)
    except ValueError:
        return None
    if marker != _FORMAT or moment >= expires_at:
        return None
    return tuple(numbers)


def _seconds(seconds: object, micros: object) -> float:
    """The server's clock, from the two whole numbers its TIME command gives."""
    return float(_text(seconds)) + float(_text(micros)) / 1_000_000


def _text(value: object) -> str:
    """A reply as text, whether or not the client was set up to decode replies."""
    return value.decode() if isinstance(value, bytes) else str(value)
