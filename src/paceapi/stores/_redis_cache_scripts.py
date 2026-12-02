"""The Lua scripts the Redis store runs for a cache, kept apart so the store reads as Python.

A cached value is a hash at its key: `v` the bytes, `t` the tokens it was
written under, one to a line, and `x` the time it runs out, in seconds. A
token is a string key. Each script's first key is the value's, and the rest
are the tokens that share its slot, in the order the caller named them. A
token that lives elsewhere, as two do on a cluster, is not a key here: the
caller has read it already and hands its value over.

Times cross as text with every digit (`%.17g`). An empty time means the
server's own clock.
"""

from typing import Final

_NOW: Final = """
    local now = ARGV[1]
    if now == '' then
        local time = redis.call('TIME')
        now = tonumber(time[1]) + tonumber(time[2]) / 1000000
    else
        now = tonumber(now)
    end
    """

READ: Final = (
    _NOW
    + """
    local current = {}
    for i = 2, #KEYS do
        local token = redis.call('GET', KEYS[i])
        if not token then
            token = ARGV[i + 1]
            redis.call('SET', KEYS[i], token, 'PX', ARGV[2])
        end
        current[i - 1] = token
    end
    local held = redis.pcall('HMGET', KEYS[1], 'v', 't', 'x')
    if held.err or not held[1] or not held[3] or tonumber(held[3]) <= now then
        return {false, false, false, current}
    end
    return {held[1], held[2], string.format('%.17g', tonumber(held[3]) - now), current}
    """
)
"""Read a value and the tokens in its slot, making any token that is not there.

Arguments: the time, how long a new token lives in milliseconds, then for
each token key a value to give it if it has to be made. The reply is the
value, the tokens it was written under and how long it has left, each false
if there is no value, and then the tokens as they are. Something at the key
that is not one of these values reads as no value.
"""

WRITE: Final = (
    _NOW
    + """
    local life = ARGV[2]
    local ttl = tonumber(ARGV[3])
    local renew = tonumber(ARGV[5])
    if renew > 0 then
        redis.call('SET', KEYS[renew], ARGV[6], 'PX', life)
    end
    local checked = ARGV[7] == '1'
    local under = {}
    local key = 1
    local count = (#ARGV - 8) / 3
    for i = 1, count do
        local kind, given, seen = ARGV[3 * i + 6], ARGV[3 * i + 7], ARGV[3 * i + 8]
        local token = given
        if kind == 'k' then
            key = key + 1
            token = redis.call('GET', KEYS[key])
            if not token then
                token = given
                redis.call('SET', KEYS[key], token, 'PX', life)
            end
        end
        if checked and token ~= seen then
            return 0
        end
        under[i] = token
    end
    if ttl <= 0 then
        redis.call('DEL', KEYS[1])
        return 1
    end
    local keep = math.min(math.ceil(ttl * 1000) + tonumber(ARGV[4]), 3162240000000)
    redis.call('DEL', KEYS[1])
    redis.call('HSET', KEYS[1], 'v', ARGV[8], 't', table.concat(under, '\\n'),
        'x', string.format('%.17g', now + ttl))
    redis.call('PEXPIRE', KEYS[1], keep)
    for i = 2, #KEYS do
        local left = redis.call('PTTL', KEYS[i])
        if left >= 0 and left < keep + 60000 then
            redis.call('PEXPIRE', KEYS[i], keep + 60000)
        end
    end
    return 1
    """
)
"""Store a value under its tokens, unless the ones its writer saw have changed.

Arguments: the time; a new token's life in milliseconds; the value's time to
live in seconds; extra milliseconds to keep the key when the caller brought
its own clock; which key is a token to renew first (0 for none) and the value
to give it; '1' if the tokens the writer saw are to be checked; the value;
then three for each token, in the order the caller named them: 'k' if it is
the next key or 'v' if its value is given, the value to make it with (or the
value itself), and what the writer saw. The reply is 1 if the value was kept
and 0 if a token had changed. A token is made to outlive what is under it.
Whatever was at the key goes first, so that something which is not one of
these values is replaced and not added to. A life longer than the server can
count is cut to the longest it can: a hundred years, as the limiter's is.
"""

REMOVE: Final = """
    if #KEYS > 1 then
        redis.call('SET', KEYS[2], ARGV[1], 'PX', ARGV[2])
    end
    return redis.call('DEL', KEYS[1])
    """
"""Remove a value, and give a token in its slot a new value in the same step."""

ONE: Final = """
    local token = redis.call('GET', KEYS[1])
    if not token then
        token = ARGV[1]
        redis.call('SET', KEYS[1], token, 'PX', ARGV[2])
    end
    return token
    """
"""Read one token, making it with the value given if it is not there."""

RELEASE: Final = """
    if redis.call('GET', KEYS[1]) == ARGV[1] then
        return redis.call('DEL', KEYS[1])
    end
    return 0
    """
"""Let go of a lock, but only if it still holds what its holder was given."""
