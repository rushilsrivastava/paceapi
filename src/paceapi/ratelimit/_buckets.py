"""How a bucket's storage key is put together, and which of several decisions is reported."""

from collections.abc import Sequence

from paceapi.stores._names import part
from paceapi.stores.limiting import Decision

__all__ = ["combine", "part"]


def combine(decisions: Sequence[Decision]) -> Decision:
    """Reduce one decision per rate to the one the caller should act on."""
    denied = [decision for decision in decisions if not decision.allowed]
    if denied:
        return max(denied, key=lambda decision: decision.retry_after)
    return min(decisions, key=lambda decision: decision.remaining)
