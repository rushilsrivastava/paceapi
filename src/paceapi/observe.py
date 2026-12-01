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
"""What a limiter did about a store's failure: one of the policies, or counted
the request in its fallback store."""


@dataclass(frozen=True, slots=True)
class DecisionEvent:
    """A limiter decided whether a request may go ahead.

    Attributes:
        key: Who the request was counted against.
        scope: What the request was counted for.
        cost: How much the request cost.
        decision: The decision the caller received.
    """

    key: str
    scope: str
    cost: int
    decision: Decision


@dataclass(frozen=True, slots=True)
class StoreErrorEvent:
    """A store failed while a limiter was using it.

    Attributes:
        error: What the store raised.
        outcome: What the limiter did about it. `"fallback"` means the
            request was counted in the limiter's fallback store.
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
