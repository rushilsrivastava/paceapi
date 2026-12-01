"""A store that keeps bucket state in Redis, so every process shares one count.

This module needs redis-py, which comes with the `redis` extra:
`pip install "paceapi[redis]"`. Nothing else in paceapi imports it.
"""

import hashlib
import math
from collections.abc import Sequence
from typing import Final, cast, final

from paceapi.ratelimit.algorithms import FixedWindow, SlidingWindow, TokenBucket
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


_STEP: Final = _Script(
    """
    local cost = tonumber(ARGV[1])
    local force = ARGV[2] == '1'
    local grace = tonumber(ARGV[4])
    local now
    if ARGV[3] == '' then
        local time = redis.call('TIME')
        now = time[1] + time[2] / 1000000
    else
        now = tonumber(ARGV[3])
    end

    -- Numbers leave as text with every digit. A Lua number in a reply would
    -- be cut down to a whole number.
    local function text(number)
        return string.format('%.17g', number)
    end

    -- A stored value is when the state stops meaning anything, then the state.
    local function load(key)
        local stored = redis.call('GET', key)
        if not stored then return nil end
        local numbers = {}
        for part in string.gmatch(stored, '%S+') do
            local number = tonumber(part)
            if not number then return nil end
            numbers[#numbers + 1] = number
        end
        if #numbers < 2 or now >= numbers[1] then return nil end
        table.remove(numbers, 1)
        return numbers
    end

    -- Each function below is the twin of an algorithm's step() in
    -- paceapi/ratelimit/algorithms.py, line for line. A change to one is a
    -- change to both, and tests/stores/test_redis_parity.py holds them together.
    -- Each returns the new state, whether the cost fits, remaining,
    -- reset_after and retry_after.
    local step = {}

    step['fixed-window'] = function(state, limit, period)
        local window, used = math.floor(now / period), 0
        if state and window <= state[1] and state[1] <= window + 1 then
            window, used = state[1], state[2]
        end
        local window_end = (window + 1) * period - now
        local fits = used + cost <= limit
        local retry_after = 0
        if not fits then
            if cost > limit then retry_after = period else retry_after = window_end end
        end
        if fits or force then used = used + cost end
        local reset_after = 0
        if used > 0 then reset_after = window_end end
        return {window, used}, fits, math.max(0, limit - math.floor(used)), reset_after, retry_after
    end

    step['token-bucket'] = function(state, limit, period)
        local refill = limit / period
        local tokens, updated = limit, now
        if state and state[2] - now <= period then
            tokens, updated = state[1], state[2]
            tokens = math.min(limit, tokens + math.max(0, now - updated) * refill)
            updated = math.max(now, updated)
        end
        local behind = updated - now
        local fits = tokens + 1e-9 >= cost
        local retry_after = 0
        if not fits then
            if cost > limit then
                retry_after = period
            else
                retry_after = behind + (cost - tokens) / refill
            end
        end
        if fits or force then tokens = tokens - cost end
        local missing = limit - tokens
        local reset_after = 0
        if missing > 0 then reset_after = behind + missing / refill end
        local remaining = math.max(0, math.floor(tokens + 1e-9))
        return {tokens, updated}, fits, remaining, reset_after, retry_after
    end

    step['sliding-window'] = function(state, limit, period)
        local natural = math.floor(now / period)
        local window, current, previous = natural, 0, 0
        if state and state[1] <= natural + 1 then
            if state[1] >= natural then
                window, current, previous = state[1], state[2], state[3]
            elseif state[1] == natural - 1 then
                previous = state[2]
            end
        end
        local position = (now - window * period) / period
        local elapsed = math.min(1, math.max(0, position))
        local weighted = previous * (1 - elapsed) + current
        local fits = weighted + cost <= limit + 1e-9
        local retry_after = 0
        if not fits then
            local room = limit - current - cost
            if cost > limit then
                retry_after = period
            elseif room >= 0 then
                retry_after = ((1 - room / previous) - position) * period
            else
                local needed = math.max(0, 1 - (limit - cost) / current)
                retry_after = (1 - position + needed) * period
            end
        end
        if fits or force then
            current = current + cost
            weighted = weighted + cost
        end
        local reset_after = 0
        if current > 0 then
            reset_after = (2 - position) * period
        elseif previous > 0 then
            reset_after = (1 - position) * period
        end
        local remaining = math.max(0, math.floor(limit - weighted + 1e-9))
        return {window, current, previous}, fits, remaining, reset_after, retry_after
    end

    local reply, outcomes, every_cost_fits = {}, {}, true
    for i, key in ipairs(KEYS) do
        local name = ARGV[3 * i + 2]
        local limit, period = tonumber(ARGV[3 * i + 3]), tonumber(ARGV[3 * i + 4])
        local state, fits, remaining, reset_after, retry_after =
            step[name](load(key), limit, period)
        every_cost_fits = every_cost_fits and fits
        outcomes[i] = {state, reset_after}
        reply[#reply + 1] = fits and '1' or '0'
        reply[#reply + 1] = text(remaining)
        reply[#reply + 1] = text(reset_after)
        reply[#reply + 1] = text(retry_after)
    end

    -- All or nothing: the new states are stored only if every bucket had room.
    if force or every_cost_fits then
        for i, key in ipairs(KEYS) do
            local state, keep = outcomes[i][1], outcomes[i][2]
            if keep > 0 then
                local parts = {text(now + keep)}
                for _, number in ipairs(state) do parts[#parts + 1] = text(number) end
                local milliseconds = math.max(1, math.ceil(keep * 1000)) + grace
                local value = table.concat(parts, ' ')
                redis.call('SET', key, value, 'PX', string.format('%.0f', milliseconds))
            else
                redis.call('DEL', key)
            end
        end
    end
    return reply
    """
)
"""Step every bucket of a call and store the results, in one round trip.

The arguments are the cost, whether it is forced, the time (empty for the
server's clock) and how many milliseconds longer than its state a key is kept,
then each bucket's algorithm, limit and period. The reply is four values per
bucket: whether the cost fits, remaining, reset_after and retry_after.
"""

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
"""The algorithms the script above can run, and what it calls them.

They are recognised by type, not by name, so that another algorithm which
happens to share a name is never run by the wrong code.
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

    The built-in algorithms run inside Redis as one script, so a call is one
    round trip however many rates it has. An algorithm of your own works too:
    its `step` runs in your process between a read and a write that only goes
    through if nothing changed, which costs two round trips and more when
    many callers hit one key at the same moment.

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
        grace = 0 if now is None else _OWN_CLOCK_GRACE
        twins = [_TWINS.get(type(bucket.algorithm)) for bucket in buckets]
        if None not in twins:
            at = "" if now is None else f"{now:.17g}"
            args = [str(cost), "1" if force else "0", at, str(grace)]
            return await self._run_in_redis(buckets, keys, twins, args)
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
                changes += _change(value, state, moment, decision.reset_after, grace)
            if await _WRITE.run(self._client, keys, changes) == 1:
                return decisions

    async def _run_in_redis(
        self,
        buckets: Sequence[Bucket],
        keys: Sequence[str],
        twins: Sequence[str | None],
        args: list[str],
    ) -> list[Decision]:
        for bucket, twin in zip(buckets, twins, strict=True):
            args += [str(twin), str(bucket.rate.limit), f"{bucket.rate.period:.17g}"]
        reply = cast("list[object]", await _STEP.run(self._client, keys, args))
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


def _change(
    stored: object, state: State, moment: float, keep: float, grace: int
) -> tuple[str | bytes, str | bytes, str, str]:
    """The four arguments the write script takes for one key."""
    had, expected = ("0", "") if stored is None else ("1", cast("str | bytes", stored))
    if keep <= 0:
        return had, expected, "", "0"
    numbers = (moment + keep, *state)
    value = " ".join(f"{number:.17g}" for number in numbers)
    return had, expected, value, str(max(1, math.ceil(keep * 1000)) + grace)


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
