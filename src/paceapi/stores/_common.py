"""Shared helpers for external stores that group rate-limit buckets by hash tag."""

import math
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Final, cast

from paceapi.stores.limiting import Bucket, BucketState, Decision

OWN_CLOCK_GRACE_SECONDS: Final = 60.0
"""Extra seconds a stored item lives on the server when the caller supplies its own clock."""

LONGEST_LIFE_SECONDS: Final = 100 * 366 * 24 * 3600
"""The longest server-side TTL requested: one hundred years."""

MOST_AT_ONCE: Final = 64
"""The most store calls allowed in flight at once, whatever the client pool allows."""

ATTEMPTS: Final = 32
"""How many CAS retries a write that does not pause takes before it gives up."""

KEEPS_TRYING_FOR: Final = 0.5
"""Seconds an unforced rate-limit step keeps trying a lost CAS before it fails closed.

Half of a limiter's default `store_timeout`: the store answers a key that keeps
changing as over the limit before the limiter gives the store up as failed.
"""

LONGEST_PAUSE: Final = 0.064
"""The most seconds a rate-limit step waits before it tries a lost CAS again."""

SAY_SO_EVERY: Final = 60.0
"""Minimum seconds between warning logs when contention exhausts retries."""

SPARE_TOKEN_SECONDS: Final = 60.0
"""Extra seconds cache tokens are extended past the TTL of a value written under them."""

_MAX_UNICODE: Final = 0x10FFFF
"""Highest Unicode scalar value, used when computing a lexicographic prefix upper bound."""


def longest_pause(lost: int) -> float:
    """The most seconds to wait after losing a CAS race `lost` times running.

    The wait itself is random, from nothing up to this. The bound doubles with
    each loss, from 2 ms to 64 ms: the more stores are after one key, the further
    apart their next tries have to land for one of them to get through. Workers
    that kept trying a few milliseconds apart would each lose every time.
    """
    doublings = min(lost, 30)  # a forced charge may lose any number of times
    return min(0.001 * 2.0**doublings, LONGEST_PAUSE)


def kind_of(given: object) -> str:
    """How an error names what a store was given in place of its client: by type.

    Never by value. A URL, a parsed URL, a settings object and a client can each
    carry a password in their `repr`, and the error ends up in logs.
    """
    if isinstance(given, (str, bytes)):
        return "a URL"
    return "None" if given is None else type(given).__name__


def tag_end(key: str) -> int | None:
    """Index of the closing brace of a valid non-empty `{tag}` prefix, or `None`."""
    start = key.find("{")
    if start == -1:
        return None
    end = key.find("}", start + 1)
    return None if end in {-1, start + 1} else end


def group_of(buckets: Sequence[Bucket]) -> tuple[str, list[str]]:
    """Map one or more buckets to one shared atomic group key and per-bucket subkeys.

    A single bucket without a `{tag}` uses its full key as its group key. Multiple
    buckets in one `apply()` must share the same `{tag}` prefix (everything up to
    and including the closing `}`), which [`Limiter`][paceapi.ratelimit.limiter.Limiter]
    adds automatically.

    Raises:
        ValueError: If multiple buckets do not share a `{hash_tag}`.
    """
    first = buckets[0].key
    end = tag_end(first)
    if len(buckets) == 1:
        return (first, [""]) if end is None else (first[: end + 1], [first[end + 1 :]])
    if end is None:
        msg = (
            "Multiple buckets in one apply() must share a {hash_tag} so they can be updated "
            "atomically; Limiter adds one automatically."
        )
        raise ValueError(msg)
    group = first[: end + 1]
    subkeys = [first[end + 1 :]]
    for bucket in buckets[1:]:
        other_end = tag_end(bucket.key)
        if other_end is None or bucket.key[: other_end + 1] != group:
            msg = (
                "Multiple buckets in one apply() must share a {hash_tag} so they can be updated "
                "atomically; Limiter adds one automatically."
            )
            raise ValueError(msg)
        subkeys.append(bucket.key[other_end + 1 :])
    return group, subkeys


def decode_bucket_map(raw: object, moment: float) -> dict[str, tuple[float, BucketState]]:
    """Extract live `(expires_at, state)` entries from a stored bucket map."""
    if not isinstance(raw, Mapping):
        return {}
    live: dict[str, tuple[float, BucketState]] = {}
    for subkey, value in cast("Mapping[object, object]", raw).items():
        if not isinstance(subkey, str) or not isinstance(value, list) or not value:
            continue
        numbers = cast("list[object]", value)
        parsed: list[float] = []
        valid = True
        for item in numbers:
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                valid = False
                break
            parsed.append(float(item))
        if not valid:
            continue
        expires_at = parsed[0]
        if moment < expires_at:
            live[subkey] = (expires_at, tuple(parsed[1:]))
    return live


def too_busy(decision: Decision) -> Decision:
    """The denied decision returned when contention prevented counting a cost."""
    return Decision(
        allowed=False,
        rate=decision.rate,
        remaining=0,
        reset_after=decision.reset_after,
        retry_after=max(1.0, decision.retry_after),
    )


def seconds_of(what: str, value: object) -> float:
    """Validate a positive finite duration in seconds.

    Raises:
        TypeError: If `value` is not a number.
        ValueError: If `value` is not positive and finite.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        msg = f"{what} must be a number of seconds; got {value!r}."
        raise TypeError(msg)
    if not (value > 0 and math.isfinite(value)):
        msg = f"{what} must be more than zero and finite; got {value!r}."
        raise ValueError(msg)
    return float(value)


def pool_room(size: object) -> int:
    """Compute bounded in-flight concurrency from a client's pool size."""
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        return MOST_AT_ONCE
    return max(1, min(size // 2, MOST_AT_ONCE))


def prefix_upper(prefix: str) -> str | None:
    """Strict lexicographic upper bound for strings starting with `prefix`, or `None`."""
    chars = list(prefix)
    while chars and ord(chars[-1]) == _MAX_UNICODE:
        chars.pop()
    if not chars:
        return None
    chars[-1] = chr(ord(chars[-1]) + 1)
    return "".join(chars)


def utc_seconds(value: datetime) -> float:
    """Convert a UTC `datetime` (naive or aware) to Unix epoch seconds."""
    return (value if value.tzinfo is not None else value.replace(tzinfo=UTC)).timestamp()


def utc_after(base_seconds: float, keep_seconds: float) -> datetime:
    """Compute a capped UTC expiry `datetime` for a server-side TTL index."""
    capped = max(0.001, min(keep_seconds, LONGEST_LIFE_SECONDS))
    return datetime.fromtimestamp(base_seconds + capped, tz=UTC)
