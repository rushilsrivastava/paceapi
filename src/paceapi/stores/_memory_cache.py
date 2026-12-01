"""The cache's side of the memory store: values, their tokens, and how many of each to keep."""

from collections import OrderedDict
from collections.abc import Sequence
from typing import final
from uuid import uuid4

from paceapi.stores.caching import Entry

_SPARE_TOKENS = 64
"""Room for the tokens a small cache shares, on top of two for each value."""


@final
class CacheTable:
    """Values in the order they were last used, and tokens likewise.

    Both are bounded by number. The value used longest ago makes room for a
    new one, and so does the token. Dropping a token is always safe: its
    next value is new, so what was written under the old one is stale.
    """

    def __init__(self, max_cached: int) -> None:
        self._max_values = max_cached
        self._max_tokens = 2 * max_cached + _SPARE_TOKENS
        # Least recently used first: (value, tokens it was written under, expires at).
        self._values: OrderedDict[str, tuple[bytes, tuple[str, ...], float]] = OrderedDict()
        self._tokens: OrderedDict[str, str] = OrderedDict()

    def read(
        self, key: str, tokens: Sequence[str], moment: float
    ) -> tuple[Entry | None, tuple[str, ...]]:
        current = self._current(tokens)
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
    ) -> None:
        written_under = self._current(tokens) if seen is None else tuple(seen)
        self._values.pop(key, None)
        if ttl > 0:
            self._values[key] = (value, written_under, moment + ttl)
            while len(self._values) > self._max_values:
                self._values.popitem(last=False)

    def remove(self, key: str) -> None:
        self._values.pop(key, None)

    def replace(self, token: str) -> None:
        self._tokens.pop(token, None)
        self._current([token])

    def sweep(self, prefix: str, limit: int) -> int:
        found = [key for key in self._values if key.startswith(prefix)][:limit]
        for key in found:
            del self._values[key]
        return len(found)

    def _current(self, names: Sequence[str]) -> tuple[str, ...]:
        """The value of each token, making those that do not exist, and counting this as use."""
        values: list[str] = []
        for name in names:
            value = self._tokens.get(name)
            if value is None:
                value = self._tokens[name] = uuid4().hex
            else:
                self._tokens.move_to_end(name)
            values.append(value)
        while len(self._tokens) > self._max_tokens:
            self._tokens.popitem(last=False)
        return tuple(values)
