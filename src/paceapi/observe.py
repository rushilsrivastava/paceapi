"""Hooks for watching what paceapi does.

An observer is told about each decision and each store failure. That is the
single place metrics, logs and traces attach, so the core stays free of them.
"""

from dataclasses import dataclass
from typing import Literal, Protocol

from paceapi.stores.limiting import Decision

type StoreErrorPolicy = Literal["allow", "deny", "raise"]
"""What a limiter does when its store fails: let the request through, turn it
away, or raise the store's error."""

type StoreErrorOutcome = Literal["allow", "deny", "raise", "fallback"]
"""What happened to the request whose store failed: one of the policies, or it
was counted in the fallback store instead. `raise` is also what is said of a
request that went no further for a reason of its own, as when its deadline
passed while the store was being asked."""


@dataclass(frozen=True, slots=True)
class DecisionEvent:
    """A limiter decided whether a request may go ahead.

    An event is not always a request. A cost of zero is a look, which counts
    nothing, and a forced count is a charge for work already done. To count
    the requests a limit turned away, count the events that are neither and
    whose decision was not allowed.

    Attributes:
        key: Who the request was counted against.
        scope: What the request was counted for.
        cost: How much the request cost. Zero is a look.
        decision: The decision the caller received.
        forced: Whether the cost was counted even if it did not fit, as
            [`Meter.charge`][paceapi.ratelimit.meter.Meter.charge] and a
            limit that counts only failures do. The decision of a forced
            count says whether the cost took the caller over the limit, not
            whether anyone was turned away.
        store_seconds: How long the store took over the call that made
            the decision, in seconds: the call alone, without any wait in
            line for it. `None` for a store in memory, which waits for
            nothing and is not timed.
    """

    key: str
    scope: str
    cost: int
    decision: Decision
    forced: bool = False
    store_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class StoreErrorEvent:
    """A limiter was asked to count, and a store did not, because it has failed.

    One is told for each store that did not count. A request can ask a
    limiter more than once, as a meter does, so these are not a count of
    requests.

    Attributes:
        error: What the store raised. Where the store was not asked, what
            it last raised.
        outcome: What happened to the request. `"fallback"` means it was
            counted in the limiter's fallback store.
        asked: Whether the store was asked. After a few failures in a row
            a store is left alone for a moment, and what comes meanwhile
            is answered without it: those say `False`. The events that
            say `True` are the calls to the store that failed.
        store_seconds: How long the call took before it failed, in
            seconds. For a call that was given up on, the limiter's
            `store_timeout` and whatever the call then took to let go.
            `None` where the store was not asked, and for a store in
            memory, which is not timed.
    """

    error: Exception
    outcome: StoreErrorOutcome
    asked: bool = True
    store_seconds: float | None = None


class Observer(Protocol):
    """Something that wants to know what a limiter is doing.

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
"""What a cache did: found a value, did not, or found one past its time and
served it while another was loaded; kept one; removed one; made everything
at some level stale, with or without removing it from the store; left a
call alone (`skip`), because it had no entity to keep a value for, because
a request said who it was from on a route that keeps for anyone, or
because the cache was off; or, asked to make a value under the store's
lock, found another process holding it and waited."""

type CacheOperation = Literal["get", "set", "delete", "invalidate", "purge", "refresh", "lock"]
"""What a cache was doing when its store failed: `lock` when it was taking
or letting go of the lock a value is made under. Or `refresh`, when a value
could not be loaded again behind the one being served."""


@dataclass(frozen=True, slots=True)
class CacheEvent:
    """A cache did something.

    Attributes:
        namespace: The namespace, or `None` for the whole cache.
        entity: The entity within the namespace, or `None` if there is none
            or the event covers every entity.
        resource: The resource, or `None` for everything at that level.
        outcome: What happened.
    """

    namespace: str | None
    entity: str | None
    resource: str | None
    outcome: CacheOutcome


@dataclass(frozen=True, slots=True)
class CacheErrorEvent:
    """Something a cache relies on failed: its store, a serializer, or a cached function.

    A read that fails is a miss, whether it was the store that failed or
    the serializer that could not read what was kept, and the miss is told
    as an event of its own. A change that fails is raised to whoever asked
    for it as well. With the operation `refresh`, it was a cached function
    that failed when it was called again behind a value that was running
    out: nobody was waiting for that call, so this event is where its
    error goes.

    Attributes:
        namespace: The namespace, or `None` for the whole cache.
        entity: The entity within the namespace, or `None`.
        resource: The resource, or `None` for everything at that level.
        operation: What the cache was doing.
        error: What was raised.
    """

    namespace: str | None
    entity: str | None
    resource: str | None
    operation: CacheOperation
    error: Exception


class CacheObserver(Protocol):
    """Something that wants to know what a cache is doing.

    The methods are called inline, so they should return quickly and must
    not raise. Their names differ from an
    [`Observer`][paceapi.observe.Observer]'s, so one object can watch a
    limiter and a cache.
    """

    def on_cache(self, event: CacheEvent) -> None:
        """Handle something a cache did."""
        ...

    def on_cache_error(self, event: CacheErrorEvent) -> None:
        """Handle a failure of a cache's store."""
        ...
