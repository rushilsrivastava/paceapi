"""A store that keeps everything in this process's memory."""

import heapq
import time
from collections import OrderedDict
from collections.abc import Sequence
from typing import final

from paceapi.stores.limiting import Bucket, Decision, State, evaluate

_SLACK = 64
"""How many out-of-date heap items to tolerate before rebuilding the heap."""


@final
class MemoryStore:
    """Keep bucket state in a dictionary in this process.

    It needs no setup, which makes it the default and the natural choice for
    tests and single-process apps. State is not shared: with several worker
    processes each one keeps its own counts, so a limit applies per worker.
    Use a shared store when that matters.

    Memory is bounded. Entries are removed as they expire. If `max_entries`
    live keys are held all the same, the key written longest ago is dropped to
    make room, so a flood of distinct keys cannot grow the store without
    limit. Keep `max_entries` well above the number of rates used in one call,
    or a call can drop its own buckets.

    Args:
        max_entries: The most keys to hold at once. At least 1.

    Raises:
        ValueError: If `max_entries` is less than 1.
    """

    def __init__(self, *, max_entries: int = 100_000) -> None:
        if max_entries < 1:
            msg = f"max_entries must be at least 1, not {max_entries!r}."
            raise ValueError(msg)
        self._max_entries = max_entries
        # Ordered by when each key was last written, oldest first.
        self._entries: OrderedDict[str, tuple[State, float]] = OrderedDict()
        # A heap of (expires_at, key), soonest first. An item can be out of
        # date, because its key was rewritten or dropped since; _expire checks.
        self._expiries: list[tuple[float, str]] = []

    def __len__(self) -> int:
        return len(self._entries)

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None = None
    ) -> list[Decision]:
        """Apply one cost to several buckets as a single atomic step.

        The rules are set out on
        [`LimiterStore`][paceapi.stores.limiting.LimiterStore]. There is no
        `await` in here, so on one event loop nothing else can run between
        reading the state and writing it back.
        """
        moment = time.time() if now is None else now
        self._expire(moment)
        states = [self._state(bucket.key) for bucket in buckets]
        new_states, decisions = evaluate(buckets, states, cost=cost, force=force, now=moment)
        if new_states is not None:
            for bucket, state, decision in zip(buckets, new_states, decisions, strict=True):
                self._write(bucket.key, state, moment + decision.reset_after, moment)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
            self._compact()
        return decisions

    def _state(self, key: str) -> State | None:
        entry = self._entries.get(key)
        return None if entry is None else entry[0]

    def _expire(self, moment: float) -> None:
        """Remove every entry whose time has passed, so only live ones compete for room."""
        expiries = self._expiries
        while expiries and expiries[0][0] <= moment:
            _, key = heapq.heappop(expiries)
            entry = self._entries.get(key)
            if entry is not None and entry[1] <= moment:
                del self._entries[key]

    def _write(self, key: str, state: State, expires_at: float, moment: float) -> None:
        self._entries.pop(key, None)
        if expires_at > moment:
            self._entries[key] = (state, expires_at)
            heapq.heappush(self._expiries, (expires_at, key))

    def _compact(self) -> None:
        """Rebuild the heap once out-of-date items outnumber the entries.

        Rewriting one key adds a heap item each time. Without this, a busy key
        with a long window would grow the heap for as long as the window lasts.
        """
        if len(self._expiries) > 2 * len(self._entries) + _SLACK:
            self._expiries = [(expires_at, key) for key, (_, expires_at) in self._entries.items()]
            heapq.heapify(self._expiries)
