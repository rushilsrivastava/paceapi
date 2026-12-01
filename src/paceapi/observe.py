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
was counted in the fallback store instead."""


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
    """

    key: str
    scope: str
    cost: int
    decision: Decision
    forced: bool = False


@dataclass(frozen=True, slots=True)
class StoreErrorEvent:
    """A store failed while a limiter was using it.

    Attributes:
        error: What the store raised.
        outcome: What happened to the request. `"fallback"` means it was
            counted in the limiter's fallback store.
    """

    error: Exception
    outcome: StoreErrorOutcome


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
