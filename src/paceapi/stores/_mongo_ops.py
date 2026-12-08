"""Rate-limiting, caching, and locking logic for MongoStore.

Nothing here imports pymongo. `MongoStore` passes a narrow backend adapter so
pymongo stays isolated in `paceapi/stores/mongodb.py`.
"""

import asyncio
import logging
import math
import random
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Final, Protocol, cast, final
from uuid import uuid4

from paceapi._logs import say
from paceapi.stores._common import (
    ATTEMPTS,
    KEEPS_TRYING_FOR,
    OWN_CLOCK_GRACE_SECONDS,
    SAY_SO_EVERY,
    SPARE_TOKEN_SECONDS,
    decode_bucket_map,
    group_of,
    longest_pause,
    prefix_upper,
    too_busy,
    utc_after,
)
from paceapi.stores.caching import RENEW_WITH_SEEN, Entry
from paceapi.stores.limiting import Bucket, Decision, evaluate

_SWEEP_BATCH: Final = 500
"""How many cache documents a sweep removes in one batch."""


class MongoBackend(Protocol):
    """The MongoDB operations needed by `MongoLimiter` and `MongoCache`."""

    async def prepare(self) -> None:
        """Ensure TTL indexes if automatic index creation is enabled."""
        ...

    async def server_time(self) -> float:
        """Return MongoDB's current UTC time in Unix epoch seconds."""
        ...

    async def read_limit(
        self, group: str, *, need_clock: bool
    ) -> tuple[dict[str, object] | None, float | None]:
        """Fetch one bucket-group document, and server time when requested."""
        ...

    async def insert_limit(
        self, group: str, ver: str, buckets: dict[str, list[float]], expire_at: datetime
    ) -> bool:
        """Insert a new bucket-group document with unique `ver`; return `False` on duplicate key."""
        ...

    async def replace_limit(
        self,
        group: str,
        expected_ver: object,
        next_ver: str,
        buckets: dict[str, list[float]],
        expire_at: datetime,
    ) -> bool:
        """Replace a bucket-group document only if its `ver` matches `expected_ver`."""
        ...

    async def delete_limit(self, group: str, expected_ver: object) -> bool:
        """Delete a bucket-group document only if its `ver` matches `expected_ver`."""
        ...

    async def get_tokens(self, names: Sequence[str]) -> dict[str, tuple[str, float]]:
        """Fetch existing tokens as `{name: (value, expire_at_epoch_seconds)}`."""
        ...

    async def create_token(self, name: str, value: str, expire_at: datetime) -> str:
        """Insert a token if absent, returning whatever value is now stored."""
        ...

    async def rotate_expired_token(
        self, name: str, cutoff: datetime, value: str, expire_at: datetime
    ) -> str:
        """Rotate a token whose `expire_at <= cutoff`, returning whatever value is now stored."""
        ...

    async def replace_token(self, name: str, value: str, expire_at: datetime) -> None:
        """Upsert a token with a new value and expiry."""
        ...

    async def extend_tokens(self, names: Sequence[str], expire_at: datetime) -> None:
        """Extend the expiry of tokens using `$max` so lifetimes are never shortened."""
        ...

    async def read_entry(
        self, key: str, *, need_clock: bool
    ) -> tuple[dict[str, object] | None, float | None]:
        """Fetch a cache entry document, and server time when requested."""
        ...

    async def write_entry(self, key: str, doc: dict[str, object]) -> None:
        """Upsert a cache entry document."""
        ...

    async def insert_entry(self, doc: dict[str, object]) -> bool:
        """Insert a new cache entry document; return `False` on duplicate key."""
        ...

    async def replace_entry(self, key: str, expected_ver: object, doc: dict[str, object]) -> bool:
        """Replace a cache entry only if its `ver` matches `expected_ver`."""
        ...

    async def delete_entry(self, key: str) -> None:
        """Delete a cache entry document if present."""
        ...

    async def delete_entry_if_ver(self, key: str, expected_ver: object) -> bool:
        """Delete a cache entry only if its `ver` matches `expected_ver`."""
        ...

    async def sweep_batch(
        self,
        lower: str,
        upper: str | None,
        *,
        after: str | None,
        limit: int,
        gone: Callable[[str], bool] | None = None,
    ) -> tuple[int, str | None]:
        """Delete up to `limit` cache entries after `after` in `[lower, upper)`.

        With `gone`, of those `limit` entries only the ones it picks.
        """
        ...

    async def acquire_lock(
        self,
        name: str,
        proof: str,
        moment: float,
        expires_at: float,
        expire_at: datetime,
    ) -> bool:
        """Atomically acquire a missing or expired lock; return `False` if held."""
        ...

    async def release_lock(self, name: str, held: str) -> None:
        """Delete a lock only if its current `held` proof matches."""
        ...


@final
class MongoLimiter:
    """Rate-limit bucket state persisted in MongoDB with single-document CAS."""

    def __init__(self, backend: MongoBackend) -> None:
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
        await self._backend.prepare()
        decisions: list[Decision] = []
        began = time.monotonic()
        lost = 0
        while True:
            doc, server_now = await self._backend.read_limit(group, need_clock=now is None)
            moment = server_now if now is None else now
            assert moment is not None  # noqa: S101 - server_now is set whenever now is None
            stored = decode_bucket_map(doc.get("buckets") if doc is not None else None, moment)
            states = [stored[sub][1] if sub in stored else None for sub in subkeys]
            new_states, decisions = evaluate(buckets, states, cost=cost, force=force, now=moment)
            if new_states is None:
                return decisions
            next_buckets = _merged(stored, subkeys, new_states, decisions, moment)
            if await self._commit(group, doc, next_buckets, moment, server_clock=now is None):
                return decisions
            lost += 1
            if not force and time.monotonic() - began >= KEEPS_TRYING_FOR:
                break
            await asyncio.sleep(random.uniform(0, longest_pause(lost)))  # noqa: S311 - jitter
        if time.monotonic() - self._said_so >= SAY_SO_EVERY:
            self._said_so = time.monotonic()
            say(
                logging.WARNING,
                "A rate-limit key in MongoDB kept changing for %.1f seconds while a cost was "
                "being counted against it (%d tries), so the request was answered as over "
                "the limit. This is logged at most once every %d seconds.",
                KEEPS_TRYING_FOR,
                lost,
                SAY_SO_EVERY,
            )
        return [too_busy(decision) for decision in decisions]

    async def _commit(
        self,
        group: str,
        doc: dict[str, object] | None,
        next_buckets: dict[str, list[float]],
        moment: float,
        *,
        server_clock: bool,
    ) -> bool:
        if not next_buckets:
            if doc is None:
                return True
            return await self._backend.delete_limit(group, doc.get("ver"))
        max_keep = max(entry[0] - moment for entry in next_buckets.values())
        base = moment if server_clock else time.time()
        grace = 0.0 if server_clock else OWN_CLOCK_GRACE_SECONDS
        expire_at = utc_after(base, max_keep + grace)
        if doc is None:
            return await self._backend.insert_limit(group, uuid4().hex, next_buckets, expire_at)
        return await self._backend.replace_limit(
            group, doc.get("ver"), uuid4().hex, next_buckets, expire_at
        )


@final
class MongoCache:
    """Cache values, invalidation tokens, and locks in MongoDB."""

    def __init__(self, backend: MongoBackend, token_ttl: float) -> None:
        self._backend = backend
        self._token_ttl = token_ttl

    async def read(
        self, key: str, tokens: Sequence[str], now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        await self._backend.prepare()
        current = await self._tokens(tokens)
        doc, server_now = await self._backend.read_entry(key, need_clock=now is None)
        moment = server_now if now is None else now
        assert moment is not None  # noqa: S101 - server_now is set whenever now is None
        return _decode_entry(doc, moment), current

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
        await self._backend.prepare()
        if seen is not None:
            return await self._write_seen(key, value, tokens=tokens, seen=seen, ttl=ttl, now=now)
        if renew is not None:
            await self.replace(renew)
        current = await self._tokens(tokens)
        if ttl <= 0:
            await self._backend.delete_entry(key)
            return True
        real_now = await self._backend.server_time() if now is None else time.time()
        moment = real_now if now is None else now
        grace = 0.0 if now is None else OWN_CLOCK_GRACE_SECONDS
        doc = _cache_doc(key, value, list(current), moment + ttl, utc_after(real_now, ttl + grace))
        await self._backend.write_entry(key, doc)
        await self._extend_tokens(tokens, real_now, ttl + grace)
        return True

    async def _write_seen(  # noqa: PLR0913 - mirrors write's CAS inputs
        self,
        key: str,
        value: bytes,
        *,
        tokens: Sequence[str],
        seen: Sequence[str],
        ttl: float,
        now: float | None,
    ) -> bool:
        expected = tuple(seen)
        for _ in range(ATTEMPTS):
            existing, _ = await self._backend.read_entry(key, need_clock=False)
            current = await self._tokens(tokens)
            if current != expected:
                return False
            if ttl <= 0:
                if existing is None or await self._backend.delete_entry_if_ver(
                    key, existing.get("ver")
                ):
                    return True
                continue
            real_now = await self._backend.server_time() if now is None else time.time()
            moment = real_now if now is None else now
            grace = 0.0 if now is None else OWN_CLOCK_GRACE_SECONDS
            doc = _cache_doc(
                key, value, list(current), moment + ttl, utc_after(real_now, ttl + grace)
            )
            wrote = (
                await self._backend.insert_entry(doc)
                if existing is None
                else await self._backend.replace_entry(key, existing.get("ver"), doc)
            )
            if wrote:
                await self._extend_tokens(tokens, real_now, ttl + grace)
                return True
        return False

    async def _extend_tokens(self, tokens: Sequence[str], real_now: float, keep: float) -> None:
        if tokens:
            await self._backend.extend_tokens(
                tokens, utc_after(real_now, keep + SPARE_TOKEN_SECONDS)
            )

    async def remove(self, key: str, renew: str | None) -> None:
        await self._backend.prepare()
        if renew is not None:
            await self.replace(renew)
        await self._backend.delete_entry(key)

    async def replace(self, token: str) -> None:
        await self._backend.prepare()
        expire_at = utc_after(time.time(), self._token_ttl)
        await self._backend.replace_token(token, uuid4().hex, expire_at)

    async def sweep(self, prefix: str, gone: Callable[[str], bool] | None = None) -> int:
        await self._backend.prepare()
        upper = prefix_upper(prefix)
        removed = 0
        after: str | None = None
        while True:
            deleted, after = await self._backend.sweep_batch(
                prefix, upper, after=after, limit=_SWEEP_BATCH, gone=gone
            )
            removed += deleted
            if after is None:
                return removed

    async def acquire(self, name: str, ttl: float) -> str | None:
        await self._backend.prepare()
        moment = await self._backend.server_time()
        proof = uuid4().hex
        expire_at = utc_after(moment, ttl + SPARE_TOKEN_SECONDS)
        taken = await self._backend.acquire_lock(name, proof, moment, moment + ttl, expire_at)
        return proof if taken else None

    async def release(self, name: str, held: str) -> None:
        await self._backend.prepare()
        await self._backend.release_lock(name, held)

    async def _tokens(self, names: Sequence[str]) -> tuple[str, ...]:
        if not names:
            return ()
        found = await self._backend.get_tokens(names)
        real_now = time.time()
        cutoff = datetime.fromtimestamp(real_now, tz=UTC)
        resolved: dict[str, str] = {}
        for name in dict.fromkeys(names):
            existing = found.get(name)
            if existing is None:
                expire_at = utc_after(real_now, self._token_ttl)
                resolved[name] = await self._backend.create_token(name, uuid4().hex, expire_at)
            elif existing[1] <= real_now:
                expire_at = utc_after(real_now, self._token_ttl)
                resolved[name] = await self._backend.rotate_expired_token(
                    name, cutoff, uuid4().hex, expire_at
                )
            else:
                resolved[name] = existing[0]
        return tuple(resolved[name] for name in names)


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


def _cache_doc(
    key: str, value: bytes, tokens: list[str], expires_at: float, expire_at: datetime
) -> dict[str, object]:
    return {
        "_id": key,
        "ver": uuid4().hex,
        "value": value,
        "tokens": tokens,
        "expires_at": expires_at,
        "expire_at": expire_at,
    }


def _decode_entry(doc: dict[str, object] | None, moment: float) -> Entry | None:
    if doc is None:
        return None
    raw_value = doc.get("value")
    raw_tokens = doc.get("tokens")
    raw_exp = doc.get("expires_at")
    if (
        not isinstance(raw_value, bytes)
        or not isinstance(raw_tokens, list)
        or not isinstance(raw_exp, (int, float))
        or isinstance(raw_exp, bool)
    ):
        return None
    tokens: list[str] = []
    for item in cast("list[object]", raw_tokens):
        if not isinstance(item, str):
            return None
        tokens.append(item)
    expires_at = float(raw_exp)
    if moment >= expires_at:
        return None
    return Entry(raw_value, tuple(tokens), expires_at - moment)
