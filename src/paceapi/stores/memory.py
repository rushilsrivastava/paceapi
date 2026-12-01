"""A store that keeps everything in this process's memory."""

import time
from collections import OrderedDict
from collections.abc import Sequence
from typing import final

from paceapi.stores.limiting import Bucket, Decision, State, evaluate


@final
class MemoryStore:
    """Keep bucket state in a dictionary in this process.

    It needs no setup, which makes it the default and the natural choice for
    tests and single-process apps. State is not shared: with several worker
    processes each one keeps its own counts, so a limit applies per worker.
    Use a shared store when that matters.

    Memory is bounded. Once `max_entries` keys are held, the key written
    longest ago is dropped to make room, so a flood of distinct keys cannot
    grow the store without limit. Keep `max_entries` well above the number of
    rates used in one check, or a check can drop its own buckets.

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
        states = [self._read(bucket.key, moment) for bucket in buckets]
        new_states, decisions = evaluate(buckets, states, cost=cost, force=force, now=moment)
        if new_states is not None:
            for bucket, state, decision in zip(buckets, new_states, decisions, strict=True):
                self._write(bucket.key, state, moment + decision.reset_after, moment)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
        return decisions

    def _read(self, key: str, moment: float) -> State | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        state, expires_at = entry
        if expires_at <= moment:
            del self._entries[key]
            return None
        return state

    def _write(self, key: str, state: State, expires_at: float, moment: float) -> None:
        self._entries.pop(key, None)
        if expires_at > moment:
            self._entries[key] = (state, expires_at)
