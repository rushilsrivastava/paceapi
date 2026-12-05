"""Rate-limiting, caching, and locking logic for MemcachedStore.

Nothing here imports emcache. `MemcachedStore` passes a narrow backend adapter so
emcache stays isolated in `paceapi/stores/memcached.py`.
"""

import asyncio
import hashlib
import json
import logging
import math
import random
import time
from collections.abc import Sequence
from typing import Final, NamedTuple, Protocol, cast, final
from uuid import uuid4

from paceapi._logs import say
from paceapi.stores._common import (
    ATTEMPTS,
    KEEPS_TRYING_FOR,
    LONGEST_LIFE_SECONDS,
    OWN_CLOCK_GRACE_SECONDS,
    SAY_SO_EVERY,
    SPARE_TOKEN_SECONDS,
    decode_bucket_map,
    group_of,
    longest_pause,
    too_busy,
)
from paceapi.stores.caching import RENEW_WITH_SEEN, Entry
from paceapi.stores.limiting import Bucket, Decision, evaluate

_MAX_RAW_KEY: Final = 248
"""Maximum raw key length (leaving 2 bytes for the `k:` prefix inside Memcached's 250-byte cap)."""

_MIN_PRINTABLE: Final = 0x21
_MAX_PRINTABLE: Final = 0x7E

_RELATIVE_EXPTIME_LIMIT: Final = 30 * 86400
"""Memcached treats exptime > 30 days as a Unix timestamp instead of relative seconds."""

_MAX_EXPTIME: Final = 0x7FFFFFFF
"""Largest signed 32-bit Unix timestamp accepted by Memcached."""

_HOST_CLOCK_MARGIN_SECONDS: Final = 1.0
"""Margin on host-clock limiter TTLs so Memcached's 1s clock tick never drops buckets early."""

_ENTRY_MARKER: Final = b"p1"
"""Header line marking a cache entry written by paceapi."""


class _Token(NamedTuple):
    value: str
    expires_at: float
    cas: int | None


class MemcachedBackend(Protocol):
    """The Memcached commands needed by `MemcachedLimiter` and `MemcachedCache`."""

    async def get(self, key: bytes) -> bytes | None:
        """Fetch a value by key, or `None` if absent."""
        ...

    async def gets(self, key: bytes) -> tuple[bytes, int] | None:
        """Fetch `(value, cas_token)` for a key, or `None` if absent."""
        ...

    async def gets_many(self, keys: Sequence[bytes]) -> dict[bytes, tuple[bytes, int]]:
        """Fetch `{key: (value, cas_token)}` for the keys that exist."""
        ...

    async def set(self, key: bytes, value: bytes, exptime: int) -> None:
        """Store `value` unconditionally with `exptime`."""
        ...

    async def add(self, key: bytes, value: bytes, exptime: int) -> bool:
        """Store `value` only if `key` does not exist; return whether it was stored."""
        ...

    async def cas(self, key: bytes, value: bytes, cas_token: int, exptime: int) -> bool:
        """Store `value` only if `key` still has `cas_token`; return whether it was stored."""
        ...

    async def delete(self, key: bytes) -> None:
        """Delete `key` if it exists."""
        ...


def encode_key(kind: str, raw: str) -> bytes:
    """Encode `(kind, raw)` into a valid Memcached key of at most 250 printable ASCII bytes.

    Keys with unsafe characters or longer than 248 bytes are hashed with SHA-256
    under `f"{kind}#:"`, which can never collide with short keys under `f"{kind}:"`.
    """
    if len(raw) <= _MAX_RAW_KEY and all(_MIN_PRINTABLE <= ord(ch) <= _MAX_PRINTABLE for ch in raw):
        return f"{kind}:{raw}".encode("ascii")
    digest = hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()
    return f"{kind}#:{digest}".encode("ascii")


def exptime_for(seconds: float) -> int:
    """Convert a positive duration in seconds to a valid Memcached `exptime`."""
    if seconds <= _RELATIVE_EXPTIME_LIMIT:
        return max(1, math.ceil(seconds))
    capped = min(seconds, LONGEST_LIFE_SECONDS)
    return min(math.ceil(time.time() + capped), _MAX_EXPTIME)


@final
class MemcachedLimiter:
    """Rate-limit bucket state persisted in Memcached with single-key CAS."""

    def __init__(self, backend: MemcachedBackend) -> None:
        self._backend = backend
        self._said_so = -math.inf

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None = None
    ) -> list[Decision]:
        if cost < 0:
            msg = f"cost must not be negative; got {cost!r}."
            raise ValueError(msg)
        if not buckets:
            return []
        group, subkeys = group_of(buckets)
        mc_key = encode_key("b", group)
        decisions: list[Decision] = []
        began = time.monotonic()
        lost = 0
        while True:
            got = await self._backend.gets(mc_key)
            moment = time.time() if now is None else now
            stored = _decode_buckets(got[0], moment) if got is not None else {}
            states = [stored[sub][1] if sub in stored else None for sub in subkeys]
            new_states, decisions = evaluate(buckets, states, cost=cost, force=force, now=moment)
            if new_states is None:
                return decisions
            next_buckets = _merged(stored, subkeys, new_states, decisions, moment)
            if await self._commit(mc_key, got, next_buckets, moment, host_clock=now is None):
                return decisions
            lost += 1
            if not force and time.monotonic() - began >= KEEPS_TRYING_FOR:
                break
            await asyncio.sleep(random.uniform(0, longest_pause(lost)))  # noqa: S311 - jitter
        if time.monotonic() - self._said_so >= SAY_SO_EVERY:
            self._said_so = time.monotonic()
            say(
                logging.WARNING,
                "A rate-limit key in Memcached kept changing for %.1f seconds while a cost was "
                "being counted against it (%d tries), so the request was answered as over "
                "the limit. This is logged at most once every %d seconds.",
                KEEPS_TRYING_FOR,
                lost,
                SAY_SO_EVERY,
            )
        return [too_busy(decision) for decision in decisions]

    async def _commit(
        self,
        mc_key: bytes,
        got: tuple[bytes, int] | None,
        next_buckets: dict[str, list[float]],
        moment: float,
        *,
        host_clock: bool,
    ) -> bool:
        if not next_buckets:
            if got is None:
                return True
            return await self._backend.cas(mc_key, b"", got[1], 1)
        max_keep = max(entry[0] - moment for entry in next_buckets.values())
        grace = _HOST_CLOCK_MARGIN_SECONDS if host_clock else OWN_CLOCK_GRACE_SECONDS
        payload = json.dumps({"v": 1, "b": next_buckets}, separators=(",", ":")).encode()
        exp = exptime_for(max_keep + grace)
        if got is None:
            return await self._backend.add(mc_key, payload, exp)
        return await self._backend.cas(mc_key, payload, got[1], exp)


@final
class MemcachedCache:
    """Cache values, invalidation tokens, and CAS locks in Memcached."""

    def __init__(self, backend: MemcachedBackend, token_ttl: float) -> None:
        self._backend = backend
        self._token_ttl = token_ttl

    async def read(
        self, key: str, tokens: Sequence[str], now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        resolved = await self._tokens(tokens)
        current = tuple(resolved[name].value for name in tokens)
        raw = await self._backend.get(encode_key("c", key))
        moment = time.time() if now is None else now
        return _decode_entry(raw, moment), current

    async def write(  # noqa: PLR0913 - mirrors CacheStore.write
        self,
        key: str,
        value: bytes,
        *,
        tokens: Sequence[str],
        seen: Sequence[str] | None,
        ttl: float,
        now: float | None,
        renew: str | None,
    ) -> bool:
        if renew is not None and seen is not None:
            raise ValueError(RENEW_WITH_SEEN)
        mc_key = encode_key("c", key)
        if seen is not None:
            return await self._write_seen(mc_key, value, tokens=tokens, seen=seen, ttl=ttl, now=now)
        if renew is not None:
            await self.replace(renew)
        resolved = await self._tokens(tokens)
        current = tuple(resolved[name].value for name in tokens)
        if ttl <= 0:
            await self._backend.delete(mc_key)
            return True
        real_now = time.time()
        moment = real_now if now is None else now
        grace = 0.0 if now is None else OWN_CLOCK_GRACE_SECONDS
        payload = _encode_entry(moment + ttl, current, value)
        await self._backend.set(mc_key, payload, exptime_for(ttl + grace))
        await self._extend_tokens(resolved, real_now, ttl + grace)
        return True

    async def _write_seen(  # noqa: PLR0913 - mirrors write's CAS inputs
        self,
        mc_key: bytes,
        value: bytes,
        *,
        tokens: Sequence[str],
        seen: Sequence[str],
        ttl: float,
        now: float | None,
    ) -> bool:
        expected = tuple(seen)
        for _ in range(ATTEMPTS):
            existing = await self._backend.gets(mc_key)
            resolved = await self._tokens(tokens)
            current = tuple(resolved[name].value for name in tokens)
            if current != expected:
                return False
            if ttl <= 0:
                if existing is None or await self._backend.cas(mc_key, b"", existing[1], 1):
                    return True
                continue
            real_now = time.time()
            moment = real_now if now is None else now
            grace = 0.0 if now is None else OWN_CLOCK_GRACE_SECONDS
            payload = _encode_entry(moment + ttl, current, value)
            exp = exptime_for(ttl + grace)
            wrote = (
                await self._backend.add(mc_key, payload, exp)
                if existing is None
                else await self._backend.cas(mc_key, payload, existing[1], exp)
            )
            if wrote:
                await self._extend_tokens(resolved, real_now, ttl + grace)
                return True
        return False

    async def _extend_tokens(
        self, resolved: dict[str, _Token], real_now: float, keep: float
    ) -> None:
        keep_for = keep + SPARE_TOKEN_SECONDS
        needed_exp = real_now + keep_for
        for name, token in resolved.items():
            if token.expires_at < needed_exp:
                await self._extend_token(name, token, needed_exp, exptime_for(keep_for))

    async def remove(self, key: str, renew: str | None) -> None:
        if renew is not None:
            await self.replace(renew)
        await self._backend.delete(encode_key("c", key))

    async def replace(self, token: str) -> None:
        real_now = time.time()
        payload = _encode_token(uuid4().hex, real_now + self._token_ttl)
        await self._backend.set(encode_key("t", token), payload, exptime_for(self._token_ttl))

    async def acquire(self, name: str, ttl: float) -> str | None:
        now = time.time()
        proof = uuid4().hex
        mc_key = encode_key("l", name)
        payload = _encode_token(proof, now + ttl)
        exp = exptime_for(ttl + 1.0)
        if await self._backend.add(mc_key, payload, exp):
            return proof
        got = await self._backend.gets(mc_key)
        if got is None:
            return proof if await self._backend.add(mc_key, payload, exp) else None
        parsed = _decode_token(got[0])
        if parsed is not None and parsed[1] > now:
            return None
        return proof if await self._backend.cas(mc_key, payload, got[1], exp) else None

    async def release(self, name: str, held: str) -> None:
        mc_key = encode_key("l", name)
        got = await self._backend.gets(mc_key)
        if got is None:
            return
        parsed = _decode_token(got[0])
        if parsed is not None and parsed[0] == held:
            await self._backend.cas(mc_key, b"", got[1], 1)

    async def _tokens(self, names: Sequence[str]) -> dict[str, _Token]:
        if not names:
            return {}
        unique = list(dict.fromkeys(names))
        encoded = {name: encode_key("t", name) for name in unique}
        found = await self._backend.gets_many(list(encoded.values()))
        real_now = time.time()
        resolved: dict[str, _Token] = {}
        for name in unique:
            mc_key = encoded[name]
            existing = found.get(mc_key)
            if existing is not None:
                parsed = _decode_token(existing[0])
                if parsed is not None and parsed[1] > real_now:
                    resolved[name] = _Token(parsed[0], parsed[1], existing[1])
                    continue
                resolved[name] = await self._rotate_or_read(mc_key, existing[1], real_now)
            else:
                resolved[name] = await self._create_or_read(mc_key, real_now)
        return resolved

    async def _create_or_read(self, mc_key: bytes, real_now: float) -> _Token:
        fresh = uuid4().hex
        exp = real_now + self._token_ttl
        payload = _encode_token(fresh, exp)
        exptime = exptime_for(self._token_ttl)
        if await self._backend.add(mc_key, payload, exptime):
            return _Token(fresh, exp, None)
        got = await self._backend.gets(mc_key)
        if got is not None:
            parsed = _decode_token(got[0])
            if parsed is not None and parsed[1] > real_now:
                return _Token(parsed[0], parsed[1], got[1])
        await self._backend.set(mc_key, payload, exptime)
        return _Token(fresh, exp, None)

    async def _rotate_or_read(self, mc_key: bytes, cas_token: int, real_now: float) -> _Token:
        fresh = uuid4().hex
        exp = real_now + self._token_ttl
        payload = _encode_token(fresh, exp)
        exptime = exptime_for(self._token_ttl)
        if await self._backend.cas(mc_key, payload, cas_token, exptime):
            return _Token(fresh, exp, None)
        return await self._create_or_read(mc_key, real_now)

    async def _extend_token(
        self, name: str, token: _Token, needed_exp: float, exptime: int
    ) -> None:
        mc_key = encode_key("t", name)
        payload = _encode_token(token.value, needed_exp)
        cas_token = token.cas
        for _ in range(ATTEMPTS):
            if cas_token is None:
                got = await self._backend.gets(mc_key)
                if got is None:
                    return
                parsed = _decode_token(got[0])
                if parsed is None or parsed[0] != token.value or parsed[1] >= needed_exp:
                    return
                cas_token = got[1]
            if await self._backend.cas(mc_key, payload, cas_token, exptime):
                return
            cas_token = None


def _decode_buckets(raw: bytes, moment: float) -> dict[str, tuple[float, tuple[float, ...]]]:
    if not raw:
        return {}
    try:
        parsed: object = json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    mapping = cast("dict[object, object]", parsed)
    if mapping.get("v") != 1:
        return {}
    return decode_bucket_map(mapping.get("b"), moment)


def _merged(
    stored: dict[str, tuple[float, tuple[float, ...]]],
    subkeys: Sequence[str],
    new_states: Sequence[tuple[float, ...]],
    decisions: Sequence[Decision],
    moment: float,
) -> dict[str, list[float]]:
    merged: dict[str, list[float]] = {
        sub: [expires_at, *state] for sub, (expires_at, state) in stored.items()
    }
    for sub, state, decision in zip(subkeys, new_states, decisions, strict=True):
        if decision.reset_after <= 0:
            merged.pop(sub, None)
        else:
            merged[sub] = [moment + decision.reset_after, *state]
    return merged


def _encode_token(value: str, expires_at: float) -> bytes:
    return f"{value} {expires_at:.17g}".encode("ascii")


def _decode_token(raw: bytes) -> tuple[str, float] | None:
    if not raw:
        return None
    try:
        parts = raw.decode("ascii").split(" ")
        if len(parts) != 2 or not parts[0]:  # noqa: PLR2004 - value and expiry
            return None
        return parts[0], float(parts[1])
    except (UnicodeDecodeError, ValueError):
        return None


def _encode_entry(expires_at: float, tokens: Sequence[str], value: bytes) -> bytes:
    header = (
        _ENTRY_MARKER
        + b"\n"
        + f"{expires_at:.17g}\n".encode("ascii")
        + "\t".join(tokens).encode("ascii")
        + b"\n"
    )
    return header + value


def _decode_entry(raw: bytes | None, moment: float) -> Entry | None:
    if not raw:
        return None
    parts = raw.split(b"\n", 3)
    if len(parts) != 4 or parts[0] != _ENTRY_MARKER:  # noqa: PLR2004 - 4 wire sections
        return None
    try:
        expires_at = float(parts[1].decode("ascii"))
        token_text = parts[2].decode("ascii")
    except (UnicodeDecodeError, ValueError):
        return None
    if moment >= expires_at:
        return None
    written_under = tuple(token_text.split("\t")) if token_text else ()
    return Entry(parts[3], written_under, expires_at - moment)
