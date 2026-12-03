"""Looking at a limit without counting against it."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import final

from paceapi.ratelimit.limiter import Limiter
from paceapi.rates import RateLike
from paceapi.stores.limiting import Decision


@final
@dataclass(frozen=True, slots=True)
class Look:
    """What a look at a caller's limit found.

    Attributes:
        decision: Allowed if the caller has at least one unit left. Denied if
            not, with a `retry_after` that says when one unit will fit.
        paid: How many units the look itself counted. Nearly always zero.
    """

    decision: Decision
    paid: int


async def look(limiter: Limiter, key: str, rates: Sequence[RateLike], *, scope: str | None) -> Look:
    """Ask whether a caller is out, and until when, without counting a request.

    A cost of zero says what is left, and is denied only for a caller in
    debt. It cannot say when one unit will fit, so a caller with nothing
    left is asked again with a cost of one. That is denied, a denied cost
    stores nothing, and its `retry_after` is the answer.

    If room appears between the two questions, the second is allowed and has
    counted one unit. The caller is then in, and `paid` says so, so that
    whoever asked can leave that unit out of what it counts later.
    """
    left = await limiter.hit(key, *rates, cost=0, scope=scope)
    if left.allowed and left.remaining >= 1:
        return Look(left, paid=0)
    one = await limiter.hit(key, *rates, cost=1, scope=scope)
    return Look(one, paid=int(one.allowed))
