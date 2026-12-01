"""A store that keeps bucket state in Redis, so every process shares one count.

This module needs redis-py, which comes with the `redis` extra:
`pip install "paceapi[redis]"`. Nothing else in paceapi imports it.
"""

import hashlib
import math
from collections.abc import Sequence
from typing import Final, cast, final

from paceapi.stores.limiting import Bucket, Decision, State, evaluate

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


_READ: Final = _Script(
    """
    local time = redis.call('TIME')
    return {time[1], time[2], redis.call('MGET', unpack(KEYS))}
    """
)
"""Read every key in one consistent look, along with the server's clock."""

_WRITE: Final = _Script(
    """
    for i, key in ipairs(KEYS) do
        local current = redis.call('GET', key)
        if ARGV[4 * i - 3] == '1' then
            if current ~= ARGV[4 * i - 2] then return 0 end
        elseif current then
            return 0
        end
    end
    for i, key in ipairs(KEYS) do
        local value = ARGV[4 * i - 1]
        if value == '' then
            redis.call('DEL', key)
        else
            redis.call('SET', key, value, 'PX', ARGV[4 * i])
        end
    end
    return 1
    """
)
"""Write every key, but only if none has changed since it was read.

Each key has four arguments: whether it held a value when it was read, that
value, the value to store (empty to delete the key), and how long to keep it
in milliseconds. The reply is 1 if everything was written and 0 if nothing was.
"""


@final
class RedisStore:
    """Keep bucket state in Redis, where every process sees the same counts.

    ```python
    from redis.asyncio import Redis

    limiter = Limiter(RedisStore(Redis.from_url("redis://localhost:6379")))
    ```

    A step is atomic across all its buckets, as every store's is. State is
    kept only for as long as it means something, so idle buckets leave nothing
    behind. Without an explicit time the server's clock is used, which is the
    same for every process.

    Args:
        client: A redis-py asyncio client, standalone or cluster, that your
            app created. The store uses it as it is and never closes it.
    """

    def __init__(self, client: Redis | RedisCluster) -> None:
        self._client = client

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
        while True:
            # Read, decide here, and write only if nothing changed in between.
            # A write that lost a race is simply tried again: it lost because
            # another caller's write went through, so someone always gets on.
            seconds, micros, stored = cast(
                "tuple[object, object, list[object]]", await _READ.run(self._client, keys, ())
            )
            moment = _seconds(seconds, micros) if now is None else now
            states = [_decode(value, moment) for value in stored]
            new_states, decisions = evaluate(buckets, states, cost=cost, force=force, now=moment)
            if new_states is None:
                return decisions
            changes: list[str | bytes] = []
            for value, state, decision in zip(stored, new_states, decisions, strict=True):
                changes += _change(value, state, moment, decision.reset_after)
            if await _WRITE.run(self._client, keys, changes) == 1:
                return decisions


def _change(
    stored: object, state: State, moment: float, keep: float
) -> tuple[str | bytes, str | bytes, str, str]:
    """The four arguments the write script takes for one key."""
    had, expected = ("0", "") if stored is None else ("1", cast("str | bytes", stored))
    if keep <= 0:
        return had, expected, "", "0"
    numbers = (moment + keep, *state)
    value = " ".join(f"{number:.17g}" for number in numbers)
    return had, expected, value, str(max(1, math.ceil(keep * 1000)))


def _decode(stored: object, moment: float) -> State | None:
    """Read a stored value: when its state stops meaning anything, then the state.

    The expiry travels with the state because the caller's clock decides when
    state is stale, and in a test that clock is not the server's. A value that
    paceapi did not write reads as nothing.
    """
    if stored is None:
        return None
    try:
        expires_at, *numbers = (float(part) for part in _text(stored).split())
    except ValueError:
        return None
    if not numbers or moment >= expires_at:
        return None
    return tuple(numbers)


def _seconds(seconds: object, micros: object) -> float:
    """The server's clock, from the two whole numbers its TIME command gives."""
    return float(_text(seconds)) + float(_text(micros)) / 1_000_000


def _text(value: object) -> str:
    """A reply as text, whether or not the client was set up to decode replies."""
    return value.decode() if isinstance(value, bytes) else str(value)
