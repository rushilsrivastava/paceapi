"""Hooks for observing what paceapi does.

An observer is notified of each decision and each store failure. It is the
single attachment point for metrics, logs and traces, so the core stays free
of them.
"""

from dataclasses import dataclass
from typing import Literal, Protocol

from paceapi.stores.limiting import Decision

type StoreErrorOutcome = Literal["allow", "deny", "raise", "fallback"]
"""The outcome for a request whose store failed.

One of the `on_store_error` policies, or `fallback` when the request was
counted in the fallback store instead. `raise` is also reported for a
request that stopped for a reason of its own, as when its deadline passed
during the store call.
"""


@dataclass(frozen=True, slots=True)
class DecisionEvent:
    """A limiter decided whether a request is allowed.

    An event is not always a request. A cost of zero is a peek, which counts
    nothing, and a forced count is a charge for work already done. To count
    the requests a limit rejected, count the events that are neither and
    whose decision was not allowed.

    Attributes:
        key: The key the request was counted against.
        scope: The scope the request was counted in. `None` for a count
            with no scope.
        cost: The cost of the request. Zero is a peek.
        decision: The decision the caller received.
        forced: Whether the cost was counted even if it did not fit, as
            [`Meter.charge`][paceapi.ratelimit.meter.Meter.charge] and a
            limit that counts only failures do. The decision of a forced
            count reports whether the cost took the caller over the limit,
            not whether a request was rejected.
        store_seconds: The duration of the store call that produced the
            decision, in seconds: the call alone, excluding any time
            queued for it. `None` for an in-memory store, which waits for
            nothing and is not timed.
    """

    key: str
    scope: str | None
    cost: int
    decision: Decision
    forced: bool = False
    store_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class StoreErrorEvent:
    """A store did not count a cost for a limiter, because it has failed.

    One event is emitted for each store that did not count. A request can
    call a limiter more than once, as a meter does, so these events are not
    a count of requests.

    Attributes:
        error: The exception the store raised. When the store was not
            called, the last exception it raised.
        outcome: The outcome for the request. `"fallback"` means it was
            counted in the limiter's fallback store.
        asked: Whether the store was called. After a few consecutive
            failures a store is skipped for a short time, and requests
            that arrive meanwhile are answered without it: those events
            have `False`. The events with `True` are the store calls that
            failed.
        store_seconds: The duration of the call before it failed, in
            seconds. For a call that timed out, the limiter's
            `store_timeout` plus the time the call then took to stop.
            `None` when the store was not called, and for an in-memory
            store, which is not timed.
    """

    error: Exception
    outcome: StoreErrorOutcome
    asked: bool = True
    store_seconds: float | None = None


class LimiterObserver(Protocol):
    """Receives a limiter's events.

    The methods are called inline on the request path, so they should return
    quickly and must not raise.
    """

    def on_decision(self, event: DecisionEvent) -> None:
        """Handle a decision."""
        ...

    def on_store_error(self, event: StoreErrorEvent) -> None:
        """Handle a store failure."""
        ...


type CacheOutcome = Literal[
    "hit", "miss", "stale", "set", "delete", "invalidate", "purge", "skip", "wait"
]
"""What a cache did.

- **`hit`:** It found a value.
- **`miss`:** It found no value.
- **`stale`:** It found an expired value and served it while a new one was
  loaded.
- **`set`:** It stored a value.
- **`delete`:** It removed a value.
- **`invalidate`:** It invalidated everything at some level, without
  removing it from the store.
- **`purge`:** It invalidated everything at some level and removed it from
  the store, where the store can remove values by prefix. It is also the
  outcome of `purge_other_releases()`, which removes what other releases
  cached and invalidates nothing.
- **`skip`:** It bypassed a call: there was no entity to cache a value
  for, the cache was disabled, or the request was signed in and the cache
  did not know what identifies the caller.
- **`wait`:** It was to compute a value under the store's lock, found
  another process holding the lock, and waited.
"""

type CacheOperation = Literal["get", "set", "delete", "invalidate", "purge", "refresh", "lock"]
"""What a cache was doing when a failure occurred: its store's, a serializer's or a loader's.

`lock` means it was acquiring or releasing the lock a value is computed
under. `refresh` means a value could not be reloaded in the background
while the existing one was being served.
"""

type CacheErrorSource = Literal["store", "serializer", "function"]
"""What failed when a cache reports a failure.

- **`store`:** The store raised an error or did not answer within
  `store_timeout`.
- **`serializer`:** The store returned a value and the serializer raised
  while reading it, or a background refresh computed a value and the
  serializer raised while writing it.
- **`function`:** A cached function raised when it was called in the
  background to refresh a value. The operation is `refresh`.
"""


@dataclass(frozen=True, slots=True)
class CacheEvent:
    """A cache operation and its outcome.

    Attributes:
        namespace: The namespace, or `None` for the whole cache.
        entity: The entity within the namespace, or `None` if there is none
            or the event covers every entity.
        resource: The resource, or `None` for everything at that level.
        outcome: The outcome.
    """

    namespace: str | None
    entity: str | None
    resource: str | None
    outcome: CacheOutcome


@dataclass(frozen=True, slots=True)
class CacheErrorEvent:
    """A dependency of a cache failed: its store, a serializer, or a cached function.

    - **Reads:** A failed read is a miss, whether the store failed or the
      serializer could not read the stored value. The miss is reported as
      an event of its own.
    - **Changes:** A failed change is also raised to the caller that
      requested it.
    - **`refresh`:** With this operation, a value that was expiring could
      not be refreshed in the background: the cached function raised, or
      the serializer could not write the value it returned. `source` says
      which. No caller was waiting for that call, so this event is where
      its error is reported.

    Attributes:
        namespace: The namespace, or `None` for the whole cache.
        entity: The entity within the namespace, or `None`.
        resource: The resource, or `None` for everything at that level.
        operation: The operation the cache was performing.
        source: What failed: the store, a serializer, or a cached function.
        error: The exception that was raised.
    """

    namespace: str | None
    entity: str | None
    resource: str | None
    operation: CacheOperation
    source: CacheErrorSource
    error: Exception


class CacheObserver(Protocol):
    """Receives a cache's events.

    The methods are called inline, so they should return quickly and must
    not raise. Their names differ from those of a
    [`LimiterObserver`][paceapi.observe.LimiterObserver], so one object can
    observe both a limiter and a cache.
    """

    def on_cache(self, event: CacheEvent) -> None:
        """Handle a cache event."""
        ...

    def on_cache_error(self, event: CacheErrorEvent) -> None:
        """Handle a failure of the cache's store, a serializer, or a background reload."""
        ...
