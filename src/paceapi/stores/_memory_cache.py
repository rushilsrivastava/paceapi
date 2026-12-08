"""The cache's side of the memory store: values, their tokens, and how many of each to keep."""

from collections import OrderedDict
from collections.abc import Callable, Sequence
from typing import final
from uuid import uuid4

from paceapi.stores.caching import RENEW_WITH_SEEN, Entry

_SPARE_TOKENS = 64
"""Room for the tokens a small cache shares, on top of those counted for each value."""


@final
class CacheTable:
    """Values in the order they were last used, and tokens likewise.

    Everything is bounded by number. The value used longest ago makes room
    for a new one, and so does the token. Dropping a token is always safe:
    its next value is new, so what was written under the old one is stale.

    Tokens are kept in two lots, each with a bound of its own: those that a
    value has been written under, and those that have only been asked for.
    Asking for things that were never cached then fills the second lot, and
    cannot push out the tokens of things that are cached.
    """

    def __init__(self, max_cached: int) -> None:
        self._max_values = max_cached
        self._max_tokens = 2 * max_cached + _SPARE_TOKENS
        self._max_untried = max_cached + _SPARE_TOKENS
        # Least recently used first: (value, tokens it was written under, expires at).
        self._values: OrderedDict[str, tuple[bytes, tuple[str, ...], float]] = OrderedDict()
        self._tokens: OrderedDict[str, str] = OrderedDict()
        self._untried: OrderedDict[str, str] = OrderedDict()

    def read(
        self, key: str, tokens: Sequence[str], moment: float
    ) -> tuple[Entry | None, tuple[str, ...]]:
        current = self._current(tokens, keep=False)
        held = self._values.get(key)
        if held is None:
            return None, current
        value, written_under, expires_at = held
        if expires_at <= moment:
            del self._values[key]
            return None, current
        self._values.move_to_end(key)
        return Entry(value, written_under, expires_at - moment), current

    def write(  # noqa: PLR0913 - the store's own arguments, one for one
        self,
        key: str,
        value: bytes,
        *,
        tokens: Sequence[str],
        seen: Sequence[str] | None,
        ttl: float,
        moment: float,
        renew: str | None,
    ) -> bool:
        if renew is not None:
            if seen is not None:
                raise ValueError(RENEW_WITH_SEEN)
            self.replace(renew)
        if seen is not None and tuple(seen) != self._current(tokens, keep=False):
            return False  # worked out before something changed, and out of date already
        written_under = self._current(tokens, keep=True)
        self._values.pop(key, None)
        if ttl > 0:
            self._values[key] = (value, written_under, moment + ttl)
            while len(self._values) > self._max_values:
                self._values.popitem(last=False)
        return True

    def remove(self, key: str, renew: str | None) -> None:
        if renew is not None:
            self.replace(renew)
        self._values.pop(key, None)

    def replace(self, token: str) -> None:
        kept = self._tokens.pop(token, None) is not None
        (self._tokens if kept else self._untried)[token] = uuid4().hex
        self._trim()

    def keys(self) -> list[str]:
        """Every key there is a value under, as of now."""
        return list(self._values)

    def remove_under(
        self, prefix: str, keys: Sequence[str], gone: Callable[[str], bool] | None = None
    ) -> int:
        """Remove those of `keys` that start with `prefix` and are still there, and count them.

        With `gone`, only those of them that it picks.
        """
        removed = 0
        for key in keys:
            if not key.startswith(prefix) or (gone is not None and not gone(key)):
                continue
            if self._values.pop(key, None) is not None:
                removed += 1
        return removed

    def _current(self, names: Sequence[str], *, keep: bool) -> tuple[str, ...]:
        """The value of each token, making those that do not exist, and counting this as use.

        Args:
            names: The tokens' names.
            keep: Whether a value is being written under them, which moves
                any that had only been asked for in with the rest.
        """
        values: list[str] = []
        for name in names:
            value = self._tokens.get(name)
            if value is None:
                value = self._untried.pop(name, None) or uuid4().hex
                (self._tokens if keep else self._untried)[name] = value
            else:
                self._tokens.move_to_end(name)
            values.append(value)
        self._trim()
        return tuple(values)

    def _trim(self) -> None:
        while len(self._tokens) > self._max_tokens:
            self._tokens.popitem(last=False)
        while len(self._untried) > self._max_untried:
            self._untried.popitem(last=False)


@final
class LockTable:
    """Locks, each held until it is let go or its time is up, and only so many of them.

    A lock that is never let go stays until its time is up. When there are
    more than the bound, the one taken longest ago makes room, which at
    worst lets a value be made twice.
    """

    def __init__(self, most: int) -> None:
        self._most = most
        # Taken longest ago first: (what proves the holding, when it lets go of itself).
        self._held: OrderedDict[str, tuple[str, float]] = OrderedDict()

    def acquire(self, name: str, ttl: float, moment: float) -> str | None:
        holding = self._held.get(name)
        if holding is not None and holding[1] > moment:
            return None
        proof = uuid4().hex
        self._held.pop(name, None)
        self._held[name] = (proof, moment + ttl)
        while len(self._held) > self._most:
            self._held.popitem(last=False)
        return proof

    def release(self, name: str, held: str) -> None:
        holding = self._held.get(name)
        if holding is not None and holding[0] == held:
            del self._held[name]
