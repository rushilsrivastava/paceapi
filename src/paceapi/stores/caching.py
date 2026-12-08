"""The contract between a cache and its store: values and the tokens they are written under."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final, Protocol, final

RENEW_WITH_SEEN: Final = (
    "renew goes with a write under the tokens as they are: pass seen=None, or leave renew out. "
    "A token renewed first could never match what was seen."
)
"""The error message for a write that passes both `renew` and `seen`."""


@final
@dataclass(frozen=True, slots=True)
class Entry:
    """A value as stored in a cache store.

    Attributes:
        value: The value, as bytes.
        tokens: The values its tokens had when it was written, in the order
            they were named.
        expires_in: Seconds until it expires.
    """

    value: bytes
    tokens: tuple[str, ...]
    expires_in: float


class CacheStore(Protocol):
    """Stores a cache's values.

    A store has no notion of namespaces. It stores values under keys, and
    tokens under names. A token is a unique value that means "nothing under
    this name has been invalidated since". Each value records the tokens it
    was written under, and the cache treats a value as stale once any of
    them has changed. A store follows this contract:

    - **Missing tokens are created on demand:** A requested token that does
      not exist is created, with a value it has never had. A store may
      evict a token at any time: the next token of that name is new, which
      makes every value written under the old one stale and can never make
      a stale value fresh.
    - **`read` is a consistent snapshot:** It returns the value and the
      current tokens as of one moment. A store whose names are spread over
      several servers may read a token just before the value. A value
      written in between then looks stale, and a read that overlaps an
      invalidation can return the old token with the old value. A read
      that begins after an invalidation returns the new token. A store
      does not compare tokens: it returns a value with the tokens it was
      written under, and the cache treats it as stale when they differ
      from the current ones.
    - **Expiry:** A value is gone once its time to live has passed.
    - **Clock source:** `now=None` means the store's own clock.
    """

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        """Read a value and the current tokens that determine whether it is fresh.

        Args:
            key: The value's key.
            tokens: The names of the tokens to read. Any that do not exist
                are created.
            now: The current time in seconds, or `None` for the store's clock.

        Returns:
            The entry, or `None` if there is none or it has expired, and the
            value of each token in the order they were named.
        """
        ...

    async def write(  # noqa: PLR0913 - what a value is, what it was written under, and for how long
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
        """Store a value, replacing any value under its key.

        Args:
            key: The value's key.
            value: The value.
            tokens: The names of the tokens it is written under.
            seen: The values those tokens had when the writer last read
                them. The value is stored only if every token still has
                that value (compare-and-set): a value computed before an
                invalidation is already stale, and is not stored. `None`
                stores the value under the tokens' current values.
            ttl: Seconds to keep the value. Zero or less stores nothing,
                and removes any existing entry.
            now: The current time in seconds, or `None` for the store's clock.
            renew: One of the tokens, rotated first, in the same step. Any
                value being computed under the old token is then stale,
                which is what setting a value means. Only valid with
                `seen=None`.

        Returns:
            Whether the value was stored. `False` only when a token no
            longer has the value given in `seen`.

        Raises:
            ValueError: If both `renew` and `seen` are given.
        """
        ...

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        """Remove the value under a key, if present.

        Args:
            key: The value's key.
            renew: A token to rotate in the same step, so that any value
                being computed for the key is stale before it is written.
        """
        ...

    async def replace(self, token: str) -> None:
        """Rotate a token to a value it has never had, creating it if it does not exist."""
        ...


class SweepingStore(Protocol):
    """A cache store that can remove every value whose key starts with a prefix.

    [`Cache.purge`][paceapi.cache.cache.Cache.purge] and
    [`Namespace.purge`][paceapi.cache.namespace.Namespace.purge] remove
    values with this. A store that cannot enumerate keys by prefix, such as
    [`MemcachedStore`][paceapi.stores.memcached.MemcachedStore], omits it:
    `purge()` then invalidates as `invalidate()` does, removes nothing and
    returns 0, and the cache logs one warning.
    """

    async def sweep(self, prefix: str) -> int:
        """Remove every value whose key starts with a prefix.

        A store with many values does this incrementally, so that it does
        not block other operations while it runs. A value written during
        the sweep may or may not be removed.

        Args:
            prefix: The key prefix.

        Returns:
            The number of values removed.
        """
        ...


class SelectiveSweepingStore(Protocol):
    """A cache store that can remove some of the values whose keys start with a prefix.

    [`Cache.purge_other_releases`][paceapi.cache.cache.Cache.purge_other_releases]
    removes values with this. A store that cannot enumerate keys by prefix,
    such as [`MemcachedStore`][paceapi.stores.memcached.MemcachedStore],
    omits it: `purge_other_releases()` then removes nothing and returns 0,
    and the cache logs one warning.
    """

    async def sweep_if(self, prefix: str, gone: Callable[[str], bool]) -> int:
        """Remove every value whose key starts with a prefix and that `gone` picks.

        A store with many values does this incrementally, as
        [`sweep`][paceapi.stores.caching.SweepingStore.sweep] does.

        Args:
            prefix: The key prefix.
            gone: Whether to remove the value under a key. It is given
                each key exactly as `write` was given it, is asked only
                about keys that start with the prefix, and may be asked
                about one key more than once.

        Returns:
            The number of values removed.
        """
        ...


class LockingStore(Protocol):
    """A store that supports locks, so that one process at a time computes a value.

    A cache configured to compute a value once across processes acquires a
    lock before computing it. A caller that does not get the lock waits for
    a limited time for the value to appear instead of computing it too. A
    lock is best-effort, never a guarantee: it expires on its own after its
    TTL, in case its holder is gone, and a cache that cannot acquire one
    computes the value anyway.
    """

    async def acquire(self, name: str, *, ttl: float) -> str | None:
        """Acquire a lock, if it is not held.

        Args:
            name: The lock's name.
            ttl: Seconds until the lock expires on its own, on the store's
                own clock.

        Returns:
            A value that proves the lock is held, to pass to `release`, or
            `None` if another holder has it.
        """
        ...

    async def release(self, name: str, held: str) -> None:
        """Release a lock, if `held` still matches its current holder.

        A holder whose lock expired, and was acquired by another, releases
        nothing.

        Args:
            name: The lock's name.
            held: The value `acquire` returned.
        """
        ...
