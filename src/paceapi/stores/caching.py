"""What a cache needs from a store: values, and the tokens they were written under."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Protocol, final

RENEW_WITH_SEEN: Final = (
    "renew goes with a write under the tokens as they are: pass seen=None, or leave renew out. "
    "A token renewed first could never match what was seen."
)
"""What a store says when a write names both a token to renew and the tokens its writer saw."""


@final
@dataclass(frozen=True, slots=True)
class Entry:
    """A value as a cache store holds it.

    Attributes:
        value: The value, as bytes.
        tokens: The tokens' values when it was written, in the order they
            were named.
        expires_in: How many seconds it has left.
    """

    value: bytes
    tokens: tuple[str, ...]
    expires_in: float


class CacheStore(Protocol):
    """Where a cache keeps its values.

    A store knows nothing of namespaces. It holds values under keys, and
    tokens under names. A token is a unique value that stands for "nothing
    under this name has been invalidated since". Each value records the
    tokens it was written under, and the cache calls a value stale when one
    of them has changed. A store obeys these rules:

    - A token that is asked for and does not exist is made, with a value it
      has never had. A store may drop a token at any time: the next one of
      that name is new, which makes everything written under the old one
      stale and can never make a stale value fresh.
    - `read` gives the value and the tokens as they are at one moment. A
      store whose names are spread over several servers may read a token a
      moment before the value. A value written in between then looks
      stale, and a read that overlaps an invalidation can give the old
      token with the old value. A read that begins after an invalidation
      gives the new token. A store does not compare tokens: it gives a
      value with the tokens it was written under, and the cache calls it
      stale when they differ from the current ones.
    - A value is gone once its time to live has passed.
    - `now=None` means the store's own clock.
    """

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        """Read a value, and the tokens that say whether it is still good.

        Args:
            key: The value's key.
            tokens: The names of the tokens to read, making any that do not
                exist.
            now: The current time in seconds, or `None` for the store's clock.

        Returns:
            The entry, or `None` if there is none or its time has passed, and
            the value of each token in the order they were named.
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
        """Store a value, replacing what was under its key.

        Args:
            key: The value's key.
            value: The value.
            tokens: The names of the tokens it is written under.
            seen: The values those tokens had when the writer last read
                them. The value is stored only if every one of them still
                has that value: one worked out before an invalidation is
                out of date already, and is not kept. `None` stores the
                value under the tokens as they are now.
            ttl: How many seconds to keep it. Zero or less stores nothing,
                and removes what was there.
            now: The current time in seconds, or `None` for the store's clock.
            renew: One of the tokens, to be given a new value first, in the
                same step. Whatever is being worked out under the old one
                is then out of date, which is what setting a value means.
                Only with `seen=None`.

        Returns:
            Whether the value was kept. `False` only for one whose `seen`
            no longer stands.

        Raises:
            ValueError: If both `renew` and `seen` are given.
        """
        ...

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        """Remove the value under a key, if there is one.

        Args:
            key: The value's key.
            renew: A token to give a new value in the same step, so that
                whatever is being worked out to go under the key is out of
                date before it arrives.
        """
        ...

    async def replace(self, token: str) -> None:
        """Give a token a value it has never had, making it if it does not exist."""
        ...

    async def sweep(self, prefix: str) -> int:
        """Remove every value whose key starts with a prefix.

        A store with a great many values does this in steps, so that it
        does not hold up everything else while it works. A value written
        while the sweep runs may be removed or left.

        Args:
            prefix: What the keys start with.

        Returns:
            How many were removed.
        """
        ...


class LockingStore(Protocol):
    """A store that can hold a lock, so that one process at a time makes a value.

    A cache asked to make a value once across processes takes a lock before
    it makes it. Whoever does not get the lock waits a while for the value
    to appear instead of making it as well. A lock is a convenience and
    never a promise: it lets go of itself when its time is up, in case its
    holder is gone, and a cache that cannot get one makes the value anyway.
    """

    async def acquire(self, name: str, *, ttl: float) -> str | None:
        """Take a lock, if nobody holds it.

        Args:
            name: The lock's name.
            ttl: How many seconds until it lets go of itself, on the
                store's own clock.

        Returns:
            What proves the lock is held, to hand to `release`, or `None`
            if someone else holds it.
        """
        ...

    async def release(self, name: str, held: str) -> None:
        """Let go of a lock, if it is still the holding that `held` proves.

        A holder whose lock ran out, and was taken by someone else, lets go
        of nothing.

        Args:
            name: The lock's name.
            held: What `acquire` returned.
        """
        ...
