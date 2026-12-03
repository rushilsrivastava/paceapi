"""Stores in trouble, and what tests use to watch a limiter deal with them."""

import asyncio
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, cast

from paceapi import Decision, Limiter, MemoryStore
from paceapi.observe import DecisionEvent, StoreErrorEvent
from paceapi.stores.limiting import Bucket, LimiterStore
from paceapi.testing import FrozenClock

if TYPE_CHECKING:
    from paceapi.policies import StoreErrorPolicy

FIRST_REST = 5.0 / 32
"""How long a store is first left alone, with the five-second cooldown `failing` sets."""


class HungStore:
    """A store that never answers, as a server that has stopped responding does."""

    def __init__(self) -> None:
        self.calls = 0
        self.abandoned = 0

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        self.calls += 1
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.abandoned += 1
            raise
        raise AssertionError


class Switchable:
    """A real store that counts its calls, can be taken down, and can be made to wait."""

    def __init__(self) -> None:
        self.inner = MemoryStore()
        self.calls = 0
        self.down = False
        self.fail_next = 0
        self.gate: asyncio.Event | None = None

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.down or self.fail_next:
            self.fail_next = max(0, self.fail_next - 1)
            try:
                raise ConnectionRefusedError(61, "Connection refused")
            except OSError:
                # As a client library does: its own error, raised while handling the system's.
                msg = "store is down"
                raise RuntimeError(msg)  # noqa: B904 - the implicit context is the point
        return await self.inner.apply(buckets, cost=cost, force=force, now=now)


class Queued:
    """A store whose calls wait in line, a few at a time, as the Redis store's do."""

    def __init__(self, inner: LimiterStore, room: int = 1) -> None:
        self.inner = inner
        self.in_line = 0
        self._room = asyncio.Semaphore(room)

    @property
    def full(self) -> bool:
        """Whether every place at the store is taken at this moment."""
        return self._room.locked()

    @asynccontextmanager
    async def turn(self, buckets: Sequence[Bucket]) -> AsyncGenerator[LimiterStore]:
        assert buckets
        self.in_line += 1
        try:
            await self._room.acquire()
        finally:
            self.in_line -= 1
        try:
            yield self.inner
        finally:
            self._room.release()

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        async with self.turn(buckets) as ready:
            return await ready.apply(buckets, cost=cost, force=force, now=now)


class Seen:
    """An observer that keeps what it is told."""

    def __init__(self) -> None:
        self.decisions: list[DecisionEvent] = []
        self.errors: list[StoreErrorEvent] = []

    def on_decision(self, event: DecisionEvent) -> None:
        self.decisions.append(event)

    def on_store_error(self, event: StoreErrorEvent) -> None:
        self.errors.append(event)

    @property
    def outcomes(self) -> list[str]:
        return [event.outcome for event in self.errors]

    @property
    def failed(self) -> list[StoreErrorEvent]:
        """What was told of calls to a store that failed, and not of requests that did not ask."""
        return [event for event in self.errors if event.asked]


class Hands:
    """A clock a test can set to any time, even an earlier one."""

    def __init__(self) -> None:
        self.time = 1000.0

    def now(self) -> float:
        return self.time


def failing(**options: object) -> tuple[Limiter, Switchable, FrozenClock, Seen]:
    """A limiter whose store has just gone down, on a clock the test controls."""
    store, clock, seen = Switchable(), FrozenClock(), Seen()
    store.down = True
    limiter = Limiter(
        store,
        clock=clock,
        observers=[seen],
        on_store_error=cast("StoreErrorPolicy", options.get("on_store_error", "allow")),
        store_timeout=cast("float | None", options.get("store_timeout", 1.0)),
        store_cooldown=cast("float | None", options.get("store_cooldown", 5.0)),
        fallback=cast("LimiterStore | None", options.get("fallback")),
    )
    return limiter, store, clock, seen


async def hit(limiter: Limiter, times: int, rate: str = "100/minute") -> list[Decision]:
    """Count one caller against a rate so many times, one after another."""
    return [await limiter.hit("user:1", rate) for _ in range(times)]


async def into_doubt(limiter: Limiter) -> None:
    """Fail three times running, which is what puts a store in doubt."""
    await hit(limiter, 3)


async def left_alone(limiter: Limiter) -> None:
    """Fail three times, then once more finding out, so that the store is being left alone."""
    await hit(limiter, 4)
