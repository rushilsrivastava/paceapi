"""What every integration does with a request: who is nobody, and which decision to show."""

from collections.abc import Mapping, Sequence

from starlette.requests import HTTPConnection
from starlette.types import Message

from paceapi.ratelimit._guard import Uncounted
from paceapi.ratelimit.exceeded import RateLimitExceeded
from paceapi.rates import Rate
from paceapi.stores.limiting import Decision


def nobody(scope: str, *, by_address: bool) -> str:
    """Say why a request could not be counted, and what to do about it."""
    if by_address:
        return (
            f"The limit on {scope} counts callers by address, and the server gave no address "
            "for this connection, as happens over a Unix socket. If your proxy is on the "
            "other end of that socket, use key=ClientIP(trust_unix_socket=True). Or pass "
            "on_missing_key='skip' if such requests should not be limited."
        )
    return (
        f"The key for the limit on {scope} returned nothing, so there is no one to count "
        "this request against. Return a string, cover the gap with first_of(...), or pass "
        "on_missing_key='skip' if such requests should not be limited."
    )


def is_tightest_so_far(connection: HTTPConnection, decision: Decision) -> bool:
    """Whether this decision leaves less than any other limit on the request has.

    Several limits can apply to one request. The headers describe the one
    the caller is closest to exhausting.
    """
    if isinstance(decision, Uncounted):
        return False  # let through by a store that failed: there is no count to describe
    earlier = getattr(connection.state, "paceapi_decision", None)
    if isinstance(earlier, Decision) and earlier.remaining <= decision.remaining:
        return False
    connection.state.paceapi_decision = decision
    return True


def tightest_decision(connection: HTTPConnection) -> Decision | None:
    """The decision that leaves the least, of all the limits that counted this request."""
    found: object = getattr(connection.state, "paceapi_decision", None)
    return found if isinstance(found, Decision) else None


def turned_away(
    decision: Decision, headers: Mapping[str, str], *, cost: int, rates: Sequence[Rate]
) -> RateLimitExceeded:
    """The 429 for a request that is over a limit.

    One that costs more than a rate allows in all is not told to try
    again in so many seconds, which would not be true however long its
    caller waited: its `detail` says that waiting will not help. It is
    sent `Retry-After` all the same, as every 429 is. Handlers and
    clients read that header without asking whether it is there.
    """
    refused = RateLimitExceeded(decision, headers=headers)
    too_small = [rate.limit for rate in rates if cost > rate.limit]
    if too_small:
        # The cost is not said back: it is the caller's own, and can be any length.
        refused.detail = (
            "Rate limit exceeded. This request costs more than the limit of "
            f"{min(too_small)} allows in all, so waiting will not help."
        )
    return refused


def not_limited(rate: Rate) -> Decision:
    """The decision for a request that no limit applied to."""
    return Decision(allowed=True, rate=rate, remaining=rate.limit, reset_after=0.0, retry_after=0.0)


def with_headers(start: Message, headers: Mapping[str, str]) -> Message:
    """The start of a response with rate limit headers added, unless it has some already.

    A response that carries any of them is left exactly as it is: they are
    a route's own, or an upstream's, and ours mixed in would describe
    nothing. The message is copied, because an app may send the same one
    again.
    """
    present: list[tuple[bytes, bytes]] = list(start.get("headers", ()))
    names = {name.lower() for name, _ in present}
    ours = [
        (name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in headers.items()
    ]
    if any(name in names for name, _ in ours):
        return start
    return {**start, "headers": [*present, *ours]}
