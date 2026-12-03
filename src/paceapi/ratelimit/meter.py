"""A meter: one caller's quota, counted against as the work progresses."""

from collections.abc import Sequence
from typing import TYPE_CHECKING, final

from paceapi.ratelimit._guard import open_decision
from paceapi.ratelimit._options import scope_text, whole_cost
from paceapi.rates import Rate, RateLike, as_rate
from paceapi.stores.limiting import Decision

if TYPE_CHECKING:
    from paceapi.ratelimit.limiter import Limiter


@final
class Meter:
    """Count costs against the rates for one caller as the work progresses.

    A limit counts a request once, before it runs. A meter handles costs
    known only later, such as the tokens a reply used or each message
    received on a WebSocket. In a FastAPI app,
    [`Limiter.meter`][paceapi.ratelimit.limiter.Limiter.meter] builds one
    for each request:

    ```python
    budget = limiter.meter("100000/day", key=user_key)


    @app.post("/chat")
    async def chat(meter: Annotated[Meter, Depends(budget)]) -> Reply:
        reply = await ask_the_model()
        await meter.charge(reply.total_tokens)
        return reply
    ```

    Args:
        limiter: The limiter that does the counting.
        key: The caller's key. `None` builds a meter that counts nothing
            and allows everything, for a caller the limit does not apply
            to.
        rates: The rate to count against, or a sequence of rates.
        scope: The scope to count in, as for
            [`Limiter.hit`][paceapi.ratelimit.limiter.Limiter.hit]. `None`
            means no scope.

    Raises:
        TypeError: If no rate is given, or the scope is neither a string
            nor `None`.
        ValueError: If the scope is empty.
        InvalidRateError: If a rate string cannot be parsed.
    """

    def __init__(
        self,
        limiter: "Limiter",
        key: str | None,
        rates: RateLike | Sequence[RateLike],
        *,
        scope: str | None = None,
    ) -> None:
        self._limiter = limiter
        self._key = key
        # Text is a sequence too, of characters, so one rate is told apart first.
        several = (rates,) if isinstance(rates, (Rate, str)) else rates
        self._rates = tuple(as_rate(rate) for rate in several)
        if not self._rates:
            msg = "Meter needs at least one rate, such as '100000/day'."
            raise TypeError(msg)
        scope_text(scope)
        self._scope = scope

    def __repr__(self) -> str:
        rates = tuple(str(rate) for rate in self._rates)
        return f"Meter(key={self._key!r}, rates={rates!r}, scope={self._scope!r})"

    async def hit(self, cost: int = 1) -> Decision:
        """Count a cost only if it fits, and return the decision.

        Call it before doing the work, such as handling one more message.

        Args:
            cost: The cost to count. Zero checks the limit without counting.

        Returns:
            The decision. A cost that did not fit was not counted.

        Raises:
            TypeError: If the cost is not an integer.
            ValueError: If the cost is negative.
        """
        return await self._count(whole_cost(cost), force=False)

    async def charge(self, cost: int) -> Decision:
        """Count a cost that was already incurred, whether or not it fits.

        Call it after the work is done. A charge that does not fit puts the
        caller over the limit. How that debt is handled depends on the
        limiter's algorithm: a token bucket has it repaid before the caller
        is allowed again, a fixed window drops it at the window's boundary,
        and a sliding window carries a weighted share of it into the next
        window.

        A charge is counted even if the task that makes it is cancelled
        during the store call, as happens when a client disconnects from a
        streamed response and the task about to charge for it is cancelled.
        From that point the limiter's `store_timeout` bounds the call, not
        a deadline on the request.

        Args:
            cost: The cost of the work.

        Returns:
            The decision. `allowed` is false if the cost put the caller
            over the limit. The cost was counted regardless.

        Raises:
            TypeError: If the cost is not an integer.
            ValueError: If the cost is negative.
        """
        return await self._count(whole_cost(cost), force=True)

    async def _count(self, cost: int, *, force: bool) -> Decision:
        if self._key is None:
            return open_decision(self._rates[0])
        return await self._limiter.hit(
            self._key, *self._rates, cost=cost, scope=self._scope, force=force
        )
