"""The Lua scripts the Redis store runs, kept apart so the store reads as Python.

Redis runs a script as one atomic step, which is what makes a store's "all or
nothing" true with many callers. Numbers cross between Python and Lua as text
with every digit (`%.17g`), because a Lua number in a reply is cut down to a
whole number.

A stored value is `p1`, then the time its state stops meaning anything, then
the state's numbers. The marker names the format, so a value that something
else wrote is never mistaken for state, and state that holds no numbers at all
is still told apart from nothing.
"""

from typing import Final

READ: Final = """
    local time = redis.call('TIME')
    local values = redis.call('MGET', unpack(KEYS))
    local digests = {}
    for i = 1, #KEYS do
        digests[i] = values[i] and redis.sha1hex(values[i]) or ''
    end
    return {time[1], time[2], values, digests}
    """
"""Read every key in one consistent look, along with the server's clock.

Each value comes with its digest, which is what a later write is checked
against. A client may not be able to hand a value back byte for byte, but it
can always hand back a digest.
"""

WRITE: Final = """
    for i, key in ipairs(KEYS) do
        local current = redis.call('GET', key)
        local digest = current and redis.sha1hex(current) or ''
        if digest ~= ARGV[3 * i - 2] then return 0 end
    end
    for i, key in ipairs(KEYS) do
        local value = ARGV[3 * i - 1]
        if value == '' then
            redis.call('DEL', key)
        else
            redis.call('SET', key, value, 'PX', ARGV[3 * i])
        end
    end
    return 1
    """
"""Write every key, but only if none has changed since it was read.

Each key has three arguments: the digest of what it held when it was read
(empty if it held nothing), the value to store (empty to delete the key), and
how long to keep it in milliseconds. The reply is 1 if everything was written
and 0 if nothing was.
"""

STEP: Final = """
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

    -- The state stored at a key, if it is in paceapi's format, has the number
    -- of fields its algorithm keeps, and has not expired on the caller's clock.
    local function load(key, fields)
        local stored = redis.call('GET', key)
        if not stored then return nil end
        local marker, numbers = nil, {}
        for part in string.gmatch(stored, '%S+') do
            if not marker then
                marker = part
            else
                local number = tonumber(part)
                if not number then return nil end
                numbers[#numbers + 1] = number
            end
        end
        if marker ~= 'p1' or #numbers ~= fields + 1 or now >= numbers[1] then return nil end
        table.remove(numbers, 1)
        return numbers
    end

    -- Each function below is the twin of an algorithm's step() in
    -- paceapi/ratelimit/algorithms.py, line for line. A change to one is a
    -- change to both, and tests/stores/test_redis_parity.py holds them together.
    -- Each returns the new state, whether the cost fits, remaining,
    -- reset_after and retry_after.
    local step, fields = {}, {}

    fields['fixed-window'] = 2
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

    fields['token-bucket'] = 2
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

    fields['sliding-window'] = 3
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
            step[name](load(key, fields[name]), limit, period)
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
                local parts = {'p1', text(now + keep)}
                for _, number in ipairs(state) do parts[#parts + 1] = text(number) end
                -- No longer than a hundred years, which is the longest a key is kept.
                local milliseconds =
                    math.min(math.max(1, math.ceil(keep * 1000)) + grace, 3162240000000)
                local value = table.concat(parts, ' ')
                redis.call('SET', key, value, 'PX', string.format('%.0f', milliseconds))
            else
                redis.call('DEL', key)
            end
        end
    end
    return reply
    """
"""Step every bucket of a call and store the results, in one round trip.

The arguments are the cost, whether it is forced, the time (empty for the
server's clock) and how many milliseconds longer than its state a key is kept,
then each bucket's algorithm, limit and period. The reply is four values per
bucket: whether the cost fits, remaining, reset_after and retry_after.
"""
