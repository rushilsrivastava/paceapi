"""A meter: one caller's allowance, counted against as the work goes on."""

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
    """One caller's allowance against some rates, to count against as the work goes on.

    A limit counts a request once, before it runs. A meter is for what is
    only known later: how many tokens a reply took, or each message that
    arrives on a WebSocket. In a FastAPI app,
    [`Limiter.meter`][paceapi.ratelimit.limiter.Limiter.meter] makes one for
    each request:

    ```python
    budget = limiter.meter("100000/day", key=user_key)


    @app.post("/chat")
    async def chat(meter: Annotated[Meter, Depends(budget)]) -> Reply:
        reply = await ask_the_model()
        await meter.charge(reply.total_tokens)
        return reply
    ```

    Args:
        limiter: The limiter that counts.
        key: Who is being counted. `None` makes a meter that counts nothing
            and allows everything, for a caller no limit applies to.
        rates: The rate to count against, or several.
        scope: What is being counted, as for
            [`Limiter.hit`][paceapi.ratelimit.limiter.Limiter.hit]. `None` is
            no scope.

    Raises:
        TypeError: If no rate is given, or the scope is neither a string
            nor `None`.
        ValueError: If the scope is empty.
        InvalidRateError: If a rate given as text cannot be read.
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
        """Count a cost if it fits, and say whether it did.

        Use it before doing something, such as handling one more message.

        Args:
            cost: How much to count. Zero looks without counting.

        Returns:
            The decision. A cost that did not fit was not counted.

        Raises:
            TypeError: If the cost is not a whole number.
            ValueError: If the cost is negative.
        """
        return await self._count(whole_cost(cost), force=False)

    async def charge(self, cost: int) -> Decision:
        """Count a cost that has already been run up, whether or not it fits.

        Use it after the work is done. A charge that does not fit takes the
        caller over the limit. What happens to that debt is up to the
        limiter's algorithm: a token bucket has it paid back before the
        caller is let in again, and a window forgets it when the window has
        passed.

        A charge is counted even if the task that makes it is cancelled
        while the store is being asked, as a caller who hangs up on a
        streamed reply does to the task that was about to charge for it.
        From then on it is the limiter's `store_timeout` that bounds it,
        and not a deadline on the request.

        Args:
            cost: How much the work cost.

        Returns:
            The decision. `allowed` is false if the cost took the caller
            over the limit, and it was counted all the same.

        Raises:
            TypeError: If the cost is not a whole number.
            ValueError: If the cost is negative.
        """
        return await self._count(whole_cost(cost), force=True)

    async def _count(self, cost: int, *, force: bool) -> Decision:
        if self._key is None:
            return open_decision(self._rates[0])
        return await self._limiter.hit(
            self._key, *self._rates, cost=cost, scope=self._scope, force=force
        )
